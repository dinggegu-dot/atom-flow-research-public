"""大批量新材料走真实监听调度，全部在本机冻结。"""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from afr_agent import dashboard, intake, presentation, progress, reading_canvas, workflow
from afr_agent.inbox_delta import IntakeWindow
from afr_agent.library import RequestError


class WatchBurstTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.vault, self.inbox = root / "vault", root / "inbox"
        self.vault.mkdir()
        self.inbox.mkdir()

    def write(self, name, text):
        path = self.inbox / f"{name}.md"
        path.write_text(text)
        return intake.digest(path.read_bytes())

    def tick(self, jobs, **options):
        return workflow.cycle(self.vault, self.inbox, jobs=jobs, settle_seconds=0, **options)

    def test_first_pages_are_readable_and_earlier_names_cannot_starve_the_old_queue(self):
        initial = [self.write(f"批次{i:02}", f"合成批次{i}号，涵盖一组材料。") for i in range(12)]
        with workflow.WatchJobs(intake_batch_size=3) as jobs:
            with patch.object(presentation, "evidence_for", side_effect=AssertionError):
                first = self.tick(jobs)
            self.assertEqual((first["collected"], first["pending_files"]), (3, 9))
            self.assertFalse(jobs.idle)
            self.assertFalse(jobs.inventory.complete)
            self.assertEqual({r["sha256"] for r in first["articles"]}, set(initial[:3]))
            for row in first["articles"]:
                self.assertTrue((self.vault / row["folder"] / "快速预览.md").is_file())
            dashboard.refresh_canvas(self.vault, pending_files=first["pending_files"])
            self.assertIn("还有 9 个文件待收录", (self.vault / reading_canvas.HOME).read_text())
            with patch("time.sleep") as sleep:
                jobs.wait(900)
                self.assertLessEqual(sleep.call_args.args[0], 0.01)
            for i in range(3):
                self.write(f"0000{i}", f"新到{i}")
                row = self.tick(jobs)
                self.assertEqual(row["collected"], 3)
            self.assertEqual({r["sha256"] for r in row["articles"]}, set(initial))
            self.assertEqual(self.tick(jobs)["collected"], 3)
            self.assertNotIn("pending_files", self.tick(jobs))
            self.assertTrue(jobs.idle)
            self.assertEqual(progress.summary(self.vault)["articles"]["local_only"], 15)

    def test_pending_paths_cannot_admit_removed_or_replaced_bytes_and_restart_is_idempotent(self):
        initial = [self.write(f"{i:02}", f"原来{i}") for i in range(10)]
        with workflow.WatchJobs(intake_batch_size=2) as jobs:
            first = self.tick(jobs)
            self.assertEqual(first["pending_files"], 8)
            (self.inbox / "02.md").unlink()
            changed = self.write("03", "调换后的版本")
            second = self.tick(jobs)
            self.assertEqual({r["sha256"] for r in second["articles"]}, {*initial[:2], changed})
        with workflow.WatchJobs(intake_batch_size=4) as jobs:
            for _ in range(5):
                current = self.tick(jobs)
                if not current.get("pending_files"):
                    break
            self.assertEqual({r["sha256"] for r in current["articles"]}, {*initial[:2], changed, *initial[4:]})
            self.assertEqual(len(current["articles"]), 9)
            self.assertEqual(self.tick(jobs)["collected"], 0)

    def test_failed_source_and_duplicate_do_not_consume_slots_or_block_renaming(self):
        (self.inbox / "00.docx").write_bytes(b"broken")
        first = self.write("export_1", "合成无名稿")
        self.write("export_2", "合成无名稿")
        other = self.write("export_3", "另一份合成材料")
        with workflow.WatchJobs(intake_batch_size=1) as jobs:
            total = 0
            for _ in range(6):
                row = self.tick(jobs, rename_generic=True)
                self.assertLessEqual(row["collected"], 1)
                total += row["collected"]
                if not row.get("pending_files"):
                    break
            self.assertEqual(total, 2)
            self.assertNotIn("pending_files", row)
            self.assertTrue(row["errors"])
            self.assertEqual({r["sha256"] for r in row["articles"]}, {first, other})
            self.assertEqual(len([p for p in self.inbox.glob("*.md") if not p.name.startswith("export")]), 3)

    def test_unreadable_files_do_not_form_an_immediate_retry_loop(self):
        self.write("00", "合成可读样本")
        for i in range(1, 8):
            self.write(f"{i:02}", f"暂时无法读取的合成样本{i}")
        identify = intake._identify

        def unavailable(db, path, stamp, **kwargs):
            if path.parent == self.inbox and path.name != "00.md":
                raise PermissionError
            return identify(db, path, stamp, **kwargs)

        with workflow.WatchJobs(intake_batch_size=2) as jobs:
            with patch.object(intake, "_identify", side_effect=unavailable):
                for _ in range(18):
                    row = self.tick(jobs)
                    if not row.get("pending_files"):
                        break
                self.assertNotIn("pending_files", row)
                self.assertEqual(len(row["errors"]), 7)
                self.assertIsNone(jobs._settle_at)
            for _ in range(5):
                row = self.tick(jobs)
            self.assertEqual(len(row["articles"]), 8)

    def test_damaged_sources_are_visible_without_reparsing_and_recover_on_correction(self):
        from docx import Document

        broken = self.inbox / "坏件.docx"
        broken.write_bytes(b"broken")
        pdf = self.inbox / "无效.pdf"
        pdf.write_bytes(b"")
        with workflow.WatchJobs(intake_batch_size=2) as jobs, patch.object(
                intake, "_extract", wraps=intake._extract) as parse:
            report = self.tick(jobs)
            self.assertEqual({e["error"] for e in report["errors"]}, {"invalid_docx", "invalid_pdf"})
            self.assertIsNotNone(jobs.idle)
            for _ in range(5):
                self.assertEqual(self.tick(jobs)["errors"], report["errors"])
            self.assertEqual(parse.call_count, 2)
            self.write("好的材料", "这是另外的合成材料。")
            self.assertEqual(self.tick(jobs)["errors"], report["errors"])
            self.assertEqual(parse.call_count, 3)
            pdf.unlink()
            document = Document()
            document.add_paragraph("已替换的合成材料。")
            document.save(broken)
            corrected = self.tick(jobs)
            self.assertEqual(len(corrected["articles"]), 2)
            self.assertFalse(corrected["errors"])
            self.assertEqual(parse.call_count, 4)

    def test_no_implicit_grant_after_baseline_or_in_the_middle_of_a_queue(self):
        self.write("old", "已有历史")
        workflow.seed_baseline(self.vault, self.inbox)
        for i in range(4):
            self.write(f"new{i}", f"新样例{i}")
        policy = self.vault.parent / "policy.json"
        policy.touch(mode=0o600)
        policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": []}))
        with workflow.WatchJobs(intake_batch_size=1) as jobs, patch.object(workflow, "process_article", side_effect=AssertionError) as caller:
            for n in range(9):
                if n == 2:
                    policy.chmod(0o644)
                row = self.tick(jobs, approvals=policy, new_articles=True)
                if not row.get("pending_files"):
                    break
            caller.assert_not_called()
            self.assertEqual(len(row["articles"]), 5)
            self.assertTrue(all(item["error"] == "local_only" for item in row["articles"]))

    def test_single_pass_and_compact_output_preserve_counts_without_titles_or_ids(self):
        shas = [self.write(f"不打印的文档标题{i:02}", f"合成原件{i}") for i in range(25)]
        args = [sys.executable, "-B", "-m", "afr_agent", "watch", "--once", "--vault", str(self.vault),
                "--inbox", str(self.inbox), "--summary", "--settle-seconds", "0", "--intake-batch-size", "1"]
        result = subprocess.run(args, text=True, capture_output=True, timeout=30,
                                env={**os.environ, "AFR_RUNTIME": "", "AFR_MODEL_CONFIG": ""})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertNotIn(shas[0], result.stdout)
        self.assertNotIn("不打印", result.stdout)
        self.assertEqual((report["collected"], report["total"], report["pending_files"]), (25, 25, 0))
        self.assertEqual(report["article_errors"], {"local_only": 25})

    def test_summary_matches_full_status_after_external_queue_repair(self):
        from contextlib import closing

        shas = [self.write(f"合成{i}", f"本机版本{i}") for i in range(4)]
        with workflow.WatchJobs(intake_batch_size=4) as jobs:
            data = self.tick(jobs, compact=True)
            self.assertNotIn("articles", data)
            self.assertEqual(progress.watch_summary(data)["total"], 4)
            self.tick(jobs, compact=True)
            with closing(workflow.database(self.vault)) as db, db:
                db.execute("DELETE FROM workflow WHERE sha256=?", (shas[2],))
                db.execute("UPDATE workflow SET error='review_requires_human' WHERE sha256=?", (shas[1],))
                db.execute("UPDATE workflow SET error='requires_ocr' WHERE sha256=?", (shas[0],))
            fixed = progress.watch_summary(self.tick(jobs, compact=True))
            self.assertEqual(fixed["total"], 4)
            self.assertEqual(fixed["article_errors"],
                             {"local_only": 2, "review_requires_human": 1, "requires_ocr": 1})
            self.assertEqual(fixed, progress.watch_summary(self.tick(jobs)))

    def test_preview_error_keeps_raw_data_and_can_be_retried_after_restart(self):
        self.write("一", "正文")
        with workflow.WatchJobs(intake_batch_size=10) as jobs, \
                patch.object(presentation, "preview_on_intake", side_effect=OSError):
            current = self.tick(jobs)
        row, = current["articles"]
        self.assertTrue((self.vault / row["folder"] / "固定原文.md").is_file())
        self.assertEqual(current["previews_pending"], 1)
        self.assertEqual(progress.watch_summary(current)["previews_pending"], 1)
        dashboard.refresh_canvas(self.vault, previews_pending=1)
        self.assertIn("1 篇预览待补写", (self.vault / reading_canvas.HOME).read_text())
        summary = progress.summary(self.vault, attention=True)
        self.assertEqual(summary["intake"]["previews_pending"], 1)
        issue, = summary["attention"]["materials"]["items"]
        self.assertEqual(issue["preview_retry_at"], 0)
        self.assertIn("固定原文", issue["preview_action"])
        (self.inbox / "一.md").unlink()
        # 重启后仍能从已核验档案补出预览。用户后来删除的预览不会被补回去。
        with workflow.WatchJobs(intake_batch_size=10) as jobs:
            replay = self.tick(jobs)
        self.assertNotIn("previews_pending", replay)
        self.assertEqual(replay["collected"], 0)
        preview = self.vault / row["folder"] / "快速预览.md"
        self.assertIn("固定原文", preview.read_text())
        preview.unlink()
        with workflow.WatchJobs(intake_batch_size=10) as jobs:
            self.tick(jobs)
        self.assertFalse(preview.exists())

    def test_previews_retry_with_backoff_and_preserve_an_intervening_edit(self):
        self.write("一", "可读原件")
        with workflow.WatchJobs(intake_batch_size=10) as jobs:
            with patch.object(presentation, "preview_on_intake", side_effect=OSError) as writer:
                self.tick(jobs)
                row, = self.tick(jobs)["articles"]
                for _ in range(4):
                    self.assertEqual(self.tick(jobs)["previews_pending"], 1)
                self.assertEqual(writer.call_count, 2)
            preview = self.vault / row["folder"] / "快速预览.md"
            preview.write_text("## 自由笔记\n这是我的补充。")
            with patch("time.time", return_value=time.time() + 10):
                self.assertNotIn("previews_pending", self.tick(jobs))
            self.assertEqual(preview.read_text(), "## 自由笔记\n这是我的补充。")
            self.assertEqual(progress.summary(self.vault)["intake"]["previews_pending"], 0)

    def test_expired_window_cannot_starve_oldest_path(self):
        with patch("afr_agent.inbox_delta.time.monotonic", side_effect=[0, 1]):
            window = IntakeWindow(4, ("z", "a", "b"))
            self.assertFalse(window.hold("a", 0))
            self.assertTrue(window.hold("b", 1))
            self.assertFalse(window.hold("z", 1))
        for invalid in (0, -1, 257, True):
            with self.assertRaises(RequestError):
                workflow.WatchJobs(intake_batch_size=invalid)
