"""只用合成材料检查草稿归属、缺页统计和故障后的读取。"""
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from afr_agent import intake, material_quality, presentation, semantic, storage, workflow


class QualityReceiptTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.vault, self.inbox, self.policy = (root / name for name in ("vault", "inbox", "policy"))
        self.vault.mkdir()
        self.inbox.mkdir()
        self.policy.touch(mode=0o600)
        self.db = self.vault / ".afr/intake.sqlite"
        self.path = self.inbox / "合成试验.md"

    def collect(self):
        self.path.write_text("合成试验采用统一口径。")
        self.sha = intake.scan(self.vault, self.inbox)["added"][0]["sha256"]
        self.folder, _ = presentation.evidence_for(self.vault, self.sha)
        self.preview = self.folder / presentation.PREVIEW_FILENAME
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [self.sha]}))

    def sign(self):
        text = self.path.read_text()
        group = dict(start=1, end=1, title="合成口径", branch="试验", summary=text, argument=text)
        with patch.object(semantic.codex, "run_structured", side_effect=[
                {"groups": [group]}, {"passed": True, "issues": []}]):
            result = semantic.process(self.vault, self.sha, self.policy, preserve_original=True)
        self.assertEqual(result["state"], "published")

    def test_previews_are_source_specific_and_retire_only_without_user_edits(self):
        self.collect()
        workflow.cycle(self.vault, self.inbox, settle_seconds=0)
        self.assertIsNotNone(presentation.write_fast_preview(self.vault, self.sha))
        self.assertNotIn("正在后台", self.preview.read_text())
        self.preview.write_text(self.preview.read_text() + "\n## 自由笔记\n请保留我的口径核对。\n")
        before = self.preview.read_bytes()
        self.sign()
        self.assertEqual(before, self.preview.read_bytes())
        with closing(storage.connect(self.db, readonly=True)) as db:
            self.assertEqual(db.execute("SELECT preview_protected FROM material_quality").fetchone()[0], 1)

    def test_preexisting_preview_without_ownership_is_never_removed(self):
        self.collect()
        self.preview.write_text("我自己维护的预览")
        self.assertIsNone(presentation.write_fast_preview(self.vault, self.sha))
        self.sign()
        self.assertEqual(self.preview.read_text(), "我自己维护的预览")

    def test_new_empty_document_is_visible_without_model_or_automatic_retry(self):
        self.path.write_text("")
        sha = intake.digest(b"")
        self.policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
        with patch.object(workflow, "process_article", side_effect=AssertionError) as model:
            result = workflow.cycle(self.vault, self.inbox, self.policy, settle_seconds=0)
            self.assertEqual(workflow.cycle(self.vault, self.inbox, self.policy, settle_seconds=0)["collected"], 0)
        model.assert_not_called()
        row, = result["articles"]
        self.assertEqual((row["error"], row["attempts"], row["next_at"]), ("requires_ocr", 0, 0))
        preview = self.vault / row["folder"] / presentation.PREVIEW_FILENAME
        self.assertIn("未提取到正文", preview.read_text())
        self.assertIn("打开原件", preview.read_text())

    def test_old_receipt_backfill_and_deleted_archive_restore_keep_the_same_fixed_bytes(self):
        self.collect()
        fixed = self.folder / "固定原文.md"
        original = fixed.read_bytes()
        with closing(storage.connect(self.db)) as db, db:
            db.execute("DROP TABLE material_quality")
        self.assertFalse(intake.scan(self.vault, self.inbox)["errors"])
        with closing(storage.connect(self.db, readonly=True)) as db:
            self.assertEqual(db.execute("SELECT part_count FROM material_quality").fetchone(), (1,))
        fixed.unlink()
        with patch.object(intake, "units", side_effect=AssertionError):
            result = intake.scan(self.vault, self.inbox)
        self.assertFalse(result["errors"])
        self.assertEqual(fixed.read_bytes(), original)

    def test_format_scope_does_not_count_as_a_bad_page(self):
        with closing(storage.connect(self.vault / "meta.sqlite")) as db:
            material_quality.initialize(db)
            material_quality.record(db, {"sha256": "0" * 64, "parts": [{"kind": "table"}],
                                         "gaps": [*material_quality.COVERAGE_NOTES, "第 2 页需要 OCR",
                                                  "第 5 页无可读文字（可能为纯图页）"]})
            self.assertEqual(db.execute("SELECT table_count,warning_count,ocr_pages FROM material_quality").fetchone(),
                             (1, 2, "[2, 5]"))
