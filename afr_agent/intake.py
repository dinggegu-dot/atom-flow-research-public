"""本地投放、证据冻结与可重试的首次发布。"""
import contextlib
from collections import defaultdict
from datetime import date, datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import zipfile
import zlib
from zoneinfo import ZoneInfo

from ._docx.source_blocks import IngestionError
from .library import RequestError
from .html_intake import extract_html
from .inbox_delta import InboxDelta
from .material_tables import format_markdown_table as _format_markdown_table
from .material_text import decode_text, split_long_parts
from .native_files import rename_exclusive as _rename_exclusive
from .pdf_intake import extract_pdf, _order_pdf_blocks
from .pptx_intake import _extract_pptx_parts, _PPTX_MAX_ENTRY_BYTES, _pptx_safe_target
from .filing import classify_article, is_generic_title
from . import locations, material_quality, storage

SUPPORTED = {".docx", ".pdf", ".md", ".txt", ".html", ".htm", ".pptx"}
MAX_BYTES = 100 * 1024 * 1024
SHANGHAI = ZoneInfo("Asia/Shanghai")
_DATED_STEM = re.compile(r"(\d{8}|\d{4}-\d{2}-\d{2}|\d{4}年\d{2}月\d{2}日)"
                         r"(?:-(\d{2,})|[（(](\d+)[）)])?")


def source_day(modified_ns):
    return datetime.fromtimestamp(modified_ns // 1_000_000_000, SHANGHAI).date()


def digest(data):
    return hashlib.sha256(data).hexdigest()


@contextlib.contextmanager
def _stable_file(path, dir_fd):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, dir_fd=dir_fd), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_BYTES:
            raise RequestError("unsupported_file")
        yield stream, before.st_size
        after = os.fstat(stream.fileno())
        if stream.tell() != before.st_size or _file_stamp(before) != _file_stamp(after):
            raise RequestError("file_in_progress")


def source_bytes(path, *, dir_fd=None):
    with _stable_file(path, dir_fd) as (stream, size):
        return stream.read(size + 1)


def source_digest(path, *, dir_fd=None):
    """只需核验字节时逐块读取。即使文件持续变大也不读过初始长度加一。"""
    with _stable_file(path, dir_fd) as (stream, size):
        result = hashlib.sha256()
        remaining = size + 1
        while remaining and (chunk := stream.read(min(remaining, 256 * 1024))):
            result.update(chunk)
            remaining -= len(chunk)
        return result.hexdigest()


def private_bytes(path, limit, *, mode=None):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o077
                or (mode is not None and stat.S_IMODE(metadata.st_mode) != mode)):
            raise ValueError("private_file_required")
        if metadata.st_size > limit:
            raise ValueError("file_too_large")
        raw = stream.read(metadata.st_size + 1)
        # 保存期间换件、改权限或写到一半时拒绝使用此次内容。下一次检查重新打开当前路径。
        if (len(raw) != metadata.st_size or _file_stamp(os.fstat(stream.fileno())) != _file_stamp(metadata)
                or _file_stamp(os.stat(path, follow_symlinks=False)) != _file_stamp(metadata)):
            raise ValueError("private_file_changed")
        return raw


def private_json(path, limit, *, mode=None):
    return json.loads(private_bytes(path, limit, mode=mode))


def frozen(db, sha):
    if not db:
        return None
    # 只接受指向同一字节版本原件的旧解析记录。
    with contextlib.closing(storage.connect(db, readonly=True)) as conn:
        row = conn.execute("""
            SELECT r.payload_json FROM document_representations r
            JOIN evidence_snapshots s ON s.id=r.snapshot_id AND s.source_id=r.source_id
            WHERE EXISTS (SELECT 1 FROM json_each(s.artifact_manifest_json) a
              WHERE json_extract(a.value,'$.object_sha256')=?)
            ORDER BY r.created_at DESC LIMIT 1""", (sha,)).fetchone()
    return json.loads(row[0]) if row else None


class UnreadableSource(RequestError):
    """确定来自原件字节的格式错误。路径、权限、运行环境和归档错误必须另行重试。"""


def units(path, data, sha, db):
    rep = frozen(db, sha)
    if rep:
        return _representation_parts(rep)
    try:
        parts, gaps, source_id, snapshot_id = _extract(path, data, sha)
    except IngestionError as exc:
        raise UnreadableSource(exc.code.lower()) from exc
    except zipfile.BadZipFile as exc:
        raise UnreadableSource("unsupported_file") from exc
    except RequestError as exc:
        if exc.code in ("unsupported_file", "encrypted_pdf", "invalid_pdf"):
            raise UnreadableSource(exc.code) from exc
        raise
    return split_long_parts(parts), gaps, source_id, snapshot_id


