"""首页缓存与冷启动结果一致，首次生成与更新都保留用户手改。"""
from contextlib import closing
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from afr_agent import __main__, dashboard, domain_index, knowledge, reading_canvas, semantic, workflow
from afr_agent.tests import test_questions


class ReadingHomeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_questions.QuestionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.vault = self.fixture.vault
        self.home = self.vault / reading_canvas.HOME
        self.cache = dashboard.DashboardCache()

    def refresh(self):
        return dashboard.refresh_canvas(self.vault, cache=self.cache)

    def run_watch(self):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "afr_agent", "watch", "--once", "--settle-seconds", "0",
             "--vault", str(self.vault), "--inbox", str(self.fixture.inbox)],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "AFR_RUNTIME": "", "AFR_MODEL_CONFIG": ""},
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout)
        data = json.loads(result.stdout)
        self.assertNotIn("dashboard_error", data)
        return data

    def test_fresh_watch_has_no_links_to_unpublished_knowledge_and_no_implicit_approval(self):
        (self.fixture.inbox / "试验.md").write_text("仅供本机查看的合成内容。")
        self.assertEqual(self.run_watch()["articles"][0]["error"], "local_only")
        page = self.home.read_text()
        self.assertNotIn(knowledge.OVERVIEW, page)
        self.assertIn("快速预览", page)
        self.assertIn("当前未授权研读", page)
        self.assertTrue((self.vault / reading_canvas.ARCHIVE).is_file())
        index = domain_index.index_path(self.vault, "科技与产业")
        self.assertTrue(index.is_file())
        index.unlink()
        self.run_watch()
        self.assertFalse(index.exists())

    def test_protect_first_write_unknown_data_and_subsequent_edits(self):
        with closing(workflow.database(self.vault)):
            pass
        self.home.write_text("用户自行创建的同名文件")
        self.assertEqual(self.refresh()["protected_paths"], [reading_canvas.HOME])
        self.assertEqual(self.home.read_text(), "用户自行创建的同名文件")
        self.home.rename(self.vault / "保留的笔记.md")
        self.assertFalse(self.refresh()["protected_paths"])
        before = self.home.stat().st_mtime_ns
        with patch.object(knowledge, "_state", side_effect=AssertionError):
            self.refresh()
        self.assertEqual(self.home.stat().st_mtime_ns, before)
        page = json.loads(self.home.read_text())
        page["nodes"][0]["text"] = "手写内容"
        self.home.write_text(json.dumps(page))
        self.assertEqual(self.refresh()["protected_paths"], [reading_canvas.HOME])
        self.assertEqual(json.loads(self.home.read_text()), page)

    def test_alias_and_archive_deletion_invalidate_cached_entries(self):
        sha, folder = self.fixture.article("合成样本", "试验样本分为两个组。")
        relative = folder.relative_to(self.vault).as_posix()
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES(?,?,1,'ready')", (sha, relative))
            db.execute("INSERT INTO workflow(sha256,folder,admitted) VALUES(?,?,200)", ("a" * 64, "合成占位"))
        self.refresh()
        area = folder.parent.name
        page = folder.parent / f"{area}.canvas"
        self.assertIn(f"{relative}/文章白板.canvas", page.read_text())
        with patch.object(dashboard, "_signed_board", side_effect=AssertionError):
            self.assertFalse(self.refresh()["protected_paths"])
        receipt = semantic.receipt(self.vault, sha, "publication")
        saved = json.loads(receipt.read_bytes())
        paths = {"canvas": f"{relative}/文章白板（本轮校读）.canvas", "reading": f"{relative}/完整阅读（本轮校读）.md"}
        (folder / "文章白板.canvas").rename(self.vault / paths["canvas"])
        (folder / "完整阅读.md").rename(self.vault / paths["reading"])
        receipt.write_text(json.dumps({**saved, "paths": paths}))
        self.refresh()
        self.assertIn(paths["canvas"], page.read_text())
        (self.vault / paths["canvas"]).unlink()
        self.refresh()
        self.assertNotIn(paths["canvas"], page.read_text())
        cached = page.read_bytes()
        dashboard.refresh_canvas(self.vault)
        self.assertEqual(page.read_bytes(), cached)

    def test_live_cli_detects_republished_board_without_queue_change(self):
        sha, folder = self.fixture.article("合成别名", "合成的两组内容。")
        relative = folder.relative_to(self.vault).as_posix()
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES(?,?,1,'ready')", (sha, relative))
        paths = {"canvas": f"{relative}/文章白板（本轮校读）.canvas", "reading": f"{relative}/完整阅读（本轮校读）.md"}
        receipt = semantic.receipt(self.vault, sha, "publication")
        page = folder.parent / f"{folder.parent.name}.canvas"
        loops = []

        def step(*_):
            loops.append(None)
            if len(loops) == 1:
                self.assertIn("文章白板.canvas", page.read_text())
                (folder / "文章白板.canvas").rename(self.vault / paths["canvas"])
                (folder / "完整阅读.md").rename(self.vault / paths["reading"])
                receipt.write_text(json.dumps({**json.loads(receipt.read_bytes()), "paths": paths}))
            elif len(loops) >= 3:
                raise KeyboardInterrupt

        args = ["afr_agent", "watch", "--vault", str(self.vault), "--inbox", str(self.fixture.inbox),
                "--settle-seconds", "0"]
        with patch.object(sys, "argv", args), patch("builtins.print"), patch.object(workflow.WatchJobs, "wait", step):
            self.assertEqual(__main__.main(), 130)
        self.assertIn(paths["canvas"], page.read_text())

    def test_large_batch_progress_and_human_totals(self):
        for i in range(25):
            (self.fixture.inbox / f"虚构项目{i:03}.md").write_text(f"第 {i} 次合成试验。")
        workflow.cycle(self.vault, self.fixture.inbox, settle_seconds=0)
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("UPDATE workflow SET error='review_requires_human' WHERE rowid<=9")
        self.refresh()
        page = self.home.read_text()
        self.assertIn("需人工复核 9 篇", page)
        self.assertIn("以下为最近 6 篇", page)
        self.assertIn("最近 20 篇的进度，共 25 篇", page)
        self.assertIn("25 篇待处理", page)
        entries = reading_canvas.archive_entries(self.vault, {}, {})
        self.assertEqual(len(entries), 25)

    def test_large_archive_retains_every_link_and_protects_manual_changes(self):
        with closing(workflow.database(self.vault)):
            pass
        area = self.vault / "资料档案" / "科技与产业"
        page = area / f"{area.name}.canvas"
        folders = []
        for n in range(144):
            folder = area / f"第{n:03d}组 · {n:016x}"
            folder.mkdir(parents=True)
            (folder / "固定原文.md").write_text("合成固定原文")
            (folder / "文章白板.canvas").write_text('{"nodes":[],"edges":[]}')
            folders.append(folder.relative_to(self.vault).as_posix())
        self.assertFalse(self.refresh()["protected_paths"])
        nodes = json.loads(page.read_bytes())["nodes"]
        self.assertEqual(len(nodes), 13)
        for above, below in zip(nodes, nodes[1:]):
            self.assertLess(above["y"] + above["height"], below["y"])
        content = page.read_text()
        for folder in folders:
            for name in ("固定原文.md", "文章白板.canvas"):
                self.assertEqual(content.count(f"[[{folder}/{name}|"), 1)
        # 热监听轮转后与一次性强校验一致，用户移走的白板不应留在目录。
        end = self.vault / folders[-1]
        (end / "文章白板.canvas").rename(end / "用户保留.canvas")
        for _ in range(4):
            if self.cache.changed(self.vault, ()):
                self.refresh()
        self.assertNotIn(folders[-1] + "/文章白板.canvas", page.read_text())
        before = page.read_bytes()
        dashboard.refresh_canvas(self.vault)
        self.assertEqual(before, page.read_bytes())
        nodes[1]["text"] = "手写试验批次"
        page.write_text(json.dumps({"nodes": nodes, "edges": []}, ensure_ascii=False))
        self.assertIn(page.relative_to(self.vault).as_posix(), self.refresh()["protected_paths"])
        self.assertIn("手写试验批次", page.read_text())

    def test_external_arrival_and_last_removal_leave_a_navigable_empty_category(self):
        with closing(workflow.database(self.vault)):
            pass
        area = self.vault / "资料档案" / "科技与产业"
        area.mkdir(parents=True)
        self.refresh()
        self.refresh()
        folder = area / "独立试验"
        folder.mkdir()
        (folder / "固定原文.md").write_text("合成材料")
        page = area / f"{area.name}.canvas"
        self.assertTrue(self.cache.changed(self.vault, ()))
        self.refresh()
        self.assertIn("独立试验/固定原文.md", page.read_text())
        folder.rename(self.vault.parent / "移出")
        self.assertTrue(self.cache.changed(self.vault, ()))
        self.refresh()
        self.assertNotIn("独立试验/固定原文.md", page.read_text())
        self.assertIn(reading_canvas.ARCHIVE, page.read_text())
        page.write_text("保留的手写内容")
        self.assertIn(page.relative_to(self.vault).as_posix(), self.refresh()["protected_paths"])
        self.assertEqual(page.read_text(), "保留的手写内容")

    def test_earlier_names_arriving_each_round_do_not_starve_republication(self):
        sha, folder = self.fixture.article("最后一个试验", "合成的两组内容。")
        relative = folder.relative_to(self.vault).as_posix()
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES(?,?,1,'ready')", (sha, relative))

        def insert(prefix, count):
            for i in range(count):
                item = folder.parent / f"{prefix}-{i:03d}"
                item.mkdir()
                (item / "固定原文.md").write_text("模拟外部投放")

        insert("9", 120)
        self.refresh()
        receipt = semantic.receipt(self.vault, sha, "publication")
        page = folder.parent / f"{folder.parent.name}.canvas"
        paths = {"canvas": f"{relative}/文章白板（本轮校读）.canvas", "reading": f"{relative}/完整阅读（本轮校读）.md"}
        (folder / "文章白板.canvas").rename(self.vault / paths["canvas"])
        (folder / "完整阅读.md").rename(self.vault / paths["reading"])
        receipt.write_text(json.dumps({**json.loads(receipt.read_bytes()), "paths": paths}))
        for n in (8, 7, 6):
            insert(n, 64)
            self.refresh()
        self.assertIn(paths["canvas"], page.read_text())

    def test_legacy_folders_without_a_version_may_share_a_title(self):
        for area in ("科技与产业", "宏观与金融"):
            folder = self.vault / "资料档案" / area / "合成观察"
            folder.mkdir(parents=True)
            (folder / "固定原文.md").write_text(area)
        self.assertEqual(len(reading_canvas.archive_entries(self.vault, {}, {})), 2)

    def test_canvas_order_changes_are_distinguished_from_changed_content(self):
        (self.fixture.inbox / "甲.md").write_text("甲组试验。")
        workflow.cycle(self.vault, self.fixture.inbox, settle_seconds=0)
        self.refresh()
        page = json.loads(self.home.read_bytes())
        page["nodes"].reverse()
        ids = [item["id"] for item in page["nodes"]]
        self.home.write_text(json.dumps(page))
        (self.fixture.inbox / "乙.md").write_text("乙组试验。")
        workflow.cycle(self.vault, self.fixture.inbox, settle_seconds=0)
        self.assertFalse(self.refresh()["protected_paths"])
        self.assertEqual([item["id"] for item in json.loads(self.home.read_bytes())["nodes"]], ids)
        self.assertIn("2 篇待处理", self.home.read_text())
