"""连续监听的投放目录快照。只减少本轮需要打开的文件，不提供任何授权。"""
from dataclasses import dataclass
import os
import stat
import time

from . import intake, locations, reading_store
from .inbox_delta import PROBE_COUNT


def stamp(path):
    try:
        return intake._file_stamp(os.stat(path, follow_symlinks=False))
    except (FileNotFoundError, NotADirectoryError):
        return None


def _unchanged(snapshot, name, cursor, budget):
    files = snapshot.get(name, ())
    position = snapshot.get(cursor, 0)
    for _ in range(min(budget, len(files))):
        path, prior = files[position]
        position = (position + 1) % len(files)
        if stamp(path) != prior:
            if name == "files":
                # idle 与 Inventory 共享此集合。发现的原地改动必须交给这一次扫描。
                snapshot.setdefault("changed_files", set()).add(path)
            return False
    snapshot[cursor] = position
    return True


def track_admissions(db):
    """只跟踪入队身份。后台任务提交进度、数据库写检查点时不触碰此记录。"""
    db.execute("CREATE TABLE IF NOT EXISTS admission_revision "
               "(id INTEGER PRIMARY KEY CHECK(id=1), marker BLOB NOT NULL)")
    db.execute("INSERT OR IGNORE INTO admission_revision VALUES(1,randomblob(16))")
    for table, columns in (("workflow", "sha256,folder,admitted"), ("automatic_admission", "sha256,inbox_path,inbox_inode")):
        for change in ("INSERT", "DELETE", "UPDATE"):
            action = f"UPDATE OF {columns}" if change == "UPDATE" else change
            db.execute(f"CREATE TRIGGER IF NOT EXISTS admission_{table}_{change.lower()} "
                       f"AFTER {action} ON {table} BEGIN "
                       "UPDATE admission_revision SET marker=randomblob(16) WHERE id=1; END")


def admission_revision(db):
    # 行数相同不能证明入队集合相同。随机值也能区分从同一个恢复点出发的两次提交。
    row = db.execute("SELECT marker FROM admission_revision WHERE id=1").fetchone()
    return (db.execute("PRAGMA schema_version").fetchone()[0], row[0]) if row else None


def admission_intact(vault, revision, binding=None, confirmed=None, historical=None):
    """事务结束后复核。入队标识仅证明清单可复用，不能代替每次调度和调用的许可校验。"""
    if not revision:
        return False
    with reading_store.reader(vault, ".afr/workflow.sqlite") as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admission_revision'").fetchone():
            return False
        if admission_revision(db) != revision:
            return False
        if not binding:
            return True
        required = {sha for _, sha in confirmed.values()} - historical
        if not required:
            return True
        path, _, inode = binding
        required.difference_update(sha for sha, in db.execute(
            "SELECT sha256 FROM automatic_admission WHERE inbox_path=? AND inbox_inode=?", (path, inode)))
    return not required


def same_inbox(snapshot):
    # 原地写入不一定更新目录时间。用轮转游标保证最多 ceil(N / 64) 次探测覆盖一轮。
    try:
        return (all(stamp(path) == prior for path, prior in snapshot["dirs"].items())
                and _unchanged(snapshot, "files", "cursor", PROBE_COUNT)
                and _unchanged(snapshot, "legacy_files", "legacy_cursor", 8))
    except OSError:
        return False


def source_errors(observed):
    return [dict(issue) for _, issue in observed.get("rejected", {}).values()]


def context(vault, legacy_db):
    # 许可文件仍会唤醒监听并重新核验；只调整出站范围无需重新打开所有已冻结原件。
    paths = [vault / name for name in (
        ".afr/automatic-baseline.json", locations.MANIFEST,
        ".afr/legacy-import-manifest.json", "资料导入清单.json",
    )]
    if legacy_db is not None:
        paths.append(legacy_db)
    return tuple(stamp(path) for path in paths)


def database_files(vault, name):
    path = vault / ".afr" / name
    main = stamp(path)
    try:
        info = os.stat(str(path) + "-wal", follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return main, None
    # 只读连接也可能短暂创建空 WAL。它没有已提交页，不能因此丢弃整份投放清单。
    # 非空 WAL 变空、换主库、写入新页及异常链接都仍然使快照失效。
    if not info.st_size and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return main, None
    return main, intake._file_stamp(info)


def date_revision(vault):
    with reading_store.reader(vault, ".afr/intake.sqlite") as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_time_revision'").fetchone():
            return ()
        row = db.execute("SELECT epoch,changes,marker FROM source_time_revision WHERE id=1").fetchone()
        return tuple(row or ())


def external_dates(previous, current, added, before_scan):
    if not previous or not current or previous[0] != current[0]:
        return True
    if added == 0:
        return previous != current
    return before_scan != previous or current[1] != previous[1] + added


def queue_files(vault):
    # 外部补录、恢复或替换数据库后，需要重新核对收录与入队的对应关系。
    return database_files(vault, "intake.sqlite"), database_files(vault, "workflow.sqlite")


@dataclass
class Inventory:
    options: tuple
    binding: tuple
    inputs: tuple
    databases: tuple
    revision: tuple
    observed: dict
    unsupported: tuple
    complete: bool
    cursor: int = 0

    def matches(self, vault, inbox, options, binding, inputs):
        prior = self.observed["dirs"].get(inbox)
        actual = stamp(inbox)
        if (self.options != options or self.binding != tuple(binding or ()) or self.inputs != inputs
                or prior is None or actual is None or prior[:2] != actual[:2]):
            return False
        current = queue_files(vault)
        if self.databases == current:
            return True
        old, new = self.databases[1][0], current[1][0]
        return (self.databases[0] == current[0] and old is not None and new is not None
                and old[:2] == new[:2] and admission_intact(vault, self.revision))

    def recheck(self):
        """每次有变化时复查少量旧档案。显式 scan、单次运行和重启仍全量检查。"""
        files = self.observed["files"]
        selected = set()
        for _ in range(min(2, len(files))):
            self.cursor %= len(files)
            selected.add(files[self.cursor][0])
            self.cursor += 1
        return selected

    def no_change(self):
        due = self.observed.get("preview_due")
        return self.complete and (due is None or due > time.time()) and same_inbox(self.observed)

    def unchanged_result(self):
        return dict(added=[], errors=source_errors(self.observed), versions=[], settling=0, renamed=0, dates_recorded=0,
                    unsupported=list(self.unsupported))

    @classmethod
    def capture(cls, options, binding, inputs, databases, revision, observed, collected, previous, queued):
        if not observed.get("dirs"):
            return None
        # 恢复数据库可能恰好落在本轮入队事务和快照记录之间。只复用仍在队列中的投放。
        if any(sha not in queued for _, sha in observed["confirmed"].values()):
            return None
        observed.setdefault("cursor", 0)
        complete = not (observed.get("unstable") or observed.get("has_backlog")
                        or collected["errors"] != source_errors(observed) or collected["settling"]
                        or collected["renamed"])
        return cls(options, tuple(binding or ()), inputs, databases, revision, observed,
                   tuple(collected["unsupported"]), complete, previous.cursor if previous else 0)