def _representation_parts(rep):
    parts = [dict(kind=e["type"], text=e["content"], locator=e["locator"], element=e["id"])
             for e in rep["elements"] if e["content"].strip()]
    return parts, rep["warnings"], rep["source_id"], rep["snapshot_id"]


def _extract(path, data, sha):
    if path.suffix.lower() == ".docx":
        from ._docx.document_representation.adapters.native_docx import NativeDocxAdapter
        from ._docx.document_representation.domain import ParserInput, ParseOptions
        source = ParserInput(sha, sha, "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", path.name, "", data)
        rep = NativeDocxAdapter().parse(source, ParseOptions()).model_dump()
        # 新文档定位由固定原件和原序确定，崩溃后的重新提取应产生相同引用。
        for number, element in enumerate(rep["elements"], 1):
            element["id"] = f"{sha}:e{number}"
            if element["type"] == "table":
                spans = [
                    dict(row=cell["row"] + 1, column=cell["column"] + 1,
                         rowspan=cell["row_span"], colspan=cell["column_span"])
                    for cell in element["structured_payload"]["cells"]
                    if cell["row_span"] > 1 or cell["column_span"] > 1
                ]
                if spans:
                    element["locator"]["spans"] = spans
        return _representation_parts(rep)
    parts, gaps = [], []
    if path.suffix.lower() == ".pdf":
        parts, gaps = extract_pdf(data)
    elif path.suffix.lower() in {".html", ".htm"}:
        parts, gaps = extract_html(data)
    elif path.suffix.lower() == ".pptx":
        parts, gaps = _extract_pptx_parts(data)
    else:
        text, gaps = decode_text(data)
        offset = 0
        paragraph = None
        for line in text.splitlines(keepends=True):
            raw = line.rstrip("\r\n")
            heading = re.match(r"^ {0,3}#{1,6}[ \t]+", raw)
            if paragraph is not None and (heading or not raw.strip()):
                parts.append(dict(kind="paragraph", text=text[paragraph:offset].rstrip("\r\n"), locator={"offset": paragraph}))
                paragraph = None
            if heading:
                parts.append(dict(kind="heading", text=raw, locator={"offset": offset}))
            elif raw.strip() and paragraph is None:
                paragraph = offset
            offset += len(line)
        if paragraph is not None:
            parts.append(dict(kind="paragraph", text=text[paragraph:].rstrip("\r\n"), locator={"offset": paragraph}))
    return parts, gaps, sha, sha


_MARKDOWN_ESCAPE = re.compile(r'([\\`*_{}\[\]()#+!|^~=\->$])')


def plain(value):
    # 原文另存原件。阅读页使用文字显示，禁用材料自带的嵌入、HTML 和外链。
    # 关闭 quote 转义避免英文撇号先变成 &#x27; 再被转成 &\#x27;。
    import html
    return _MARKDOWN_ESCAPE.sub(r'\\\1', html.escape(value, quote=False))


def legacy_plain(value):
    # 兼容既有历史库中使用 html.escape(quote=True) 落盘的旧文章校验。
    import html
    return _MARKDOWN_ESCAPE.sub(r'\\\1', html.escape(value, quote=True))


def safe_name(title):
    cleaned = re.sub(r'[\x00-\x1f\[\]#^|/\\:*?"<>]', " ", title).strip(" .")
    # 同时为版本后缀与文件扩展名留出空间。
    return cleaned[:65].encode()[:180].decode(errors="ignore").strip() or "研报"


def inside(root, relative):
    """只接受库内路径。逐级 lstat，不跟随库内任何软链接，包括指向库内的链接。"""
    target = root / relative
    try:
        parts = target.relative_to(root).parts
    except ValueError:
        raise RequestError("invalid_path") from None
    if ".." in parts or any("\x00" in part for part in parts):
        raise RequestError("invalid_path")
    prefix = os.fspath(root)
    for part in parts:
        prefix = os.path.join(prefix, part)
        try:
            info = os.lstat(prefix)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode):
            raise RequestError("invalid_path")
    return target


def exclusive_json(path, obj):
    # 同一文件系统中原子发布；已存在的版本与用户修改永不被覆盖。
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        tmp = Path(f.name)
        try:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.link(tmp, path)
    finally:
        tmp.unlink()


