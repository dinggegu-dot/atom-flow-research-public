"""一次 MCP 请求的文章范围与分页。翻页时重新读取许可，不保留跨请求授权。"""
import contextlib
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from . import legacy_mcp, locations, semantic, storage
from .intake import check_inbox_identity, inside
from .library import RequestError


SHA_PATTERN = r"[0-9a-f]{64}"
DEFAULT_LIMIT = 50


@dataclass(frozen=True)
class Access:
    versions: frozenset[str]
    allow_legacy: bool = False
    allow_finance: bool = False

    def legacy(self, vault):
        # 迁入稿只用于文章读取。不能成为研究问题、讨论或知识总结的额外许可。
        if self.allow_legacy:
            yield from legacy_mcp.iter_articles(vault)

    def page(self, vault, *, limit=DEFAULT_LIMIT, offset=0, scope_revision=None):
        native = sorted(self.versions)
        manifest = legacy_mcp.manifest_stamp(vault) if self.allow_legacy else None
        records, issue = legacy_mcp.catalog(vault) if self.allow_legacy else ({}, None)
        legacy = list(records.values())
        end = offset + limit
        more = end < len(native) + len(legacy)
        start = max(0, offset - len(native))
        checked = legacy[:max(0, end - len(native))]
        # 迁入稿的版本取决于固定原文字节。旧页只看元数据，当前页逐一打开原文。
        stamps = [legacy_mcp.record_stamp(vault, entry) for entry in checked]
        cursor = None
        if more or scope_revision is not None:
            signature = hashlib.sha256()
            for sha in native:
                signature.update(sha.encode("ascii"))
            location = locations.generation(vault) if native or legacy else None
            signature.update(json.dumps([location, manifest, issue]).encode())
            for identifiers, _, _ in legacy:
                signature.update("".join(identifiers).encode("ascii"))
            for prior in stamps[:start]:
                signature.update(json.dumps(prior).encode())
            if scope_revision is not None and scope_revision != signature.hexdigest():
                raise RequestError("revision_changed")
            if more:
                for stamp in stamps[start:]:
                    signature.update(json.dumps(stamp).encode())
                cursor = {"limit": limit, "offset": end, "scope_revision": signature.hexdigest()}

        def historical_page():
            for entry in checked[start:]:
                yield legacy_mcp.read_record(vault, entry)
            # 后页读取期间也可能有人改动前页。回复前再核对一次，不能拼接新旧目录。
            if self.allow_legacy and (manifest != legacy_mcp.manifest_stamp(vault) or any(
                    legacy_mcp.record_stamp(vault, entry) != prior for entry, prior in zip(checked, stamps))):
                raise RequestError("revision_changed")

        return native[offset:end], historical_page(), cursor, issue


def current(vault, approvals, destination, *, allow_signed, allow_new, allow_finance):
    if (isinstance(approvals, semantic.WatchApprovals) or approvals is None
            or not (allow_signed or allow_new or allow_finance)):
        return Access(semantic.approved_versions(approvals, destination=destination))
    # 显式版本、动态准入和迁入稿必须来自同一次文件读取，避免拼接撤回前后的两个范围。
    policy = semantic.read_approval_policy(approvals, destination=destination, mode=0o600)
    if not policy:
        return Access(frozenset())
    versions = set(semantic.approved_hashes(policy, "sha256"))
    finance = allow_finance and policy.get("allow_finance_context") is True
    signed = allow_signed and policy.get("allow_signed_articles") is True
    fresh = allow_new and policy.get("allow_new_articles") is True
    if not (signed or fresh):
        return Access(frozenset(versions), allow_finance=finance)
    db_path = inside(vault, ".afr/workflow.sqlite")
    if not db_path.is_file():
        return Access(frozenset(versions), signed, finance)
    try:
        with contextlib.closing(storage.connect(db_path, readonly=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if signed and "workflow" in tables:
                for (sha,) in db.execute("SELECT sha256 FROM workflow WHERE phase='ready'"):
                    if isinstance(sha, str) and re.fullmatch(SHA_PATTERN, sha):
                        versions.add(sha)
            if fresh and "automatic_admission" in tables:
                from . import workflow
                state, historical = workflow.read_baseline(inside(vault, ".afr/automatic-baseline.json"))
                inbox_path, _, inbox_inode = state["inbox"]
                check_inbox_identity(Path(inbox_path), state["inbox"])
                for (sha,) in db.execute(
                    "SELECT sha256 FROM automatic_admission WHERE inbox_path=? AND inbox_inode=?",
                    (inbox_path, inbox_inode),
                ):
                    if isinstance(sha, str) and re.fullmatch(SHA_PATTERN, sha) and sha not in historical:
                        versions.add(sha)
    except (OSError, ValueError, sqlite3.Error):
        pass
    return Access(frozenset(versions), signed, finance)
