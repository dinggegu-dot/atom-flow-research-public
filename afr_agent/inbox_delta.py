"""热监听复用的投放清单。跳过的路径不提供新入队、改名或模型授权依据。"""
from __future__ import annotations


PROBE_COUNT = 64


class InboxDelta:
    """用目录枚举自带的 inode 找新文件和换件，另行轮询同一 inode 上的原地改写。"""

    def __init__(self, before, after, known, targets, recheck):
        self.before = before
        self.after = after
        self.known = known
        self.check = set(recheck).union(targets, before.get("changed_files", ()))
        files = before.get("files", ())
        start = before.get("scan_cursor", 0)
        for index in range(min(PROBE_COUNT, len(files))):
            self.check.add(files[(start + index) % len(files)][0])
        after["scan_cursor"] = (start + PROBE_COUNT) % len(files) if files else 0
        after["changed_files"] = set()
        after["names"] = {}

    def directory(self, directory, stamp):
        current = self.after["names"][directory] = {}
        old = self.before.get("dirs", {}).get(directory)
        if not old or old[:2] != stamp[:2]:
            return {}, current
        return self.before.get("names", {}).get(directory, {}), current

    def retained(self, entry, path):
        if path in self.check or not entry.is_file(follow_symlinks=False):
            return False
        previous = self.before["confirmed"].get(path)
        excluded = previous is None
        if excluded:
            previous = self.before["excluded"].get(path)
        if previous is None:
            return False
        stamp, sha = previous
        if entry.inode() != stamp[1] or (sha in self.known) != excluded:
            return False
        self.after["excluded" if excluded else "confirmed"][path] = previous
        self.after["files"].append((path, stamp))
        return True

    def finish(self):
        # 旧路径保持原先的轮询顺序，新路径排在最后。连续追加也不能饿死原地更新。
        if prior := self.before.get("files"):
            current = dict(self.after["files"])
            kept = [(p, current.pop(p)) for p, _ in prior if p in current]
            kept.extend(current.items())
            self.after["files"] = kept
