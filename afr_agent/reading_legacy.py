"""历史稿的只读入口。旧事件仍用原始 ID，FTS 版本另按清单身份和原文字节校验。"""
from functools import cached_property
from pathlib import Path

from . import legacy_mcp, locations


class History:
    """仅限本机会话。请求内迟加载清单，只保留最近命中的一篇原文。"""

    def __init__(self, vault, index):
        self.vault, self.index = Path(vault), index
        self._last = None

    @cached_property
    def catalog(self):
        records = legacy_mcp.records(self.vault)
        if not records:
            return {}, {}
        mapping = locations.load(self.vault)
        by_sha, by_path = {}, {}
        for sha, title, path in self.index.execute(
                "SELECT sha256,title,source_path FROM articles WHERE is_legacy=1 AND state='legacy'"):
            path = locations.resolve(path, mapping)
            entry = records.get(path)
            if entry and title == entry[1]:
                by_sha[sha] = entry
                by_path[path] = None if path in by_path else sha
        return by_sha, by_path

    def article(self, sha, number):
        entry = self.catalog[0].get(sha)
        if not entry or type(number) is not int or number < 1:
            return None
        if not self._last or self._last.sha != sha:
            self._last = legacy_mcp.read_record(self.vault, entry)
        article = self._last
        if article and article.sha == sha and number <= len(article.parts):
            return article
        return None

    def event(self, item, resolved):
        # 早期迁移账本的 SHA 与索引身份不同。题名、唯一归档路径和段号同时匹配才开放深链。
        path, _, fragment = resolved.partition("#")
        number = item["evidence_number"]
        if fragment != f"^e{number}":
            return None
        sha = self.catalog[1].get(path)
        article = self.article(sha, number) if sha else None
        if article and article.title == item.get("article_title"):
            return article
        return None