def initial_files(evidence, original):
    relative = evidence["folder"]
    suffix = evidence["suffix"]
    parts = evidence["parts"]
    gaps = evidence["gaps"]
    notices = [plain(item) + material_quality.page_link(evidence, relative, item) for item in gaps]
    coverage = "读取范围　" + "、".join(notices) if notices else "已提取可读文字"
    if evidence.get("pdf_page_links") == 1 and notices:
        coverage = "读取范围\n\n" + "\n".join(f"- {item}" for item in notices)
    text = [f"# {plain(evidence['title'])}", f"[[{relative}/原件{suffix}|打开原件]]", coverage]
    for i, unit in enumerate(parts, 1):
        page = unit["locator"].get("page")
        line = f"[[{relative}/原件.pdf#page={page}|原件第 {page} 页]]" if page and suffix == ".pdf" else ""
        text.extend([f"## 第 {i} 段", plain(unit["text"]), f"^e{i}", line])
    return {
        "原件" + suffix: original,
        "固定原文.md": "\n\n".join(text).encode(),
        "证据索引.json": json.dumps(evidence, ensure_ascii=False).encode(),
    }


def publish_first(conn, vault, path, data, sha, legacy, receipt, moved, *, previews=False):
    if receipt:
        evidence = json.loads(zlib.decompress(receipt[0]))
        relative = locations.resolve(evidence["folder"], moved)
    else:
        parts, gaps, source_id, snapshot_id = units(path, data, sha, legacy)
        if not parts:
            gaps = list(gaps) + ["没有可读文字，原件可打开"]
        title, domain = classify_article(path.stem, parts)
        relative = locations.archive_folder(domain, f"{safe_name(title)} · {sha[:16]}")
        evidence = dict(version=1, sha256=sha, title=title, source_id=source_id, snapshot_id=snapshot_id,
                        gaps=gaps, parts=parts, folder=relative, suffix=path.suffix.lower())
        if evidence["suffix"] == ".pdf" and material_quality.warnings(evidence):
            evidence["pdf_page_links"] = 1
    target = inside(vault, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    outputs = initial_files(evidence, data)
    if any(len(content) > MAX_BYTES for content in outputs.values()):
        # 生成物必须能通过与回读相同的上限，避免发布一个之后无法打开的档案。
        raise RequestError("extracted_text_too_large")
    reading = outputs["固定原文.md"]
    if relative != evidence["folder"]:
        outputs["固定原文.md"] = locations.rewrite(reading.decode(), moved).encode()
    preview, preview_failed = None, False
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".afr-") as stage:
        out = Path(stage)
        for name, content in outputs.items():
            (out / name).write_bytes(content)
        fresh = not target.exists()
        if not fresh:
            for name, content in outputs.items():
                saved = inside(vault, relative + "/" + name)
                if not saved.exists():
                    os.link(out / name, saved)
                elif digest(source_bytes(saved)) != digest(content):
                    raise RequestError("evidence_changed")
        if previews:
            from . import presentation
            try:
                preview = presentation.preview_on_intake(vault, target, evidence, stage=out if fresh else None)
            except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError):
                preview_failed = True
        if fresh:
            out.rename(target)
    encoded = outputs["证据索引.json"]
    conn.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?,?,?)",
                 (sha, zlib.compress(encoded), digest(encoded), digest(reading), bool(evidence["parts"])))
    material_quality.record(conn, evidence)
    if preview_failed:
        material_quality.defer_preview(conn, sha)
    elif preview:
        material_quality.mark_preview(conn, sha, preview)
    return relative


def initial_state(conn, vault, sha, folder, receipt, moved):
    if not receipt:
        return "missing"
    folder = locations.resolve(folder, moved)
    original_folder = folder
    if folder in moved.values():
        original_folder = json.loads(zlib.decompress(receipt[0]))["folder"]
        if locations.resolve(original_folder, moved) != folder:
            raise RequestError("version_conflict")
    for name, expected in (("证据索引.json", receipt[1]), ("固定原文.md", receipt[2])):
        path = inside(vault, folder + "/" + name)
        if not path.is_file():
            return "missing"
        if name == "固定原文.md" and original_folder != folder:
            text = source_bytes(path).decode()
            mapping = {original_folder: folder}
            normalized = locations.rewrite(text, mapping, reverse=True)
            if locations.rewrite(normalized, mapping) != text:
                raise RequestError("evidence_changed")
            actual = digest(normalized.encode())
        else:
            actual = remember(conn, path)
        if actual != expected:
            raise RequestError("evidence_changed")
    files = list(inside(vault, folder).glob("原件.*"))
    if not files:
        return "missing"
    if len(files) != 1 or remember(conn, inside(vault, str(files[0].relative_to(vault)))) != sha:
        raise RequestError("evidence_changed")
    return "ready"


