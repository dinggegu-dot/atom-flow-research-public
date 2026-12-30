"""把本机签发与知识发布回执投影到 Obsidian。"""
from collections import Counter, defaultdict, deque
import contextlib
import fcntl
from datetime import datetime
import json
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo

from . import anchor_views, catalog_publication, knowledge, locations, reading_canvas, semantic, workflow
from .intake import digest, inside, plain, source_bytes
from .library import RequestError
from .questions import _write_projection
from .watch_inventory import stamp

HOME = "AFR 阅读首页.md"
HOME_STATE = ".afr/reading-home.json"
CHINA = ZoneInfo("Asia/Shanghai")
ERRORS = {
    "codex_timeout": "模型调用超时",
    "codex_authentication": "Codex 登录未通过",
    "codex_rate_limited": "模型限流或额度紧张",
    "codex_context_too_large": "单次送入内容超出模型上下文上限",
    "codex_unavailable": "未找到可用的 Codex 命令",
    "invalid_codex_output": "模型返回格式无效",
    "codex_failed": "Codex 调用失败",
    "antigravity_timeout": "Antigravity 模型调用超时",
    "antigravity_authentication": "Antigravity 登录未通过",
    "antigravity_rate_limited": "Antigravity 模型限流或额度紧张",
    "antigravity_context_too_large": "单次送入内容超出 Antigravity 上下文上限",
    "antigravity_unavailable": "未找到可用的 Antigravity CLI 命令或模型",
    "antigravity_network": "网络或代理连接中断（Antigravity）",
    "antigravity_crashed": "Antigravity 进程异常退出",
    "invalid_antigravity_output": "Antigravity 返回格式无效",
    "antigravity_failed": "Antigravity 调用失败",
    "requires_ocr": "没有可读正文，请核对原件或补充文字版",
    "oversized_unit": "历史固定段超过研读长度，请核对原文",
    "review_requires_human": "校读后仍有内容需要判断",
    "retry_pending": "等待上次处理的重试时间",
    "knowledge_concurrent_conflict": "知识策展并发冲突，正在自动重合并",
    "local_io_failed": "读写失败",
}


def _alias(value):
    # Obsidian 的链接别名按原样显示，替换会截断链接的字符。
    return " ".join(value.translate(str.maketrans("[]|", "［］｜")).split())


def _clock(at):
    return datetime.fromtimestamp(at, CHINA).strftime("%m月%d日 %H:%M")


def _duration(start, end):
    if start is None or end is None or end < start:
        return "缺少计时回执"
    seconds = round(end - start)
    if seconds == 0:
        return "不足 1 秒"
    minutes, seconds = divmod(seconds, 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days} 天 {hours} 小时 {minutes} 分"
    if hours:
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分 {seconds} 秒" if minutes else f"{seconds} 秒"


_ROLE_LABELS = {
    "outline": "全局主线扫描",
    "source_topics": "初稿萃取",
    "reader": "初稿萃取",
    "reviewer": "独立校读",
    "repair": "局部修复",
    "repair_second": "二次修复",
    "reviewer_after_repair": "局部复核",
    "reviewer_after_second_repair": "二次局部复核",
    "source_first_boundary_repair": "边界微调",
    "source_resegment": "分区重划",
    "source_resegment_second": "二次重划",
    "source_local_boundary_repair": "局部边界修复",
}


def _article_progress_detail(vault, sha):
    try:
        raw = json.loads(source_bytes(inside(vault, f".afr/analysis/{sha}/progress.json")))
    except (FileNotFoundError, ValueError, OSError, RequestError):
        return ""
    if not isinstance(raw, dict):
        return ""
    role = raw.get("role", "")
    role_text = _ROLE_LABELS.get(role) or ("局部复核" if "reviewer" in role else "局部修复" if "repair" in role else "")
    part = raw.get("partition")
    total = raw.get("total_partitions")
    if role == "outline":
        return role_text
    if type(total) is int and total > 1 and type(part) is int and part >= 1:
        return f"第 {part}/{total} 分区 · {role_text}" if role_text else f"第 {part}/{total} 分区"
    return role_text


