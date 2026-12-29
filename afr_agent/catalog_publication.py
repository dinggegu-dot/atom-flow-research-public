"""发布档案分册。先核对归属，子页可读后才发布入口，入口切换后才收回旧页。"""
import json

from . import knowledge, reading_canvas as catalog
from .intake import digest, inside, source_bytes
from .library import RequestError
from .watch_inventory import stamp


def canvas_digest(content):
    indexed = knowledge._canvas_by_id(content)
    return digest(json.dumps(indexed, sort_keys=True, ensure_ascii=False).encode()) if indexed is not None else None


class Publication:
    def __init__(self, vault, saved):
        self.vault = vault
        self.saved = saved
        self.protected = {}
        self.signatures = {}

    def _read(self, relative):
        path = inside(self.vault, relative)
        self.signatures[path] = stamp(path)
        try:
            return source_bytes(path)
        except FileNotFoundError:
            return None

    def _expected(self, relative, current):
        prior = self.saved.get(relative, {})
        expected = prior.get("bytes")
        if current is None:
            return not prior
        actual = digest(current)
        if expected == actual or prior.get("nodes") and canvas_digest(current) == prior["nodes"]:
            return True
        return False

    def available(self, relative):
        try:
            if self._expected(relative, self._read(relative)):
                return True
        except (RequestError, IsADirectoryError):
            pass
        self.protected[relative] = None
        return False

    def write(self, relative, content):
        try:
            current = self._read(relative)
            prior = self.saved.get(relative, {})
            if not self._expected(relative, current):
                raise RequestError("user_edit_conflict")
            actual = digest(current) if current is not None else None
            if current == content and actual == prior.get("bytes") and prior.get("nodes"):
                return True
            path = inside(self.vault, relative)
            observed = knowledge._publish_projection(path, content, actual)
            self.signatures[path] = stamp(path)
            self.saved[relative] = {"bytes": observed, "nodes": canvas_digest(content)}
            return True
        except RequestError as exc:
            if str(exc) not in ("user_edit_conflict", "invalid_path", "unsupported_file", "file_in_progress"):
                raise
        except IsADirectoryError:
            pass
        self.protected[relative] = None
        return False

    def _unchanged(self, relative):
        path = self.vault / relative
        if self.signatures.get(path) is not None and stamp(path) == self.signatures[path]:
            return True
        self.protected[relative] = None
        return False

    def _area(self, area, group, pages, children, node, dump):
        root = catalog.catalog_path(area)
        # 手改首页可能仍依赖全部旧分册。没有成功切换入口前，不退役这些分册。
        if not self.available(root):
            return False
        content = pages.get(root)
        if content is None:
            content = catalog.empty_area_page(area, catalog.AREAS.index(area), node, dump)
        if children:
            complete = (all(self.available(path) for path in children)
                        and all(self.write(path, pages[path]) for path in children)
                        and all(self._unchanged(path) for path in children))
            if not complete:
                content = catalog.full_catalog(area, group, node, dump, None, {})
                children = []
        if not self.write(root, content) or not self._unchanged(root):
            return False
        # 切换失败时，本轮可能已写了新的末页。首页回退成功后一起收回，避免指向失效邻页。
        for relative in list(self.saved):
            if (catalog.catalog_area(relative) == area and relative not in children
                    and relative not in self.protected):
                self.write(relative, catalog.retired_catalog_page(area, node, dump, has_index=True))
        return True

    def publish(self, pages, groups, node, dump):
        fallback = {}
        for area in catalog.AREAS:
            root = catalog.catalog_path(area)
            previous = [path for path in self.saved if catalog.catalog_area(path) == area]
            if root not in pages and root not in self.saved and not previous:
                continue
            children = [path for path in pages if catalog.catalog_area(path) == area]
            group = groups.get(area, [])
            if not self._area(area, group, pages, children, node, dump) and group:
                try:
                    exists = inside(self.vault, root).is_file()
                except RequestError:
                    exists = False
                fallback[area] = (group, exists)
        archive = pages[catalog.ARCHIVE]
        if fallback:
            archive = catalog.include_protected_areas(archive, fallback, node, dump)
        self.write(catalog.ARCHIVE, archive)
        self.write(catalog.HOME, pages[catalog.HOME])