def library_originals(vault, moved=None):
    manifest = inside(vault, ".afr/legacy-import-manifest.json")
    if not manifest.exists():
        manifest = inside(vault, "资料导入清单.json")
        if not manifest.exists():
            return
    if moved is None:
        moved = locations.load(vault)
    rows = json.loads(manifest.read_text())
    if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("originals"), list)
            and all(isinstance(name, str) for name in row["originals"]) for row in rows):
        raise RequestError("invalid_manifest")
    for row in rows:
        for original in row["originals"]:
            yield inside(vault, locations.resolve(original, moved))


def _known_originals(conn, vault, moved, prior, observations):
    """旧版清单中每份原件都核对元数据，只为有变化的原件查询回执或重读字节。"""
    previous = prior.get("originals") if prior is not None else None
    paths = previous if previous is not None else library_originals(vault, moved)
    current = {}
    versions = set()
    for original in paths:
        try:
            info = os.stat(original, follow_symlinks=False)
        except FileNotFoundError:
            current[original] = (None, None)
            continue
        stamp = _file_stamp(info)
        if previous and previous[original][0] == stamp:
            sha = previous[original][1]
        else:
            # 首次解析清单时 library_originals 已核对边界。缓存路径变动后需重做整条路径检查。
            if previous is not None:
                inside(vault, original.relative_to(vault))
            sha = remember(conn, original) if stat.S_ISREG(info.st_mode) else None
        current[original] = (stamp, sha)
        if sha is not None:
            versions.add(sha)
    if observations is not None:
        observations["originals"] = current
        observations["legacy_files"] = [(p, metadata) for p, (metadata, _) in current.items()]
    return versions


def raise_walk_error(error):
    raise error


def inbox_files(inbox, *, strict=False):
    for parent, dirs, names in os.walk(inbox, onerror=raise_walk_error if strict else None):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not Path(parent, d).is_symlink())
        for name in sorted(names):
            path = Path(parent, name)
            if name.startswith((".", "~$")) or path.is_symlink():
                continue
            if strict:
                regular = stat.S_ISREG(path.lstat().st_mode)
            else:
                regular = path.is_file()
            if regular:
                yield path


def check_intake_roots(vault, inbox):
    if not vault.is_dir() or vault == inbox or vault in inbox.parents or inbox in vault.parents:
        raise RequestError("invalid_path")
    try:
        available = inbox.is_dir()
    except PermissionError as exc:
        raise InboxUnavailable("invalid_path") from exc
    if not available:
        raise InboxUnavailable("invalid_path")


class InboxUnavailable(RequestError):
    pass


class InboxChanged(RequestError):
    pass


def inbox_identity(inbox, metadata=None):
    st = inbox.stat() if metadata is None else metadata
    return [str(inbox.resolve()), st.st_dev, st.st_ino]


def check_inbox_identity(inbox, expected):
    if expected is None:
        return
    try:
        current = inbox_identity(inbox)
    except OSError as exc:
        raise InboxChanged("inbox_changed") from exc
    if current != expected:
        raise InboxChanged("inbox_changed")


