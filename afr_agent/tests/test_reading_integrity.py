"""从索引到阅读台的原文定位，可随同一文件的修改和恢复立即变化。"""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from afr_agent import column_views, fast_index, reading_canvas, reading_search, storage
from afr_agent.tests.reading_fixture import event, index


class ReadingIntegrity(unittest.TestCase):
    def setUp(self):
        self.vault = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ev = event()
        index(self.vault, [self.ev])
        self.path = self.vault / self.ev["source_path"].split("#")[0]
        self.raw = self.path.read_text()
        self.sha = self.ev["sha256"]

    def page(self, *numbers):
        return column_views.evidence(self.vault, [f"a-{self.sha}-{n}" for n in numbers])["items"]

    def test_changed_anchor_never_links_to_unverified_text(self):
        for body in (self.raw.replace("^e3", ""), self.raw + "\n^e3\n", self.raw + "\n另一段 ^e3\n",
                     self.raw.replace("18台", "19台"), self.raw.replace("第 3 段", "第 4 段")):
            self.path.write_text(body)
            item, following = self.page(3, 5)
            self.assertEqual((item["obsidian_uri"], item["source_path"]), ("", ""))
            self.assertEqual(item["source_status"], "changed")
            self.assertNotIn("19台", str(item))
            self.assertTrue(following["obsidian_uri"])
        self.path.write_text(self.raw.replace("第 3 段", "e3"))
        with patch.object(reading_canvas, "source_bytes", wraps=reading_canvas.source_bytes) as read:
            self.assertTrue(all(i["obsidian_uri"] for i in self.page(1, 2, 3)))
            self.assertEqual(read.call_count, 1)
        self.path.unlink()
        self.assertFalse(self.page(3)[0]["obsidian_uri"])

    def test_viewpoint_does_not_invent_a_link_to_paragraph_one(self):
        ref = [("观点", self.sha, self.ev["viewpoint_id"])]
        with closing(storage.connect(self.vault / fast_index.INDEX_PATH)) as db:
            for raw in ("[]", '[{"number":true}]', '[{"number":77}]', 'null'):
                db.execute("UPDATE viewpoints SET evidence_json=?", (raw,))
                db.commit()
                item, = reading_search.materialize(self.vault, ref, "云沚")
                self.assertNotIn("id", item)
                self.assertEqual(item["text"], self.ev["claim"])
            db.execute("""UPDATE viewpoints SET evidence_json='[{"number":77},{"number":3}]'""")
            db.commit()
            item, = reading_search.materialize(self.vault, ref, "云沚")
            self.assertEqual(item["id"], f"a-{self.sha}-3")