def _knowledge_progress_detail(vault):
    try:
        state_dir = inside(vault, knowledge.STATE)
    except RequestError:
        return ""
    if not state_dir.is_dir():
        return ""
    now = time.time()
    details = []
    candidates = sorted(
        (p for p in state_dir.glob("progress*.json") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for path in candidates:
        try:
            raw = json.loads(source_bytes(path))
        except (FileNotFoundError, ValueError, OSError, RequestError):
            continue
        if not isinstance(raw, dict):
            continue
        updated = raw.get("updated_at")
        if isinstance(updated, (int, float)) and updated > 0 and now - updated > 900:
            continue
        detail = raw.get("detail")
        if isinstance(detail, str) and detail.strip():
            details.append(plain(detail))
    if not details:
        return ""
    if len(details) == 1:
        return details[0]
    return f"{len(details)} 路策展并行：" + " / ".join(details[:4])


def _phase(row, moments, active, now, *, vault=None):
    if row["phase"] == "ready":
        return "白板可读"
    if row["sha256"] in active:
        detail = _article_progress_detail(vault, row["sha256"]) if vault is not None else ""
        return f"正在整理或校读（{detail}）" if detail else "正在整理或校读"
    error = row["error"]
    if error == "local_only":
        return "仅本机阅读"
    if error:
        reason = ERRORS.get(error, f"处理遇到问题（{plain(error)}）")
        retry = row["next_at"]
        if retry and row["attempts"] < workflow.retry_limit_for(error):
            return f"{reason}，原文已保留，" + (f"{_clock(retry)}后重试" if retry > now else "等待重试")
        return f"{reason}，原文已保留，待处理"
    if moments.get("article_started") is not None:
        return "等待续跑"
    return "排队中"


def _reading_counts(total, readable, pending, local, blocked):
    if not total:
        return ""
    parts = [f"**已收录 {total} 篇**"]
    for count, label in ((readable, "白板可读"), (pending, "处理中"),
                         (local, "仅本机阅读"), (blocked, "待处理")):
        if count:
            parts.append(f"{count} 篇{label}")
    return " · ".join(parts)


def _progress_line(vault, row, folder, name, status, started, *, only_local):
    """先给原文入口。等待授权属于正常阅读状态，尚未开始的步骤没有用时。"""
    label = f"**{plain(name)}**"
    notes = []
    if row["phase"] != "ready":
        source = f"{folder}/固定原文.md"
        preview = f"{folder}/快速预览.md"
        try:
            if inside(vault, source).is_file():
                label = f"[[{source}|{_alias(name)}]]"
            else:
                notes.append("原文入口待核对")
            if inside(vault, preview).is_file():
                notes.append(f"[[{preview}|快速预览（未校读）]]")
        except RequestError:
            notes.append("资料路径待核对")
    if not only_local:
        notes.insert(0, status)
    if status == "排队中":
        notes.append(f"{_clock(row['admitted'])} 入队")
    elif started is not None and started >= row["admitted"]:
        notes.append("排队 " + _duration(row["admitted"], started))
    if row["attempts"]:
        notes.append(f"此前失败 {row['attempts']} 次")
    return "- " + " · ".join([label, *notes])


def _batch_timing(begin, first, all_readable, first_index, published):
    milestones = (("首篇白板可读", first), ("全部白板可读", all_readable),
                  ("首篇进入索引", first_index), ("知识发布", published))
    elapsed = [f"{label} {_duration(begin, at)}" for label, at in milestones
               if begin is not None and at is not None and at >= begin]
    return " · ".join(["从入队起", *elapsed]) if elapsed else ""


def _changes(vault, result, topics, mapping, protected, topic_paths, as_canvas=False, *, state=None):
    recorded_ids = result.get("event_ids")
    sources = result.get("new_versions", ())
    proofs = result.get("evidence_links", ())
    anchor_mode = anchor_views.is_anchor_mode(state)
    merged_map = (state or {}).get("merged_into", {}) if isinstance(state, dict) else {}
    seen_topics = set()
    for raw_id in result.get("topic_ids", ()):
        identifier = merged_map.get(raw_id, raw_id)
        if identifier in seen_topics:
            continue
        seen_topics.add(identifier)
        topic = topics.get(identifier)
        if not topic:
            continue
        note, canvas = knowledge._topic_paths(identifier, topic_paths, state=state)
        if note in protected:
            continue
        try:
            contents = source_bytes(inside(vault, note)).decode("utf-8")
        except (FileNotFoundError, UnicodeError, RequestError):
            continue
        detail_paths = {} if anchor_mode else (knowledge._argument_paths(canvas, topic["events"]) if as_canvas else {})
        anchors = list(re.finditer(r"(?m)(?:^|[ \t])\^(e-[0-9a-f]{24})[ \t]*$", contents))
        sections = {anchor.group(1): contents[start:anchor.start()]
                    for start, anchor in zip([0, *(item.end() for item in anchors)], anchors)}
        for event in topic["events"]:
            event_id = event["id"]
            if event_id not in sections:
                continue
            title = plain(anchor_views.short_title(topic, knowledge_mod=knowledge) if anchor_mode else knowledge._title(topic))
            if as_canvas and not anchor_mode:
                detail = detail_paths.get(event_id, "")
                if not detail or not inside(vault, detail).is_file():
                    continue
                target = f"[[{detail}|{_alias(knowledge._headline(event))}]]"
            else:
                target = f"[[{note}#^{event_id}|{_alias(knowledge._headline(event))}]]"
            is_new = event_id in recorded_ids if recorded_ids is not None else event["sha256"] in sources
            if is_new:
                source = locations.resolve(event["source_path"], mapping)
                yield (f"- **{title}**　{plain(event['kind'])} · {target} · [[{source}|原文]]", 1, 0)
            links = _published_evidence(identifier, event, proofs, sections[event_id], mapping)
            if links:
                yield (f"- **{title}**　补充出处 {len(links)} 条 · {target} · " + " · ".join(links), 0, len(links))


def _published_evidence(identifier, event, proofs, section, mapping):
    receipts = [proof for proof in proofs if proof["topic_id"] == identifier and proof["event_id"] == event["id"]]
    recorded_ids = {proof["evidence_id"] for proof in receipts if "evidence_id" in proof}
    recorded_pointers = {(proof["sha256"], proof["card_id"], proof["evidence_number"], proof["relation"])
                         for proof in receipts if "evidence_id" not in proof}
    links = []
    for proof in event.get("evidence_links", ()):
        pointer = (proof["sha256"], proof["topic_id"], proof["evidence_number"], proof["relation"])
        if proof.get("id") in recorded_ids or pointer in recorded_pointers:
            source = locations.resolve(proof["source_path"], mapping)
            label = "独立佐证" if proof["relation"] == "佐证" else "转载来源"
            link = f"[[{source}|{label}]]"
            if link in section:
                display = f"{label}（{_alias(proof['origin'])}）" if proof.get("origin") else label
                links.append(f"[[{source}|{display}]]")
    return links


def _protected_entries(vault, result, ledger, mapping, topic_paths):
    anchor_mode = anchor_views.is_anchor_mode(ledger)
    legacy = {} if anchor_mode else knowledge._legacy_projection_moves(ledger)
    protected = {legacy.get(relative, relative) for relative in result.get("protected_paths", ())
                 if relative in ledger["projections"] or relative in legacy}
    projected = ledger["projections"]
    merged_map = ledger.get("merged_into", {}) if isinstance(ledger, dict) else {}
    for raw_id in result.get("topic_ids", ()):
        identifier = merged_map.get(raw_id, raw_id)
        topic = ledger["topics"].get(identifier)
        if not topic:
            continue
        note, canvas = knowledge._topic_paths(identifier, topic_paths, state=ledger)
        paths = [note] if note == canvas else [note, canvas]
        if not anchor_mode:
            stem = knowledge._topic_details_folder(canvas)
            paths.extend(path for path in projected if path.startswith(f"{stem}/") and path.endswith(".canvas"))
        rendered = None
        for relative in paths:
            expected = projected.get(relative)
            if not expected or relative in protected:
                continue
            try:
                actual = source_bytes(inside(vault, relative))
                if relative == note:
                    _, actual, _ = knowledge._checked_markdown(actual, ledger, relative)
            except FileNotFoundError:
                continue
            except RequestError:
                protected.add(relative)
                continue
            if digest(actual) == expected:
                continue
            if relative != note:
                # Obsidian 的序列化或节点次序变化保留为等价白板。
                if rendered is None:
                    rendered = (
                        anchor_views.render_anchor_topic(identifier, topic, ledger["topics"], topic_paths, mapping, knowledge_mod=knowledge)
                        if anchor_mode
                        else knowledge._render_topic(identifier, topic, mapping, topic_paths, vault=vault)
                    )
                existing = knowledge._canvas_by_id(actual)
                if existing is not None and existing == knowledge._canvas_by_id(rendered.get(relative, b"")):
                    continue
            protected.add(relative)
    return protected


def _receipt_line(vault, result):
    parts = result.get("model_receipts", [result])
    if not isinstance(parts, list) or not parts:
        return "知识总结缺少模型回执"
    timings = []
    for part in parts:
        if not isinstance(part, dict):
            return "知识总结回执格式有误"
        batch, checkpoint = part.get("model_batch"), part.get("model_checkpoint")
        if not all(isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v) for v in (batch, checkpoint)):
            return "知识总结缺少对应的模型回执"
        for stage in ("proposal", "review"):
            path = inside(vault, f"{knowledge.STATE}/{batch}-{checkpoint}-{stage}.json")
            try:
                receipt = json.loads(source_bytes(path))
            except FileNotFoundError:
                return "知识总结缺少对应的模型回执"
            except (ValueError, OSError):
                return "知识总结回执暂时无法读取"
            timing = receipt.get("timing") if isinstance(receipt, dict) else None
            timings.append(timing if isinstance(timing, dict) else {})
    durations = [timing.get("elapsed_ms") for timing in timings]
    elapsed = (_duration(0, sum(durations) / 1000)
               if all(type(item) is int and item >= 0 for item in durations) else "缺少计时回执")
    models = {name for timing in timings
              for name in (timing.get("models") or [timing.get("model")]) if isinstance(name, str) and name}
    usages = [timing["usage"] if isinstance(timing.get("usage"), dict) else {} for timing in timings]
    total = "未取得用量"
    if all(type(u.get("input_tokens")) is int and type(u.get("output_tokens")) is int for u in usages):
        total = f"{sum(u['input_tokens'] + u['output_tokens'] for u in usages):,}（输入含缓存）"
    model = "、".join(sorted(models)) or "历史回执未记录实际模型"
    count = f"{len(parts)} 段" if len(parts) > 1 else ""
    return f"知识总结模型 · {model} · {count}整理与校读共 {elapsed} · token {total}"


def _categories(ledger, mapping):
    labels = {key: label for _, label, _, entries in knowledge.DOMAINS for key, _ in entries}
    votes = defaultdict(Counter)
    for topic in ledger["topics"].values():
        area = labels.get(knowledge._category(topic))
        if area not in reading_canvas.AREAS:
            continue
        for event in topic["events"]:
            folder = locations.resolve(event["source_path"], mapping).partition("#")[0].rsplit("/", 1)[0]
            votes[folder][area] += 1
    categories = {}
    for folder, areas in votes.items():
        top = areas.most_common(2)
        categories[folder] = "综合研究" if len(top) == 2 and top[0][1] == top[1][1] else top[0][0]
    return categories


class DashboardCache:
    """只保留首页需要的几条链接、分类与回执签名。离开监听器即释放，不缓存账本或文件内容。"""

    def __init__(self):
        self.key = None
        self.source = None
        self.dependencies = {}
        self.categories = {}
        self.boards = {}
        self.entries = {}
        self.heights = {}
        self.containers = {}
        self.probes = deque()
        self.tracked = {}
        self.dirty = set()
        self.progress = ()
        self.page_checks = deque()
        self.catalog_pages = {}

    def changed(self, vault, active):
        """外部补签、手改与进度回执不一定改变工作流行。每轮只检查有限数量的旧入口。"""
        if self.source != (
            vault, stamp(vault / knowledge.STATE / "ledger.json"), stamp(vault / locations.MANIFEST),
        ):
            return True
        if self.progress != self._progress(vault, active):
            return True
        if any(stamp(inside(vault, name)) != prior for name, prior in self.dependencies.items()):
            return True
        if any(stamp(path) != prior for path, prior in self.containers.items()):
            return True
        for _ in range(min(8, len(self.page_checks))):
            path, prior = self.page_checks.popleft()
            self.page_checks.append((path, prior))
            if stamp(path) != prior:
                return True
        self._sample()
        return bool(self.dirty)

    def _sample(self):
        # 队列持续变化时刷新不会先经过 changed，故两条路径都要推进轮转。
        for _ in range(min(64, len(self.probes))):
            path = self.probes.popleft()
            self.probes.append(path)
            prior, key = self.tracked[path]
            if stamp(path) != prior:
                self.dirty.add(key)

    @staticmethod
    def _progress(vault, active):
        return (stamp(vault / knowledge.STATE),
                *(stamp(vault / ".afr" / "analysis" / sha / "progress.json") for sha in sorted(active)))

    def track(self, vault):
        tracked = {path: (key[0], path) for path, (key, _) in self.entries.items()}
        root = vault / ".afr" / "analysis"
        for sha, (key, _, _) in self.boards.items():
            if key:
                tracked[f"{root}/{sha}/publication.json"] = key[4], sha
                if key[5] is not False:
                    tracked[f"{root}/{sha}/review.json"] = key[5], sha
        # 按上次未检查的先后次序保留旧链接，新项排到队尾。持续插入排序靠前的文章也会轮到老稿。
        if not self.tracked.keys() <= tracked.keys():
            self.probes = deque(path for path in self.probes if path in tracked)
        self.probes.extend(path for path in tracked if path not in self.tracked)
        self.tracked = tracked
        self.dirty.clear()

    def history(self, vault, result, mapping, completed, as_canvas):
        path = inside(vault, f"{knowledge.STATE}/ledger.json")
        key = (vault, stamp(path), stamp(vault / locations.MANIFEST), result, completed, as_canvas)
        if (key == self.key and all(stamp(inside(vault, name)) == prior
                                    for name, prior in self.dependencies.items())):
            return self.summary
        # 只有本批变动的母题需要原段、观点与论据。其余用于归类与父子母题的排序。
        visible = result.get("topic_ids", ())

        def fields(header, key):
            if not anchor_views.is_anchor_mode(header):
                return None
            merged = header.get("merged_into", {})
            if any(merged.get(raw, raw) == key for raw in visible):
                return None
            return ("sha256", "source_path", "source_modified_ns", "recorded_at", "admitted_at", "id")

        ledger = knowledge._state(path, select=fields)
        topics = ledger["topics"]
        anchor_mode = anchor_views.is_anchor_mode(ledger)
        paths = knowledge._topic_path_map(topics, state=ledger)
        # 变更中的白板或笔记必须重新读取。先记签名，下轮仍可发现发布途中的变化。
        self.key = None
        self.dependencies = {}
        reusable = anchor_mode or not result.get("topic_ids")
        if reusable:
            for raw in result.get("topic_ids", ()):
                identifier = ledger.get("merged_into", {}).get(raw, raw)
                if identifier in topics:
                    for name in knowledge._topic_paths(identifier, paths, state=ledger):
                        self.dependencies[name] = stamp(inside(vault, name))
        protected = _protected_entries(vault, result, ledger, mapping, paths)
        published = list(_changes(vault, result, topics, mapping, protected, paths, as_canvas,
                                  state=ledger)) if completed else []
        if as_canvas:
            self.categories = _categories(ledger, mapping)
        self.summary = anchor_mode, protected, published
        self.source = key[:3]
        if reusable:
            self.key = key
        return self.summary

    def navigation(self, vault, ready, mapping):
        categories = dict(self.categories)
        signed_boards, current = {}, {}
        root = inside(vault, ".afr/analysis")
        location = stamp(vault / locations.MANIFEST)
        for sha, prior in ready:
            folder = locations.resolve(prior, mapping)
            parts = folder.split("/")
            need_category = folder not in categories and not (len(parts) == 3 and parts[1] in reading_canvas.AREAS)
            cached = self.boards.get(sha)
            key = cached[0] if cached else None
            if not (key and key[:4] == (vault, prior, folder, location) and sha not in self.dirty
                    and (not self.dirty or f"{vault}/{folder}" not in self.dirty)
                    and (key[5] is not False) == need_category):
                key = None
                if re.fullmatch("[0-9a-f]{64}", sha):
                    directory = f"{root}/{sha}"
                    key = (vault, prior, folder, location, stamp(f"{directory}/publication.json"),
                           stamp(f"{directory}/review.json") if need_category else False)
            if cached is not None and key is not None and key == cached[0]:
                _, board, suggested = cached
            else:
                board = _signed_board(vault, sha, prior, f"{folder}/文章白板.canvas", mapping)
                suggested = None
                if need_category:
                    try:
                        suggested = semantic.read_json(semantic.receipt(vault, sha, "review")).get("suggested_domain")
                    except (RequestError, OSError):
                        pass
            current[sha] = (key, board, suggested)
            signed_boards[folder] = board
            if need_category and suggested in reading_canvas.AREAS:
                categories[folder] = suggested
        self.boards = current
        return categories, signed_boards


def _home_articles(db, scopes, current_scopes, active, completed, *, as_canvas):
    """首次本地投放只需最近 20 行和计数。签发后仍逐篇验证可读入口。"""
    if as_canvas and not (scopes or current_scopes or active) and completed is None:
        count, first, local = db.execute("""
            SELECT count(*),min(admitted),sum(phase!='ready' AND error='local_only')
            FROM workflow WHERE admitted >= (SELECT max(admitted) FROM workflow) - 120
        """).fetchone()
        if count and local == count:
            rows = db.execute("""SELECT sha256,folder,phase,error,admitted,attempts,next_at FROM workflow
                              ORDER BY admitted DESC,rowid DESC LIMIT ?""", (min(count, 20),)).fetchall()
            return list(reversed(rows)), False, count - len(rows), first
    articles = db.execute("""SELECT w.sha256,w.folder,w.phase,w.error,w.admitted,w.attempts,w.next_at,
        s.scope AS knowledge_scope,
        EXISTS (SELECT 1 FROM domain_navigation_verified n WHERE n.sha256=w.sha256) AS indexed,
        (SELECT max(at) FROM workflow_events e WHERE e.scope=w.sha256 AND e.kind='article_signed') AS signed
        FROM workflow w LEFT JOIN knowledge_sources s USING(sha256) ORDER BY admitted,w.rowid""").fetchall()
    newest_batch_intake = max((row["admitted"] for row in articles if row["sha256"] in scopes), default=0)
    tail = [row for row in articles if row["sha256"] in current_scopes or row["sha256"] in active or (
        row["knowledge_scope"] is None and row["sha256"] not in scopes and completed is not None and (
            (row["signed"] is not None and row["signed"] > completed)
            or row["admitted"] >= int(completed) + 1
            or row["admitted"] >= newest_batch_intake and row["phase"] != "ready"))]
    newer = bool(tail)
    if newer:
        articles = tail
    elif scopes:
        articles = [row for row in articles if row["sha256"] in scopes]
    elif articles:
        last = articles[-1]["admitted"]
        articles = [row for row in articles if row["admitted"] >= last - 120]
    return articles, newer, 0, articles[0]["admitted"] if articles else None


def render(vault, db, active=(), warning=None, *, as_canvas=False, circuit=None, unsupported=(), cache=None,
           pending_files=0, previews_pending=0):
    posted = db.execute("""SELECT b.rowid AS batch_rowid, b.*, e.at AS published FROM workflow_events e
        JOIN knowledge_batches b ON b.scope=e.scope WHERE e.kind='knowledge_finished'
        ORDER BY e.at DESC,e.id DESC LIMIT 1""").fetchone()
    posted_rowid = posted["batch_rowid"] if posted else -1
    infra_placeholders = ",".join("?" for _ in workflow.INFRA_ERRORS)
    current = db.execute(f"""SELECT * FROM knowledge_batches
        WHERE state='working'
           OR (state='pending' AND (
                attempts < ?
                OR (error IN ({infra_placeholders}) AND attempts < ?)
           ))
           OR (state IN ('pending','needs_retry') AND rowid > ?)
        ORDER BY CASE WHEN state='working' THEN 0 ELSE 1 END, rowid DESC LIMIT 1""",
        (workflow.RETRY_LIMIT, *sorted(workflow.INFRA_ERRORS), workflow.TRANSIENT_RETRY_LIMIT, posted_rowid)).fetchone()
    result = json.loads(posted["result"]) if posted else {}
    active_result = json.loads(current["result"]) if current else {}
    scopes = set(result.get("new_versions", ()))
    current_scopes = set(active_result.get("new_versions", ()))
    completed = posted["published"] if posted else None
    articles, newer, earlier_local, begin = _home_articles(
        db, scopes, current_scopes, active, completed, as_canvas=as_canvas)
    article_count = earlier_local + len(articles)

    mapping = locations.load(vault)
    cache = cache or DashboardCache()
    anchor_mode, protected, published = cache.history(vault, result, mapping, completed, as_canvas)
    topic_links = [line for line, _, _ in published]
    visible_events = sum(events for _, events, _ in published)
    visible_evidence = sum(evidence for _, _, evidence in published)
    expected_events = len(result.get("event_ids") or ())
    expected_evidence = len(result.get("evidence_links") or ())
    missing_updates = visible_events < expected_events or visible_evidence < expected_evidence
    changes = []
    if visible_events:
        changes.append(f"新增记录 {visible_events} 条")
    if visible_evidence:
        changes.append(f"补充出处 {visible_evidence} 条")
    no_topic = posted and (posted["state"] == "no_common_topic" or result.get("topics") == 0)
    if result.get("deferred_reasons") or result.get("deferred_topics"):
        n = result.get("issue_count") or len(result.get("deferred_reasons") or ()) or result["deferred_topics"]
        changes.append(f"{n} 项待核对")
    if missing_updates and not protected:
        changes.append("有内容的入口待核对")
    if posted and not changes and not missing_updates:
        changes.append("已校读，本批没有形成可跟踪主题" if no_topic else "已校读，本批未产生知识增量")
    if protected:
        changes.append(f"{len(protected)} 个入口保留手改")
    now = time.time()
    readable = []
    progress = []
    visible_times = []
    indexed_times = []
    pending = 0
    blocked = 0
    local_only = earlier_local
    only_local = bool(articles) and not active and all(
        row["phase"] != "ready" and row["error"] == "local_only" for row in articles)
    for position, row in enumerate(articles):
        sha = row["sha256"]
        if row["phase"] != "ready":
            if (sha in active or not row["error"]
                    or row["next_at"] and row["attempts"] < workflow.retry_limit_for(row["error"])
                    and row["error"] != "local_only"):
                pending += 1
            elif row["error"] == "local_only":
                local_only += 1
            else:
                blocked += 1
            # 首页进度只展示末 20 篇。更早的待办参与统计，不逐条查时间和预览文件。
            if as_canvas and position < len(articles) - 20:
                continue
        folder = locations.resolve(row["folder"], mapping)
        name = locations.article_title(folder, sha)
        board = f"{folder}/文章白板.canvas"
        if as_canvas and row["phase"] == "ready":
            board = _signed_board(vault, sha, row["folder"], board, mapping)
        moments = dict(db.execute("SELECT kind,min(at) FROM workflow_events WHERE scope=? GROUP BY kind", (sha,)))
        status = _phase(row, moments, active, now, vault=vault)
        if row["phase"] == "ready" and inside(vault, board).is_file():
            signed = moments.get("article_signed")
            indexed = moments.get("article_indexed") if row["indexed"] else None
            at = signed if signed is not None else indexed
            visible_times.append(at)
            indexed_times.append(indexed)
            preview = f"{folder}/快速预览.md"
            retained = f" · [[{preview}|保留的预览]]" if inside(vault, preview).is_file() else ""
            readable.append((at or 0, f"- [[{board}|{_alias(name)}]]" + (f" · {_clock(at)}可读" if at else "")
                             + (" · 资料档案索引待更新" if not row["indexed"] else "") + retained))
        elif row["phase"] == "ready":
            status = "已签发，白板文件待核对"
            blocked += 1
        if not as_canvas or position >= len(articles) - 20:
            progress.append(_progress_line(vault, row, folder, name, status, moments.get("article_started"),
                                           only_local=only_local))
    if isinstance(warning, dict) and warning.get("code") == "inbox_unavailable":
        label = "投放目录暂时不可用，已暂停收录。恢复后自动核对"
    elif warning:
        label = "投放目录需要重新核对，当前只收录原文"
    elif isinstance(circuit, dict) and circuit.get("state") == "open":
        reason = ERRORS.get(circuit.get("reason"), "网络或模型服务波动")
        resume_at = circuit.get("resume_at") or 0
        label = (f"{reason}，已熔断保护 · {_clock(resume_at)}自动探路恢复"
                 if resume_at > now else f"{reason}，正在准备单篇探路恢复")
    elif isinstance(circuit, dict) and circuit.get("state") == "half_open":
        label = "网络波动冷却结束，正在单篇探路检测恢复"
    elif current and current["state"] == "working":
        kb_detail = _knowledge_progress_detail(vault)
        label = f"正在整理知识总结（{kb_detail}）" if kb_detail else "正在整理知识总结"
    elif current and current["state"] == "pending" and current["attempts"] < workflow.retry_limit_for(current["error"]):
        next_at = current["next_at"]
        reason = ERRORS.get(current["error"], "知识总结暂未完成")
        label = f"{reason} · {_clock(next_at)}后重试" if next_at > now else f"{reason} · 等待重试"
    elif current:
        label = "知识总结待处理"
    elif not articles and not posted:
        label = "将资料放入投放目录，收录后可在这里打开原文。"
    elif only_local:
        label = "当前未授权研读。点材料标题可打开固定原文。"
    elif newer or not posted:
        label = "等待可总结的签发材料"
    else:
        label = " · ".join(changes)

    observed = [at for at in visible_times if at is not None]
    first = min(observed) if observed and len(observed) == len(visible_times) else None
    first_index = min(indexed_times) if indexed_times and None not in indexed_times else None
    all_readable = max(observed) if first is not None and len(readable) == article_count else None
    recent = "上一批的主题变化" if newer else "这批有哪些变化"
    if completed and topic_links:
        recent += f" · {_clock(completed)}发布"
    if newer and not topic_links:
        recent = "主题变化"
    counts = _reading_counts(article_count, len(readable), pending, local_only, blocked)
    progress_title = "本机原文" if only_local else "逐篇进度与批次耗时"
    details = [f"> [!afr-progress]- {progress_title}"]
    timing = _batch_timing(begin, first, all_readable, first_index, completed if topic_links and not newer else None)
    if timing:
        details.append(f"> {timing}")
    if posted:
        context = "上一批" if newer else ""
        details.append("> " + context + _receipt_line(vault, result))
        if result.get("deferred_reasons"):
            from .progress import _evidence_issues
            for issue in _evidence_issues(result)[:3]:
                position = f"主题 {issue['topic_index']}" if issue.get("topic_index") else "本批"
                if issue.get("reported_evidence_number"):
                    position += f" · 引用第 {issue['reported_evidence_number']} 段"
                details.append(f"> {position} · {issue['message']}")
    if unsupported:
        suffixes = sorted({Path(item).suffix.lower() or "无后缀" for item in unsupported})
        details.append(f"> 投放目录另有 {len(unsupported)} 个暂不支持格式的文件已跳过（{'、'.join(suffixes[:4])}）")
    human_rows = db.execute(
        "SELECT sha256,folder,count(*) OVER () AS total FROM workflow "
        "WHERE phase!='ready' AND error='review_requires_human' ORDER BY admitted DESC,rowid DESC LIMIT 6"
    ).fetchall()
    if human_rows:
        total = human_rows[0]["total"]
        suffix = "，以下为最近 6 篇" if total > len(human_rows) else ""
        details.append(f"> **需人工复核 {total} 篇**{suffix}。点击原文核对后可定向修复。")
        for hrow in human_rows:
            hsha = hrow["sha256"]
            hfolder = locations.resolve(hrow["folder"], mapping)
            hname = locations.article_title(hfolder, hsha)
            top_issue = ""
            try:
                hinfo = semantic.inspect_human_review(vault, hsha)
                hissues = hinfo.get("issues") or []
                if hissues:
                    first_i = hissues[0]
                    top_issue = f"（{len(hissues)} 条，如第 {first_i.get('source', '?')} 段：{plain(str(first_i.get('detail', ''))[:52])}）"
            except (RequestError, OSError):
                pass
            target = f"{hfolder}/固定原文.md"
            title = f"[[{target}|{_alias(hname)}]]" if inside(vault, target).is_file() else plain(hname)
            details.append(f"> - {title} · `{hsha[:12]}`{top_issue}")
    if pending_files:
        label = f"还有 {pending_files} 个文件待收录。{label}"
    if previews_pending:
        label = f"{previews_pending} 篇预览待补写，可先打开固定原文。{label}"
    if as_canvas and article_count > 20:
        details.append(f"> 最近 20 篇的进度，共 {article_count} 篇。全部原文可从资料档案打开。")
        progress = progress[-20:]
    if progress:
        details.extend([">", *[f"> {line}" for line in reversed(progress)]])
    destinations = []
    if anchor_mode:
        destinations += [(anchor_views.BRIEF_PATH, "每日知识动态"), (anchor_views.BASE_PATH, "全局看板"),
                         (knowledge.INDEX, "母题总览")]
    if not as_canvas:
        destinations.append(("资料档案/资料索引.md", "按领域读文章"))
    destinations.append((knowledge.OVERVIEW, "总白板" if as_canvas else "按分类看知识"))
    destinations.append(("资料档案/读取核验/读取核验.md", "读取核验"))
    links = [f"[[{path}|{label}]]" for path, label in destinations if inside(vault, path).is_file()]
    if as_canvas:
        links.append(f"[[{reading_canvas.ARCHIVE}|资料档案]]")
    status_lines = [line for line in (counts, label) if line]
    lines = ["# AFR 阅读首页", "", " · ".join(links), "",
             "> [!afr-status] 最近投放", *[f"> {line}" for line in status_lines], ""]
    if len(details) > 1:
        lines.extend(details)
    if readable:
        lines.extend(["", "## 这批已签发的文章", ""])
        lines.extend(item for _, item in sorted(readable, reverse=True))
    if topic_links:
        recent_lines = topic_links
    elif missing_updates:
        recent_lines = ["本批回执已保留，手改入口沿用当前内容。" if protected
                        else "本批回执已保留，相关入口待核对。"]
    elif no_topic and not newer:
        recent_lines = ["本批材料校读后没有形成可持续跟踪的主题。"]
    elif posted and not newer:
        recent_lines = ["本批没有新增判断或补充出处。"]
    elif posted or current or readable:
        recent_lines = ["签发并发布后的知识变化会出现在这里。"]
    else:
        recent_lines = []
    if as_canvas:
        progress_detail = [line.removeprefix("> ") for line in details[1:] if line != ">"]
        current_readings = [item for _, item in sorted(readable, reverse=True)]
        if len(current_readings) > 20:
            current_readings = current_readings[:20] + [
                f"[[{reading_canvas.ARCHIVE}|最近列出 20 篇，打开资料档案查看全部]]"
            ]
        sections = [
            ("最近投放", status_lines),
            ("这批已签发的文章", current_readings),
            (recent, recent_lines),
            (progress_title, progress_detail),
        ]
        return reading_canvas.home_page(sections, knowledge._text_node, knowledge._json_bytes,
                                        knowledge._card_height, links=links)
    if recent_lines:
        lines += ["", f"## {recent}", "", *recent_lines]
    if protected:
        lines += ["", "### 保留手改的入口", ""]
        for relative in sorted(protected):
            try:
                exists = inside(vault, relative).is_file()
            except RequestError:
                exists = False
            if exists:
                lines.append(f"- [[{relative}|{_alias(relative)}]]")
            else:
                lines.append(f"- {plain(relative)}（原位置不可打开）")
    return ("\n".join(lines) + "\n").encode("utf-8")


def refresh(vault, *, active=(), warning=None, circuit=None, unsupported=()):
    from .workflow import database

    with contextlib.closing(database(vault)) as db:
        db.execute("BEGIN")
        content = render(vault, db, active, warning, circuit=circuit, unsupported=unsupported)
    path = inside(vault, HOME)
    receipt = inside(vault, HOME_STATE)
    with inside(vault, ".afr/reading-home.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            original = source_bytes(path)
        except FileNotFoundError:
            original = None
        try:
            old_receipt = source_bytes(receipt)
            saved = json.loads(old_receipt)
        except FileNotFoundError:
            old_receipt = None
            saved = {}
        checkpoints = saved.get("prefixes", [saved]) if isinstance(saved, dict) else []
        suffix = b""
        previous = None
        if original is not None:
            if original.startswith(content):
                suffix = original[len(content):]
            else:
                for checkpoint in checkpoints:
                    size = checkpoint.get("bytes") if isinstance(checkpoint, dict) else None
                    if type(size) is int and 0 < size <= len(original) and digest(original[:size]) == checkpoint.get("sha256"):
                        previous = checkpoint
                        suffix = original[size:]
                        break
                if previous is None:
                    prefix, _, previous_suffix = knowledge._generated_markdown(original)
                    suffix = prefix + previous_suffix
                    # 不在库内创建历史副本。旧版正文仅在边界验证成功后合并。
        current = {"bytes": len(content), "sha256": digest(content)}
        prefixes = [current, previous] if previous else [current]
        # 先登记新旧两个可核验版本，写作中断后可从任一版本继续。
        _write_projection(receipt, old_receipt, knowledge._json_bytes({"prefixes": prefixes}))
        _write_projection(path, original, content + suffix)
    return {"path": HOME}



def _compact_canvas(page):
    return json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def refresh_canvas(vault, *, active=(), warning=None, circuit=None, unsupported=(), cache=None, pending_files=0,
                   previews_pending=0):
    from .workflow import database

    cache = cache or DashboardCache()
    cache.progress = cache._progress(vault, active)
    inside(vault, ".afr").mkdir(exist_ok=True)
    manifest = inside(vault, ".afr/reading-canvas-home.json")
    with inside(vault, ".afr/reading-home.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with contextlib.closing(database(vault)) as db:
            db.execute("BEGIN")
            home = render(vault, db, active, warning, as_canvas=True, circuit=circuit, unsupported=unsupported,
                          cache=cache, pending_files=pending_files, previews_pending=previews_pending)
            ready = db.execute("SELECT sha256,folder FROM workflow WHERE phase='ready'").fetchall()
        cache._sample()
        mapping = locations.load(vault)
        categories, signed_boards = cache.navigation(vault, ready, mapping)
        containers = {}
        try:
            old = source_bytes(manifest)
            saved = json.loads(old)
        except FileNotFoundError:
            old, saved = None, {}
        groups = {}
        publication = catalog_publication.Publication(vault, saved, cache.catalog_pages)
        pages = reading_canvas.archive_pages(
            vault, categories, knowledge._text_node, _compact_canvas, knowledge._card_height,
            signed_boards=signed_boards, entry_cache=cache.entries, heights=cache.heights, dirty=cache.dirty,
            containers=containers, groups=groups, publication=publication, mapping=mapping,
        )
        cache.containers = containers
        cache.track(vault)
        pages[reading_canvas.HOME] = home
        publication.publish(pages, groups, knowledge._text_node, _compact_canvas)
        cache.page_checks = deque(publication.signatures.items())
        updated = knowledge._json_bytes(saved)
        if updated != old:
            _write_projection(manifest, old, updated)
        cache.catalog_pages = publication.published_pages
    return {"path": reading_canvas.HOME, "protected_paths": list(publication.protected)}


def _signed_board(vault, sha, folder, fallback, mapping):
    try:
        return semantic.publication_paths(vault, sha, folder, stored_locations=mapping)["canvas"]
    except (RequestError, OSError):
        return fallback