@contextlib.contextmanager
def open_inbox(inbox, expected):
    check_inbox_identity(inbox, expected)
    try:
        fd = os.open(inbox, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if expected is not None:
            raise InboxChanged("inbox_changed") from exc
        if isinstance(exc, (FileNotFoundError, NotADirectoryError, PermissionError)):
            raise InboxUnavailable("invalid_path") from exc
        raise
    try:
        if expected is not None and inbox_identity(inbox, os.fstat(fd)) != expected:
            raise InboxChanged("inbox_changed")
        yield fd
        check_inbox_identity(inbox, expected)
    finally:
        os.close(fd)


def open_inbox_files(inbox, fd, *, observations=None, errors=None, delta=None, select_name=None):
    """枚举前记录目录签名。列举期间新到的文件即使错过本轮，下轮也一定重新检查。"""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(directory, parent):
        before = _file_stamp(os.fstat(parent))
        if observations is not None:
            observations["dirs"][directory] = before
        prior, current = delta.directory(directory, before) if delta is not None else ({}, None)
        children, names = [], []
        try:
            with os.scandir(parent) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    selected = select_name is None or select_name(directory, entry.name)
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        children.append((entry.name, entry.inode()))
                    elif not entry.name.startswith("~$"):
                        name = entry.name
                        if not selected:
                            continue
                        path = prior.get(name)
                        if current is not None:
                            saved = path if path is not None else directory / name
                            current[saved.name] = saved
                        if path is None or not delta.retained(entry, path):
                            names.append(name)
        except OSError:
            if errors is None:
                raise
            errors.append(dict(file=str(directory.relative_to(inbox)), error="directory_unreadable"))
            if observations is not None:
                observations["unstable"] = True
            return
        for name in sorted(names):
            yield (current[name] if current is not None else directory / name), parent
        for name, inode in sorted(children):
            try:
                child = os.open(name, flags, dir_fd=parent)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP) and errors is not None:
                    errors.append(dict(file=str((directory / name).relative_to(inbox)), error="directory_unreadable"))
                if observations is not None:
                    observations["unstable"] = True
                continue
            try:
                if os.fstat(child).st_ino == inode:
                    yield from walk(directory / name, child)
                elif observations is not None:
                    observations["unstable"] = True
            finally:
                os.close(child)
        if observations is not None and _file_stamp(os.fstat(parent)) != before:
            observations["unstable"] = True

    # 日期命名和实际扫描会连续列举同一目录，独立描述符避免共享目录游标。
    root = os.open(".", flags, dir_fd=fd)
    try:
        yield from walk(inbox, root)
    finally:
        # 递归闭包会把整份新旧投放清单留到下次循环垃圾回收。扫描结束即释放引用。
        del walk
        os.close(root)


def _date_slot(name):
    stem, suffix = os.path.splitext(name)
    if suffix.lower() not in SUPPORTED:
        return None
    match = _DATED_STEM.fullmatch(stem)
    if not match:
        return True if is_generic_title(stem) else None
    try:
        day = date.fromisoformat(re.sub(r"\D", "", match[1]))
    except ValueError:
        return None
    ordinal = int(match[2]) if match[2] else int(match[3]) + 1 if match[3] else 1
    return day, ordinal


def dated_names(inbox, inbox_fd, *, previous=None, observations=None):
    """按目录和原件日期编号。名称占位只依赖枚举结果，改名仍须重新核实原件字节。"""
    numbered = defaultdict(int)
    unnamed = defaultdict(list)
    cached = (previous or {}).get("date_slots", {})
    current = {}

    def needs_numbering(directory, name):
        slot = current[name] = cached[name] if name in cached else _date_slot(name)
        if slot is True:
            return True
        if slot:
            # 同名目录和符号链接也占位，既不跟随也不覆盖。
            day, ordinal = slot
            numbered[directory, day] = max(numbered[directory, day], ordinal)
        return False

    for path, parent_fd in open_inbox_files(inbox, inbox_fd, select_name=needs_numbering):
        try:
            metadata = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(metadata.st_mode):
            unnamed[path.parent, source_day(metadata.st_mtime_ns)].append((metadata.st_mtime_ns, path))
    if observations is not None:
        observations["date_slots"] = current
    targets = {}
    for key, files in unnamed.items():
        _, day = key
        label = day.strftime("%Y年%m月%d日")
        ordinal = numbered[key]
        single = not ordinal and len(files) == 1
        for modified_ns, path in sorted(files):
            ordinal += 1
            name = label if single else f"{label}-{ordinal:02d}"
            targets[path] = (name + path.suffix, modified_ns)
    return targets


def rename_dated(path, target, sha, modified_ns, dir_fd, *, observations=None):
    def matches(name):
        metadata = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return metadata.st_mtime_ns == modified_ns and digest(source_bytes(name, dir_fd=dir_fd)) == sha

    if not matches(path.name):
        raise RequestError("file_in_progress")
    try:
        _rename_exclusive(path.name, target, dir_fd)
    except FileExistsError:
        # 预留号在第二次枚举前被占用。保留双方原件，下轮重新分配序号。
        if observations is not None:
            observations["unstable"] = True
        return None
    except OSError as exc:
        if exc.errno in {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL}:
            return None
        raise
    try:
        if matches(target):
            return path.with_name(target)
    except (OSError, RequestError):
        pass
    # 若投放者已提交替换文件，尝试恢复旧名。两处都有文件时保留两份。
    with contextlib.suppress(FileExistsError, FileNotFoundError):
        _rename_exclusive(target, path.name, dir_fd)
    raise RequestError("file_in_progress")


