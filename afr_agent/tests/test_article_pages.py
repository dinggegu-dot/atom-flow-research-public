"""分页沿用文章身份，按调用检查许可，只读当页材料。"""
from contextlib import closing
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from afr_agent import intake, legacy_mcp, locations, mcp, presentation, semantic, storage
from afr_agent.library import RequestError


class ArticlePageTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.vault = Path(temp).resolve() / "合成库"
        inbox = self.vault.parent / "投放"
        self.vault.mkdir()
        inbox.mkdir()
        for i in range(53):
            (inbox / f"资料{i}.md").write_text(f"# 资料示例{i}\n\n样本编号 {i}，核对第 3 段。")
        self.folders = {row["sha256"]: self.vault / row["folder"]
                        for row in intake.scan(self.vault, inbox)["added"]}
        self.versions = sorted(self.folders)
        self.policy = self.vault.parent / "policy.json"
        self.policy.touch(mode=0o600)
        self.enable(self.versions)
        self.tools = mcp.ResearchTools(self.vault, self.policy, allow_signed=True)

    def enable(self, versions, *, legacy=False, destination="OpenAI Codex"):
        self.policy.write_text(json.dumps(dict(destination=destination, sha256=versions,
                                               allow_signed_articles=legacy)))

    def listing(self, **kwargs):
        return self.tools.call("list_articles", kwargs)

    def test_first_page_uses_only_one_proof_per_slot_and_tool_result_next(self):
        with patch.object(presentation, "source_digest", wraps=presentation.source_digest) as read:
            page = self.listing()
        self.assertEqual(read.call_count, 50)
        self.assertEqual([item["sha256"] for item in page["articles"]], self.versions[:50])
        self.assertEqual(page["next"]["offset"], 50)
        parsed = mcp.tool_result(self.tools, {"name": "list_articles", "arguments": page["next"]})
        final = json.loads(parsed["content"][0]["text"])
        self.assertNotIn("next", final)
        self.assertEqual([row["sha256"] for row in final["articles"]], self.versions[50:])
        self.assertEqual(self.listing(offset=10**30), {"articles": []})
        for invalid in ({"offset": -1}, {"limit": True}, {"limit": 101}, {"limit": 0}, {"scope_revision": ""}):
            with self.assertRaisesRegex(RequestError, "invalid_request"):
                self.listing(**invalid)

    def test_policy_is_checked_again_before_reading_any_later_page(self):
        next_page = self.listing(limit=2)["next"]
        with patch.object(mcp, "evidence_for", side_effect=AssertionError), \
                patch.object(legacy_mcp, "read_record", side_effect=AssertionError):
            self.enable(self.versions[1:])
            with self.assertRaisesRegex(RequestError, "revision_changed"):
                self.listing(**next_page)
            self.enable(self.versions, destination="Google Antigravity")
            self.assertEqual(self.listing(), {"articles": []})
            with self.assertRaisesRegex(RequestError, "revision_changed"):
                self.listing(**next_page)
            self.enable(self.versions)
            self.policy.chmod(0o644)
            with self.assertRaisesRegex(RequestError, "revision_changed"):
                self.listing(**next_page)
        self.policy.chmod(0o600)
        self.assertEqual(self.listing(**next_page)["articles"][0]["sha256"], self.versions[2])

    def test_research_pack_never_combines_flags_from_two_different_policy_reads(self):
        previous = dict(sha256=self.versions[:2], destination="OpenAI Codex")
        current = dict(sha256=[], allow_finance_context=True, destination="OpenAI Codex")
        tools = mcp.ResearchTools(self.vault, self.policy, allow_finance_context=True)
        request = dict(query="样本", include_finance_context=True)
        with patch.object(semantic, "read_approval_policy", side_effect=(previous, current)) as read, \
                patch.object(mcp.fast_index, "build_research_pack", return_value={}) as create:
            tools.call("build_research_pack", request)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(create.call_args.args[1], set(self.versions[:2]))
            self.assertFalse(create.call_args.kwargs["include_finance_context"])
            self.assertFalse(create.call_args.kwargs["include_finance_feedback"])
            tools.call("build_research_pack", request)
            self.assertEqual(read.call_count, 2)
            self.assertFalse(create.call_args.args[1])
            self.assertTrue(create.call_args.kwargs["include_finance_context"])

    def test_skipping_damaged_article_never_borrows_the_next_slot(self):
        broken = self.versions[0]
        (self.folders[broken] / "固定原文.md").write_text("不应读取的外部手改。")
        with patch.object(mcp, "evidence_for", wraps=mcp.evidence_for) as read:
            page = self.listing(limit=1)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(page["articles"], [])
        self.assertEqual(page["unavailable"], [broken])
        self.assertNotIn("外部手改", str(page))
        self.assertEqual(self.listing(**page["next"])["articles"][0]["sha256"], self.versions[1])
        response = self.tools.call("search_articles", {"query": "样本编号", "scope": "source", "limit": 3})
        self.assertEqual([entry["sha256"] for entry in response["hits"]], self.versions[1:4])

    def test_legacy_pages_open_only_requested_records_and_recheck_both_gates(self):
        entries = []
        for i in range(3):
            folder = self.vault / f"资料档案/迁入样本 · {i:08x}"
            folder.mkdir()
            source = folder / "固定原文.md"
            source.write_text(f"# 样本\n\n## e1\n\n合成旧稿第{i}份\n\n^e1\n")
            entries.append(dict(source_id=str(UUID(int=i+1)), version=str(UUID(int=i+10)),
                                snapshot=str(UUID(int=i+20)), title=f"迁入样本{i}",
                                source=source.relative_to(self.vault).as_posix()))
        manifest = self.vault / legacy_mcp.MANIFEST
        manifest.touch(mode=0o600)
        manifest.write_text(json.dumps(entries))
        self.enable(self.versions[:3], legacy=True)
        with patch.object(legacy_mcp, "read_record", wraps=legacy_mcp.read_record) as old, \
                patch.object(semantic, "read_approval_policy", wraps=semantic.read_approval_policy) as policy:
            first = self.listing(limit=2)
            self.assertEqual((policy.call_count, old.call_count), (1, 0))
            mixed = self.listing(**first["next"])
            self.assertEqual((policy.call_count, old.call_count), (2, 1))
            self.assertEqual([article["state"] for article in mixed["articles"]], ["review_pending", "legacy"])
            last = self.listing(**mixed["next"])
            self.assertEqual((policy.call_count, old.call_count), (3, 3))
            self.assertEqual([article["title"] for article in last["articles"]], ["迁入样本1", "迁入样本2"])
            manifest.write_text(json.dumps(entries[::-1]))
            with self.assertRaisesRegex(RequestError, "revision_changed"):
                self.listing(**mixed["next"])
            manifest.write_text(json.dumps(entries))
            self.enable(self.versions[:3])
            with self.assertRaisesRegex(RequestError, "revision_changed"):
                self.listing(**mixed["next"])
            self.enable(self.versions[:3], legacy=True)
            strict = mcp.ResearchTools(self.vault, self.policy)
            self.assertEqual(len(strict.call("list_articles", {})["articles"]), 3)
            self.assertEqual(old.call_count, 3)

    def test_legacy_cursor_rejects_prior_page_change_even_at_the_same_name_size_and_mtime(self):
        rows, files = [], []
        for i in range(3):
            folder = self.vault / f"资料档案/迁入 · {i:08x}"
            folder.mkdir()
            path = folder / "固定原文.md"
            path.write_text(f"## e1\n\n第{i}组甲。\n\n^e1\n")
            rows.append(dict(source_id=str(UUID(int=i+1)), version=str(UUID(int=i+10)),
                             snapshot=str(UUID(int=i+20)), title=f"迁入样本{i}",
                             source=path.relative_to(self.vault).as_posix()))
            files.append(path)
        manifest = self.vault / legacy_mcp.MANIFEST
        manifest.touch(mode=0o600)
        manifest.write_text(json.dumps(rows))
        self.enable([], legacy=True)
        first = files[0]
        for atomic in (False, True):
            cursor = self.listing(limit=1)["next"]
            original = first.stat()
            target = first.with_suffix(".tmp") if atomic else first
            target.write_text(first.read_text().replace("甲", "乙") if not atomic else first.read_text().replace("乙", "丙"))
            os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
            if atomic:
                target.replace(first)
            with patch.object(legacy_mcp, "read_record", side_effect=AssertionError), \
                    self.assertRaisesRegex(RequestError, "revision_changed"):
                self.listing(**cursor)
        files[1].write_text("损坏内容不应出现在响应里")
        page = self.listing(**self.listing(limit=1)["next"])
        self.assertEqual(page["unavailable_legacy"], 1)
        self.assertEqual(page["articles"], [])
        self.assertNotIn("损坏内容", str(page))
        self.assertEqual(self.listing(**page["next"])["articles"][0]["title"], "迁入样本2")

        read = legacy_mcp.read_record

        def changed(vault, entry):
            result = read(vault, entry)
            first.write_text(first.read_text().replace("丙", "丁"))
            return result

        next_page = self.listing(limit=1)["next"]
        with patch.object(legacy_mcp, "read_record", changed), self.assertRaisesRegex(RequestError, "revision_changed"):
            self.listing(**next_page)
        first.write_text(first.read_text().replace("丁", "丙"))
        with patch.object(legacy_mcp, "read_record", changed), self.assertRaisesRegex(RequestError, "revision_changed"):
            self.listing(limit=1)

    def test_one_catalog_read_per_native_page_and_no_grant_means_no_access(self):
        with patch.object(locations, "load", wraps=locations.load) as mapping, \
                patch.object(storage, "connect", wraps=storage.connect) as database, \
                patch.object(presentation, "source_digest", wraps=presentation.source_digest) as original:
            self.assertEqual(len(self.listing()["articles"]), 50)
            self.assertEqual((mapping.call_count, database.call_count, original.call_count), (1, 1, 50))
            self.tools.call("search_articles", {"query": "样本编号", "scope": "source"})
            self.assertEqual((mapping.call_count, database.call_count, original.call_count), (2, 2, 103))
            self.enable([])
            self.assertEqual(self.listing()["articles"], [])
            self.assertEqual(self.tools.call("search_articles", {"query": "样本编号"})["hits"], [])
            self.assertEqual((mapping.call_count, database.call_count, original.call_count), (2, 2, 103))
        broken = self.versions[0]
        file = self.folders[broken] / "原件.md"
        copy = file.with_suffix(".new")
        copy.write_bytes(file.read_bytes().replace(b"0", b"X") + b" ")
        copy.replace(file)
        self.enable(self.versions)
        self.assertEqual(self.listing()["unavailable"], [broken])
        result = self.tools.call("search_articles", {"query": "样本编号", "limit": 60, "scope": "source"})
        self.assertEqual(len(result["hits"]), 52)
        self.assertNotIn(broken, {item["sha256"] for item in result["hits"]})

    def test_replacing_the_mapping_during_a_query_cannot_mix_two_catalogs(self):
        manifest = self.vault / locations.MANIFEST
        manifest.write_text(json.dumps(dict(version=1, folders={})))
        read = presentation.source_digest

        def replace(path):
            if not called:
                called.append(True)
                copy = manifest.with_suffix(".swap")
                copy.write_bytes(manifest.read_bytes())
                copy.replace(manifest)
            return read(path)

        for name, request in (("list_articles", {}), ("search_articles", {"query": "样本编号"})):
            called = []
            with patch.object(presentation, "source_digest", replace), self.assertRaisesRegex(RequestError, "revision_changed"):
                self.tools.call(name, request)
            self.assertTrue(called)
        self.assertEqual(self.listing(limit=2)["articles"][0]["sha256"], self.versions[0])

    def test_receipt_missing_and_manifest_broken_keep_healthy_rows_without_disclosing_bad_data(self):
        with closing(storage.connect(self.vault / ".afr/intake.sqlite")) as db, db:
            db.execute("DELETE FROM receipts WHERE sha=?", (self.versions[0],))
        manifest = self.vault / legacy_mcp.MANIFEST
        manifest.touch(mode=0o600)
        manifest.write_text("这不是一份有效的迁入清单")
        self.assertNotIn("legacy_manifest_error", self.listing(limit=1))
        self.enable(self.versions[:2], legacy=True)
        page = self.listing()
        self.assertEqual(page["unavailable"], [self.versions[0]])
        self.assertEqual(page["legacy_manifest_error"], "invalid_legacy_manifest")
        self.assertEqual(page["articles"][0]["sha256"], self.versions[1])
        self.assertNotIn("有效的迁入清单", str(page))
        manifest.write_text('[{"title":"只有标题"}]')
        self.assertEqual(self.listing()["legacy_manifest_error"], "partial_legacy_manifest")
        self.enable(self.versions[:1])
        self.assertEqual(self.listing(), {"articles": [], "unavailable": [self.versions[0]]})

    def test_archive_update_between_native_pages_invalidates_the_previous_cursor(self):
        next_page = self.listing(limit=1)["next"]
        (self.vault / locations.MANIFEST).write_text(json.dumps(dict(version=1, folders={})))
        with self.assertRaisesRegex(RequestError, "revision_changed"):
            self.listing(**next_page)
        self.assertEqual(self.listing(**self.listing(limit=1)["next"])["articles"][0]["sha256"], self.versions[1])
