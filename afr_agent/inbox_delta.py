"""热监听复用的投放清单。跳过的路径不提供新入队、改名或模型授权依据。"""
from __future__ import annotations

import time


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


class IntakeWindow:
    """首批先给出预览，随后优先处理上轮未读的路径。队列只决定顺序，不能证明文件身份。"""

    def __init__(self, maximum, previous=()):
        self.previous = previous
        self.maximum = maximum if previous else min(8, maximum)
        self.due = set(previous[:self.maximum])
        self.later = set(previous[self.maximum:])
        self.deferred = {}
        self.deadline = None

    def postponed(self, path):
        # 尚未轮到的路径不查元数据，更不会参与收录。到期时重新从当前目录取得。
        if path in self.later:
            self.deferred[path] = None
            return True
        return False

    def hold(self, path, added):
        if self.due and path not in self.due:
            return True
        self.due.discard(path)
        if self.deadline is None or added == 0:
            self.deadline = time.monotonic() + 0.2
        # 只在文件边界暂停。至少接收一个版本，坏件和旧版重查不能耗尽首批名额。
        oldest = self.previous and path == self.previous[0]
        return added >= self.maximum or (not oldest and added > 0 and time.monotonic() >= self.deadline)

    def pending(self):
        # 保持首次被推迟的顺序，新到且按名称排在最前的材料也不能插队。
        retained = [path for path in self.previous if path in self.deferred]
        return tuple(dict.fromkeys([*retained, *self.deferred]))