def _create_schema(conn):
    material_quality.initialize(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS seen (path TEXT PRIMARY KEY, stamp TEXT, sha TEXT, folder TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS articles (sha TEXT PRIMARY KEY, folder TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS receipts (sha TEXT PRIMARY KEY, payload BLOB NOT NULL, evidence TEXT, reading TEXT, readable INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS source_times (sha TEXT PRIMARY KEY, modified_ns INTEGER NOT NULL)")
    # 预览、出箱和 WAL 检查点也会改变库文件时间。只在日期表变动时推进版本，
    # 包括由旧版 AFR 或库外修复工具写入的日期。随机标识用于区分备份的不同分支。
    conn.execute("CREATE TABLE IF NOT EXISTS source_time_revision "
                 "(id INTEGER PRIMARY KEY CHECK(id=1), epoch BLOB, changes INTEGER, marker BLOB)")
    conn.execute("INSERT OR IGNORE INTO source_time_revision VALUES(1,randomblob(16),0,randomblob(16))")
    for operation in ("INSERT", "UPDATE", "DELETE"):
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS source_time_{operation.lower()} "
                     f"AFTER {operation} ON source_times BEGIN "
                     "UPDATE source_time_revision SET changes=changes+1, marker=randomblob(16) WHERE id=1; END")


def _scan_versions(conn, vault, moved, present, *, incremental):
    """完整扫描保留公开返回合同。监听器只需本轮实际核验的版本，不遍历旧阅读文件。"""
    if incremental:
        if not present:
            return [], []
        rows = (conn.execute("SELECT a.sha,a.folder,r.readable FROM articles a JOIN receipts r "
                             "ON r.sha=a.sha WHERE a.sha=?", (sha,)).fetchone() for sha in present)
    else:
        rows = conn.execute("SELECT a.sha,a.folder,r.readable FROM articles a JOIN receipts r ON r.sha=a.sha")
    versions = []
    for row in rows:
        if row is None or row[0] not in present:
            continue
        sha, prior, readable = row
        folder = locations.resolve(prior, moved)
        if inside(vault, folder).is_dir():
            versions.append(dict(sha256=sha, folder=folder, readable=bool(readable)))
    if incremental:
        return versions, []
    pending = [
        dict(sha256=row["sha256"], folder=row["folder"]) for row in versions
        if row["readable"] and not all(inside(vault, row["folder"] + "/" + name).is_file()
                                       for name in ("文章白板.canvas", "完整阅读.md"))
    ]
    return versions, pending


def scan(vault, inbox, legacy=None, settle_seconds=0, *, rename_generic=False, expected_inbox=None,
         observations=None, previous_scan=None, recheck=(), window=None, previews=False):
    """收录稳定文件。previous_scan 仅用于连续监听，省略的旧文件绝不会作为新的入队凭据。"""
    import fcntl
    import time
    if previous_scan is not None and observations is None:
        raise ValueError("连续监听需要记录本轮核验结果")
    if not 0 <= settle_seconds <= 3600:
        raise RequestError("invalid_request")
    check_inbox_identity(inbox, expected_inbox)
    check_intake_roots(vault, inbox)
    state = inside(vault,".afr")
    state.mkdir(exist_ok=True)
    with inside(vault,".afr/scan.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        moved = locations.load(vault)
        with open_inbox(inbox, expected_inbox) as inbox_fd, \
                contextlib.closing(storage.connect(inside(vault, ".afr/intake.sqlite"))) as conn:
            storage.initialize(conn, state / "intake.sqlite", _create_schema)
            if previews:
                from . import presentation
                presentation.resume_previews(conn, vault, moved)
            if observations is not None:
                observations.update(dirs={}, files=[], confirmed={}, excluded={}, rejected={})
                observations.setdefault("dated_sources", set())
                if previous_scan is not None:
                    observations["prior_date_revision"] = conn.execute(
                        "SELECT epoch,changes,marker FROM source_time_revision WHERE id=1").fetchone()
            dates_recorded = 0
            targets = {}
            added, errors, skipped = [], [], 0
            if rename_generic:
                try:
                    targets = dated_names(inbox, inbox_fd, previous=previous_scan, observations=observations)
                except OSError:
                    # 无法完整取得占位时只收录，不改名。下轮从目录重新判断。
                    errors.append(dict(file=".", error="directory_unreadable"))
            known = _known_originals(conn, vault, moved, previous_scan, observations)
            retained = (previous_scan or {}).get("confirmed", {})
            excluded = (previous_scan or {}).get("excluded", {})
            rejected = (previous_scan or {}).get("rejected", {})
            renamed = 0
            present = {}
            verified = {}
            settling = 0
            unsupported = []
            delta = (InboxDelta(previous_scan, observations, known, targets, recheck)
                     if previous_scan is not None else None)
            fresh = window is not None and conn.execute("SELECT 1 FROM seen LIMIT 1").fetchone() is None
            for p, parent_fd in open_inbox_files(inbox, inbox_fd, observations=observations,
                                                 errors=errors, delta=delta):
                if window is not None and window.postponed(p):
                    continue
                if fresh and len(added) >= window.maximum and p.suffix.lower() in SUPPORTED:
                    # 首次空库中没有旧路径需要复核。未轮到的新稿到期时才查写稳状态与身份。
                    window.deferred[p] = None
                    continue
                name = p.name
                try:
                    metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if not stat.S_ISREG(metadata.st_mode):
                        continue
                    if p.suffix.lower() not in SUPPORTED:
                        unsupported.append(str(p.relative_to(inbox)))
                        continue
                    stamp = _file_stamp(metadata)
                    if observations is not None:
                        observations["files"].append((p, stamp))
                    failure = rejected.get(p)
                    if failure and failure[0] == stamp:
                        observations["rejected"][p] = failure
                        errors.append(dict(failure[1]))
                        continue
                    target, modified_ns = targets.get(p, (None, None))
                    if not target and p not in recheck:
                        prior = retained.get(p)
                        if prior and prior[0] == stamp and prior[1] not in known:
                            observations["confirmed"][p] = prior
                            continue
                        prior = excluded.get(p)
                        if prior and prior[0] == stamp and prior[1] in known:
                            skipped += 1
                            observations["excluded"][p] = prior
                            continue
                    ready_at = max(metadata.st_mtime, metadata.st_ctime) + settle_seconds
                    if time.time() < ready_at:
                        settling += 1
                        if observations is not None:
                            observations["settle_at"] = min(observations.get("settle_at", ready_at), ready_at)
                        continue
                    # 未轮到的全新文件保持原样，下一次从目录描述符重新核对。重启后的旧回执照常验证。
                    if window is not None and window.hold(p, len(added)) and not _seen(conn, p, stamp):
                        window.deferred[p] = None
                        continue
                    # 新字节既用于身份核验也用于首次解析。不要为同一材料再打开一遍文件。
                    sha, data = _identify(conn, p, stamp, dir_fd=parent_fd, keep_bytes=True)
                    if _file_stamp(os.stat(name, dir_fd=parent_fd, follow_symlinks=False)) != stamp:
                        raise RequestError("file_in_progress")
                    if conn.execute("INSERT OR IGNORE INTO source_times VALUES(?,?)",
                                    (sha, metadata.st_mtime_ns)).rowcount:
                        dates_recorded += 1
                        if observations is not None:
                            observations["dated_sources"].add(sha)
                    if sha in known:
                        skipped += 1
                        if observations is not None:
                            observations["excluded"][p] = (stamp, sha)
                        check_inbox_identity(inbox, expected_inbox)
                        if target and rename_dated(p, target, sha, modified_ns, parent_fd, observations=observations):
                            renamed += 1
                        continue
                    if sha in present:
                        # 同一轮的每条路径分别验字节，同一固定版本的归档只需验证一次。
                        verified[p] = (stamp, sha)
                        check_inbox_identity(inbox, expected_inbox)
                        if target and rename_dated(p, target, sha, modified_ns, parent_fd, observations=observations):
                            renamed += 1
                        continue
                    row = conn.execute("SELECT folder FROM articles WHERE sha=?", (sha,)).fetchone()
                    # 平时只读取小型摘要。旧回执在首次核验后补齐统计，无需迁移或重编段号。
                    receipt = conn.execute(
                        "SELECT CASE WHEN q.sha IS NULL OR ? THEN r.payload END,r.evidence,r.reading "
                        "FROM receipts r LEFT JOIN material_quality q ON q.sha=r.sha WHERE r.sha=?",
                        (bool(moved), sha),
                    ).fetchone()
                    if row and initial_state(conn, vault, sha, row[0], receipt, moved) == "ready":
                        if receipt[0] is not None and not conn.execute(
                                "SELECT 1 FROM material_quality WHERE sha=?", (sha,)).fetchone():
                            material_quality.record(conn, json.loads(zlib.decompress(receipt[0])))
                        present[sha] = None
                        verified[p] = (stamp, sha)
                        check_inbox_identity(inbox, expected_inbox)
                        if target and rename_dated(p, target, sha, modified_ns, parent_fd, observations=observations):
                            renamed += 1
                        continue
                    if window is not None and len(added) >= window.maximum:
                        # 已见指纹也可能需要恢复缺失档案，重建同样受本轮上限约束。
                        window.deferred[p] = None
                        continue
                    if data is None:
                        data = source_bytes(name, dir_fd=parent_fd)
                        if digest(data) != sha:
                            raise RequestError("file_in_progress")
                    check_inbox_identity(inbox, expected_inbox)
                    if receipt and receipt[0] is None:
                        receipt = conn.execute("SELECT payload,evidence,reading FROM receipts WHERE sha=?",
                                               (sha,)).fetchone()
                    t=time.monotonic()
                    folder = publish_first(conn, vault, p, data, sha, legacy, receipt, moved, previews=previews)
                    conn.execute("INSERT OR IGNORE INTO articles VALUES(?,?)",(sha,folder))
                    conn.execute("UPDATE seen SET folder=? WHERE path=? AND sha=?",(folder,str(p),sha))
                    conn.commit()
                    present[sha] = None
                    verified[p] = (stamp, sha)
                    added.append(dict(sha256=sha,folder=folder,publish_seconds=round(time.monotonic()-t,3)))
                    check_inbox_identity(inbox, expected_inbox)
                    if target and rename_dated(p, target, sha, modified_ns, parent_fd, observations=observations):
                        renamed += 1
                except InboxChanged:
                    raise
                except UnreadableSource as exc:
                    error = dict(file=name, error=str(exc))
                    errors.append(error)
                    if observations is not None:
                        observations["rejected"][p] = stamp, dict(error)
                except ImportError:
                    errors.append(dict(file=name,error="parser_unavailable"))
                except zipfile.BadZipFile:
                    errors.append(dict(file=name, error="unsupported_file"))
                except (RequestError, ValueError, OSError, RuntimeError) as exc:
                    errors.append(dict(file=name,error=str(exc) if isinstance(exc,RequestError) else type(exc).__name__))
                finally:
                    data = None
            conn.commit()
            if previews and observations is not None:
                count, due = conn.execute("SELECT count(*),min(retry_at) FROM pending_previews").fetchone()
                observations.update(previews_pending=count, preview_due=due)
            versions, pending = _scan_versions(conn, vault, moved, present, incremental=previous_scan is not None)
            if delta is not None:
                delta.finish()
                skipped = len(observations["excluded"])
                valid = {row["sha256"] for row in versions}
                observations["confirmed"].update(
                    (p, (stamp, sha)) for p, (stamp, sha) in verified.items() if sha in valid
                )
            return dict(added=added,existing=skipped,errors=errors,pending=pending,settling=settling,renamed=renamed,
                        unsupported=unsupported,versions=versions,dates_recorded=dates_recorded)


def _file_stamp(metadata):
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)


def remember(conn, path, *, dir_fd=None):
    name = path if dir_fd is None else path.name
    stamp = _file_stamp(os.stat(name, dir_fd=dir_fd, follow_symlinks=False))
    sha, _ = _identify(conn, path, stamp, dir_fd=dir_fd)
    return sha


def _seen(conn, path, metadata):
    stamp = ":".join(map(str, metadata))
    return conn.execute("SELECT sha FROM seen WHERE path=? AND stamp=?", (str(path), stamp)).fetchone()


def _identify(conn, path, metadata, *, dir_fd=None, keep_bytes=False):
    row = _seen(conn, path, metadata)
    if row:
        return row[0], None
    name = path if dir_fd is None else path.name
    data = source_bytes(name, dir_fd=dir_fd) if keep_bytes else None
    sha = digest(data) if data is not None else source_digest(name, dir_fd=dir_fd)
    stamp = ":".join(map(str, metadata))
    conn.execute("""INSERT INTO seen(path,stamp,sha) VALUES(?,?,?)
                    ON CONFLICT(path) DO UPDATE SET stamp=excluded.stamp,sha=excluded.sha,
                    folder=CASE WHEN seen.sha=excluded.sha THEN seen.folder END""", (str(path), stamp, sha))
    return sha, data
