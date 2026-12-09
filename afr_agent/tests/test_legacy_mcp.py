import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.parse import parse_qs, urlparse
from uuid import UUID

from afr_agent import intake, mcp, workflow
from afr_agent.library import RequestError


class LegacyMCPTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / "合成知识库"
        self.afr = self.vault / ".afr"
        self.afr.mkdir(parents=True)
        self.policy = self.root / "approval.json"
        self.manifest = self.afr / "legacy-import-manifest.json"
        self.old_folder = "资料档案/试验 · 01234567"
        self.folder = "资料档案/综合研究/试验 · 01234567"
        self.source_relative = f"{self.folder}/固定原文.md"
        self.source = self.vault / self.source_relative
        self.source.parent.mkdir(parents=True)
        self.opening = "台积电合成试验。"
        self.long_part = "合成段落。" * 1200
        self.note = f"# 试验\n\n## e1\n\n{self.opening}\n\n^e1\n\n## 第 2 段\n\n{self.long_part}\n\n^e2\n"
        self.source.write_text(self.note, encoding="utf-8")
        self.row = {
            "source_id": str(UUID(int=1)),
            "version": str(UUID(int=2)),
            "snapshot": str(UUID(int=3)),
            "title": "合成历史材料",
            "source": f"{self.old_folder}/固定原文.md",
            "reading": f"{self.old_folder}/完整阅读.md",
            "originals": [],
        }
        self.write_manifest([self.row])
        (self.afr / "article-locations.json").write_text(
            json.dumps({"version": 1, "folders": {self.old_folder: self.folder}}), encoding="utf-8"
        )
        self.write_policy()
        self.research = mcp.ResearchTools(self.vault, self.policy, allow_signed=True)

    def write_manifest(self, rows):
        self.manifest.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        self.manifest.chmod(0o600)

    def write_policy(self, *, enabled=True, destination="OpenAI Codex", mode=0o600):
        if self.policy.exists():
            self.policy.chmod(0o600)
        self.policy.write_text(
            json.dumps({"destination": destination, "allow_signed_articles": enabled}), encoding="utf-8"
        )
        self.policy.chmod(mode)

    def hits(self, *, research=None, scope="all"):
        if research is None:
            research = self.research
        return research.call("search_articles", {"query": "TSMC", "scope": scope})["hits"]

    def read(self, sha, *, research=None, start=1, limit=2, offset=0):
        if research is None:
            research = self.research
        return research.call("read_article", {"article_sha": sha, "start": start, "limit": limit, "offset": offset})

    def assert_source_uri(self, uri, anchor=None):
        parsed = urlparse(uri)
        self.assertEqual((parsed.scheme, parsed.netloc), ("obsidian", "open"))
        query = parse_qs(parsed.query)
        self.assertEqual(query["vault"], [self.vault.name])
        source = self.source_relative if anchor is None else f"{self.source_relative}#^{anchor}"
        self.assertEqual(query["file"], [source])

    def test_search_alias_opens_migrated_source_and_reads_unicode_pages(self):
        hit, = self.hits(scope="source")
        self.assertTrue(hit["legacy"])
        self.assertEqual(hit["source_path"], self.source_relative)
        self.assert_source_uri(hit["obsidian_uri"])
        match, = hit["matched_sources"]
        self.assertEqual(match["evidence_number"], 1)
        self.assertEqual(match["source_path"], f"{self.source_relative}#^e1")
        self.assert_source_uri(match["obsidian_uri"], "e1")
        self.assertEqual(self.hits(scope="viewpoints"), [])
        self.assertEqual(self.hits(scope="cards"), [])

        sha = hit["sha256"]
        self.assertRegex(sha, r"^[0-9a-f]{64}$")
        listing, = self.research.call("list_articles", {})["articles"]
        self.assertEqual((listing["sha256"], listing["state"]), (sha, "legacy"))
        status = self.research.call("get_workflow_status", {})
        self.assertEqual((status["authorized_articles"], status["legacy_articles"]), (1, 1))

        page = self.read(sha)
        self.assertEqual(page["sha256"], sha)
        self.assertEqual(page["total_parts"], 2)
        opening, fragment = page["parts"]
        self.assertEqual((opening["number"], opening["text"]), (1, self.opening))
        self.assertEqual(opening["path"], f"{self.source_relative}#^e1")
        self.assertEqual(fragment["number"], 2)
        self.assertGreater(len(fragment["text"]), 0)
        self.assertLess(len(fragment["text"]), len(self.long_part))
        page = self.read(sha, **page["next"])
        remaining, = page["parts"]
        self.assertEqual(fragment["text"] + remaining["text"], self.long_part)
        self.assertIsNone(page["next"])

    def test_unsigned_gate_and_policy_revocation_hide_search_list_and_read(self):
        sha = self.hits()[0]["sha256"]
        self.assert_gate_closed(sha, mcp.ResearchTools(self.vault, self.policy))
        for options in (
            {"enabled": False},
            {"enabled": 1},
            {"destination": "Google Antigravity"},
            {"mode": 0o400},
            {"mode": 0o644},
        ):
            with self.subTest(options=options):
                self.write_policy(**options)
                self.assert_gate_closed(sha, self.research)
        self.write_policy()
        policy_target = self.policy.with_name("approval-target.json")
        self.policy.rename(policy_target)
        self.policy.symlink_to(policy_target)
        self.assert_gate_closed(sha, self.research)

    def assert_gate_closed(self, sha, research):
        self.assertEqual(self.hits(research=research), [])
        self.assertEqual(research.call("list_articles", {})["articles"], [])
        status = research.call("get_workflow_status", {})
        self.assertEqual(status["authorized_articles"], 0)
        self.assertNotIn("legacy_articles", status)
        with self.assertRaisesRegex(RequestError, "^local_only$"):
            self.read(sha, research=research)

    def test_signed_and_legacy_search_merge_without_granting_topic_access_to_legacy(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        (inbox / "合成签发样本.md").write_text("台积电合成签发材料。", encoding="utf-8")
        signed, = intake.scan(self.vault, inbox)["added"]
        with workflow.database(self.vault) as db:
            db.execute(
                "INSERT INTO workflow (sha256, folder, admitted, phase) VALUES (?, ?, 0, 'ready')",
                (signed["sha256"], signed["folder"]),
            )
        hits = self.hits()
        self.assertEqual(len(hits), 2)
        legacy, = [item for item in hits if item.get("legacy")]
        self.assertEqual({item["sha256"] for item in hits}, {signed["sha256"], legacy["sha256"]})
        with self.assertRaisesRegex(RequestError, "^local_only$"):
            self.research.call("read_topic", {"article_sha": legacy["sha256"], "topic_id": 1})
        self.assertEqual(self.research.call("get_workflow_status", {})["authorized_articles"], 2)

    def test_rejects_outside_paths_symlinks_and_malformed_notes(self):
        sha = self.hits()[0]["sha256"]
        outside = self.root / "固定原文.md"
        outside.write_text(self.note, encoding="utf-8")
        for path in (str(outside), "../固定原文.md", "任意笔记/固定原文.md"):
            with self.subTest(path=path):
                self.write_manifest([{**self.row, "source": path}])
                self.assertEqual(self.hits(), [])
        self.write_manifest([self.row])
        self.source.unlink()
        self.source.symlink_to(outside)
        self.assertEqual(self.hits(), [])
        self.source.unlink()
        self.source.parent.rmdir()
        self.source.parent.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.hits(), [])
        self.source.parent.unlink()
        self.source.parent.mkdir()
        for note in (
            f"# 试验\n\n{self.opening}\n",
            f"## e1\n\n{self.opening}\n\n^e2\n",
            self.note.replace("## 第 2 段", "## e1").replace("^e2", "^e1"),
        ):
            self.source.write_text(note, encoding="utf-8")
            self.assertEqual(self.hits(), [])
        with self.assertRaisesRegex(RequestError, "^local_only$"):
            self.read(sha)

    def test_changed_source_has_a_new_id_and_rejects_the_old_id(self):
        previous = self.hits()[0]["sha256"]
        updated = f"{self.opening}新合成证据。"
        self.source.write_text(self.note.replace(self.opening, updated), encoding="utf-8")
        hit, = self.hits()
        self.assertNotEqual(hit["sha256"], previous)
        with self.assertRaisesRegex(RequestError, "^local_only$"):
            self.read(previous)
        self.assertEqual(self.read(hit["sha256"])["parts"][0]["text"], updated)

    def test_conflicting_duplicate_identity_is_rejected_in_both_manifest_orders(self):
        sha = self.hits()[0]["sha256"]
        duplicate_path = "资料档案/重复试验 · 89abcdef/固定原文.md"
        duplicate = self.vault / duplicate_path
        duplicate.parent.mkdir()
        duplicate.write_text(self.note, encoding="utf-8")
        duplicate_row = {**self.row, "source": duplicate_path}
        for rows in ([self.row, duplicate_row], [duplicate_row, self.row]):
            self.write_manifest(rows)
            self.assertEqual(self.hits(), [])
            with self.assertRaisesRegex(RequestError, "^local_only$"):
                self.read(sha)
