"""监听回合结束后发布首页。仅在当前进程保留上次成功核对的页面提示。"""
import sqlite3

from . import dashboard, watch_inventory
from .library import RequestError


class WatchHome:
    def __init__(self, vault):
        self.vault = vault
        self.cache = dashboard.DashboardCache()
        self.snapshot = None
        self.protected = []

    def update(self, data, jobs, *, compact):
        active = frozenset(row["sha256"] for row in jobs.articles.values()) if jobs else frozenset()
        try:
            # 首页不展示单轮收录计数。摘要模式下两篇可以互换进度而总数不变，需另看队列。
            revision = watch_inventory.database_files(self.vault, "workflow.sqlite") if compact else None
            snapshot = ({k: v for k, v in data.items() if k not in ("collected", "settling", "renamed")},
                        active, revision)
            if snapshot != self.snapshot or self.cache.changed(self.vault, active):
                report = dashboard.refresh_canvas(
                    self.vault, active=active, cache=self.cache, warning=data.get("warning"),
                    pending_files=data.get("pending_files", 0),
                    previews_pending=data.get("previews_pending", 0),
                    circuit=data.get("circuit"), unsupported=data.get("unsupported") or (),
                )
                self.protected = report["protected_paths"]
                self.snapshot = snapshot
        except (OSError, ValueError, sqlite3.Error) as exc:
            # 暂时读不到目录时保留上次提示。无须新投放，下轮继续核对。
            self.snapshot = None
            data["dashboard_error"] = str(exc) if isinstance(exc, RequestError) else "local_io_failed"
        if self.protected:
            data["dashboard_protected_paths"] = self.protected
