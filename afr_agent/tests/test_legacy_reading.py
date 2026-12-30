"""历史迁移稿只读检索，验证真实 FTS、归档移动与受限会话。"""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID

from afr_agent import (column_views, columns, fast_index, legacy_mcp, locations,
                       reading_notes, reading_search)
from afr_agent.library import RequestError
from afr_agent.reading_store import encode
from afr_agent.tests.reading_fixture import event, ledger, topic


class LegacyReading(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.vault = self.root / "虚构归档"
        (self.vault / ".afr").mkdir(parents=True)
        old = "资料档案/虚构合成稿 · aabb3344"
        new = old.replace("资料档案/", "资料档案/综合研究/")
        (self.vault / locations.MANIFEST).write_text(encode({"version": 1, "folders": {old: new}}))
        self.row = {"source_id": str(UUID(int=1)), "snapshot": str(UUID(int=2)), "version": str(UUID(int=3)),
                    "source": f"{old}/固定原文.md", "title": "合成冷板试验"}
        self.manifest = self.vault / legacy_mcp.MANIFEST
        self.manifest.write_text(encode([self.row]))
        self.manifest.chmod(0o600)
        self.file = self.vault / new / "固定原文.md"
        self.file.parent.mkdir(parents=True)
        self.file.write_text("## e1\n\n虚构归档开头。\n\n^e1\n\n## 第 2 段\n\n虚构流量计试压。\n\n^e2\n")
        legacy = legacy_mcp.load(self.vault)
        self.sha, = legacy
        self.aid = f"a-{self.sha}-2"
        with closing(fast_index.ensure_index(self.vault, frozenset(), legacy)[0]):
            pass
        self.ev = event(source_path=self.row["source"] + "#^e2", article_title=self.row["title"], evidence_number=2,
                        support_paths=[self.row["source"] + "#^e1"])
        ledger(self.vault, {"k-1": topic(self.ev)})
        columns.sync_columns(self.vault)

    def hits(self, **options):
        return reading_search.search(self.vault, "流量计", **options)["items"]

    def test_verified_source_search_old_ledger_ids_and_anchors(self):
        result, = self.hits()
        self.assertEqual((result["type"], result["id"]), ("历史原文", self.aid))
        entry, event_entry = column_views.evidence(self.vault, [self.aid, self.ev["id"]])["items"]
        self.assertEqual(event_entry["sha256"], self.ev["sha256"])
        self.assertNotEqual(event_entry["sha256"], self.sha)
        self.assertEqual(event_entry["also"], [{"number": 1, "id": f"a-{self.sha}-1"}])
        for item in (entry, event_entry):
            self.assertTrue(item["legacy"])
            self.assertTrue(item["obsidian_uri"].endswith("%23%5Ee2"))
            self.assertIn("综合研究", item["source_path"])
            self.assertEqual([p["is_anchor"] for p in item["passage_window"]], [False, True])
            self.assertIn("流量计", item["passage_window"][1]["text"])
        self.assertEqual(self.hits(versions={self.sha}), [])
        with self.assertRaisesRegex(RequestError, "forbidden"):
            column_views.evidence(self.vault, [self.aid], versions={self.sha})
        denied, = column_views.evidence(self.vault, [self.ev["id"]], versions={self.ev["sha256"]})["items"]
        self.assertFalse(denied["obsidian_uri"])
        self.assertEqual(denied["passage_window"], [])

    def test_full_local_dossier_no_external_synthesis_or_replay(self):
        note = reading_notes.save(self.vault, {"title": "流量计"})
        permission = Mock()
        pack = reading_notes.deep_dive(self.vault, note["note_id"], synthesize=True, permission=permission)
        self.assertEqual((pack["counts"], pack["model"]), ({"历史原文": 1}, "not_permitted"))
        permission.revise.assert_not_called()
        with self.assertRaisesRegex(RequestError, "forbidden"):
            reading_notes.dossier(self.vault, note["note_id"], versions={self.sha, self.ev["sha256"]})
        self.manifest.chmod(0o644)
        self.assertEqual(self.hits(), [])
        self.assertNotIn("id", reading_notes.dossier(self.vault, note["note_id"])["items"][0])

    def test_no_fallback_to_wrong_title_obsolete_source_path_or_duplicate(self):
        ledger(self.vault, {"k-1": topic(dict(self.ev, article_title="另一份同号资料"))})
        columns.sync_columns(self.vault)
        wrong, = column_views.evidence(self.vault, [self.ev["id"]])["items"]
        self.assertEqual(wrong["obsidian_uri"], "")
        self.manifest.write_text(encode([self.row, dict(self.row, version=str(UUID(int=4)))]))
        self.assertEqual(self.hits(), [])
        self.manifest.write_text(encode([self.row]))
        self.file.write_text(self.file.read_text().replace("试压", "复测"))
        self.assertEqual(self.hits(), [])
        self.assertEqual(column_views.evidence(self.vault, [self.aid])["items"], [])

    def test_no_archive_read_on_miss_and_no_link_escape(self):
        with patch.object(legacy_mcp, "_fixed_note", side_effect=AssertionError("意外读取固定原文")):
            self.assertEqual(reading_search.search(self.vault, "不存在的分词")["items"], [])
            self.assertEqual(self.hits(versions={self.sha}), [])
        out = self.root / "外部材料"
        self.file.rename(out)
        self.file.hardlink_to(out)
        self.assertEqual(self.hits(), [])
        self.file.unlink()
        self.file.symlink_to(out)
        self.assertEqual(self.hits(), [])
        self.assertEqual(column_views.evidence(self.vault, [self.aid])["items"], [])
