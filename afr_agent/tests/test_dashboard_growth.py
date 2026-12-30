"""首页缓存与冷启动结果一致，首次生成与更新都保留用户手改。"""
from contextlib import closing, redirect_stdout
import io
import json
import os
import random
import subprocess
import sys
import unittest
from unittest.mock import patch

from afr_agent import (__main__, catalog_publication, dashboard, domain_index, intake, knowledge, locations,
                       reading_canvas, semantic, storage, vault_links, workflow)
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
        self.assertIn("已收录 1 篇", page)
        self.assertIn("1 篇仅本机阅读", page)
        self.assertIn("固定原文.md|", page)
        for word in ("缺少计时回执", "待处理", "0 篇可读", "等待研读许可", "排队", "这批有哪些变化"):
            self.assertNotIn(word, page)
        self.assertTrue((self.vault / reading_canvas.ARCHIVE).is_file())
        index = domain_index.index_path(self.vault, "科技与产业")
        self.assertTrue(index.is_file())
        index.unlink()
        self.run_watch()
        self.assertFalse(index.exists())

    def test_empty_and_local_only_pages_show_available_entries_and_never_link_to_missing_files(self):
        self.assertFalse(self.run_watch()["articles"])
        self.assertIn("将资料放入投放目录", self.home.read_text())
        self.assertNotIn("计时回执", self.home.read_text())
        (self.fixture.inbox / "合成.md").write_text("待核实的观察结果。")
        row, = self.run_watch()["articles"]
        folder = self.vault / row["folder"]
        fixed = folder / "固定原文.md"
        fixed.rename(folder / "人工核对.md")
        self.refresh()
        page = self.home.read_text()
        self.assertIn("原文入口待核对", page)
        self.assertNotIn("固定原文.md|", page)
        self.assertIn("快速预览（未校读）", page)
        with closing(workflow.database(self.vault)) as db:
            markdown = dashboard.render(self.vault, db).decode()
        self.assertNotIn("缺少计时回执", markdown)
        self.assertNotIn("固定原文.md|", markdown)
        self.assertIn("1 篇仅本机阅读", markdown)

    def test_watch_reports_hand_edits_and_clears_only_after_verified_recovery(self):
        self.run_watch()
        prior = self.home.read_bytes()
        self.home.write_text("这是一段手写内容。")
        self.assertEqual(self.run_watch()["dashboard_protected_paths"], [reading_canvas.HOME])
        output, steps = io.StringIO(), []
        refresh = dashboard.refresh_canvas

        def render(*args, **kwargs):
            if len(steps) == 3:
                raise OSError("模拟暂时无法写入")
            return refresh(*args, **kwargs)

        def step(*_):
            steps.append(None)
            messages = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertNotIn("手写内容", output.getvalue())
            self.assertNotIn(reading_canvas.HOME, output.getvalue())
            self.assertNotIn("标题仅供测试", output.getvalue())
            if len(steps) < 5:
                self.assertEqual(messages[-1]["dashboard_protected"], 1)
            if len(steps) == 2:
                self.assertEqual(len(messages), 1)
                (self.fixture.inbox / "标题仅供测试.md").write_text("仅本机。")
            if len(steps) == 3:
                self.assertEqual(messages[-1]["total"], 1)
                self.assertEqual(self.home.read_text(), "这是一段手写内容。")
                self.home.write_bytes(prior)
            if len(steps) == 4:
                self.assertEqual(messages[-1]["dashboard_error"], "local_io_failed")
            if len(steps) == 5:
                self.assertNotIn("dashboard_error", messages[-1])
                self.assertNotIn("dashboard_protected", messages[-1])
                self.assertIn("标题仅供测试", self.home.read_text())
                raise KeyboardInterrupt

        args = ["afr_agent", "watch", "--summary", "--vault", str(self.vault), "--inbox",
                str(self.fixture.inbox), "--settle-seconds", "0"]
        with patch.object(sys, "argv", args), redirect_stdout(output), \
                patch.object(dashboard, "refresh_canvas", render), patch.object(workflow.WatchJobs, "wait", step):
            self.assertEqual(__main__.main(), 130)
        self.assertEqual(len(steps), 5)

    def test_progress_uses_available_timing_and_keeps_the_last_article_first(self):
        self.assertEqual(dashboard._batch_timing(None, 10, 20, 30, 40), "")
        self.assertEqual(dashboard._batch_timing(5, 10, None, 11, 4),
                         "从入队起 · 首篇白板可读 5 秒 · 首篇进入索引 6 秒")
        for n in range(3):
            (self.fixture.inbox / f"试验{n}.md").write_text(f"第 {n} 组测量。")
        self.run_watch()
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("UPDATE workflow SET error='requires_ocr' WHERE rowid=1")
            db.execute("UPDATE workflow SET error=NULL WHERE rowid=2")
            folder = db.execute("SELECT folder FROM workflow WHERE rowid=3").fetchone()[0]
        self.refresh()
        page = self.home.read_text()
        self.assertIn("已收录 3 篇", page)
        for part in ("1 篇仅本机阅读", "1 篇待处理", "1 篇处理中", "补充文字版", "排队中"):
            self.assertIn(part, page)
        self.assertNotIn("缺少计时回执", page)
        self.assertLess(page.index(f"{folder}/固定原文.md|"), page.index("补充文字版"))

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

    def test_large_local_queue_retains_correct_totals_and_only_the_last_twenty_rows(self):
        with closing(workflow.database(self.vault)) as db, db:
            db.executemany("INSERT INTO workflow(sha256,folder,admitted,error) VALUES(?,?,?,'local_only')",
                           ((f"{n:064x}", f"合成文件{n:03d}", 1000 + n) for n in range(180)))
            rows, newer, omitted, first = dashboard._home_articles(db, set(), set(), (), None, as_canvas=True)
            self.assertEqual((len(rows), newer, omitted, first), (20, False, 101, 1059))
            self.assertEqual([r["folder"] for r in rows], [f"合成文件{n:03d}" for n in range(160, 180)])
        self.refresh()
        content = self.home.read_text()
        self.assertIn("121 篇仅本机阅读", content)
        self.assertNotIn("篇待处理", content)
        self.assertIn("共 121 篇", content)
        self.assertIn("合成文件160", content)
        self.assertNotIn("合成文件159", content)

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
        self.assertIn("9 篇待处理", page)
        self.assertIn("16 篇仅本机阅读", page)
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

    def test_paged_catalog_keeps_every_link_after_moves_signing_and_shrink(self):
        name = "科技与产业"
        area = self.vault / "资料档案" / name
        folders = []
        for n in range(721):
            folder = area / f"资料第{n:03d}组 · {n:016x}"
            folder.mkdir(parents=True)
            (folder / "固定原文.md").write_text("合成材料")
            folders.append(folder)
        paths = [reading_canvas.catalog_path(name, i) for i in (1, 2, 3)]

        def check_links():
            catalog = vault_links.Vault(self.vault)
            fixed = []
            for relative in [reading_canvas.HOME, reading_canvas.ARCHIVE, *paths]:
                nodes = sorted(catalog.canvas(relative)["nodes"], key=lambda item: (item["x"], item["y"]))
                for previous, current in zip(nodes, nodes[1:]):
                    if previous["x"] == current["x"]:
                        self.assertLess(previous["y"] + previous["height"], current["y"])
                for raw in catalog.document_refs(relative):
                    self.assertIsNone(catalog.check(relative, raw), (relative, raw))
                    if raw.endswith("/固定原文.md"):
                        fixed.append(raw)
            expected = [(folder / "固定原文.md").relative_to(self.vault).as_posix() for folder in folders]
            self.assertCountEqual(fixed, expected)

        self.assertFalse(self.refresh()["protected_paths"])
        self.assertEqual([(self.vault / p).read_text().count("/固定原文.md") for p in paths], [360, 360, 1])
        check_links()
        folders[700] = folders[700].rename(area / "000 前移的标题 · 00000000000002bc")
        before = area / "001 新增资料 · 0000000000000aaa"
        before.mkdir()
        (before / "固定原文.md").write_text("追加内容")
        folders.append(before)
        board = folders[370] / "文章白板.canvas"
        board.write_text('{"nodes":[],"edges":[]}')
        with closing(workflow.database(self.vault)) as db, db:
            db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES(?,?,1,'ready')",
                       ("b" * 64, board.parent.relative_to(self.vault).as_posix()))
        self.refresh()
        self.assertIn("前移的标题", (self.vault / paths[0]).read_text())
        self.assertIn(board.relative_to(self.vault).as_posix(), (self.vault / paths[1]).read_text())
        check_links()
        moved = self.vault.parent / "移出的档案"
        moved.mkdir()
        for folder in folders[:370]:
            folder.rename(moved / folder.name)
        folders = folders[370:]
        self.assertFalse(self.refresh()["protected_paths"])
        check_links()
        for relative in paths[1:]:
            self.assertIn("返回分类首页", (self.vault / relative).read_text())

    def test_page_collision_manual_edits_and_missing_page_fall_back_to_first_page(self):
        name = "科技与产业"
        area = self.vault / "资料档案" / name
        for n in range(126):
            folder = area / f"合成材料{n:03}"
            folder.mkdir(parents=True)
            (folder / "固定原文.md").write_text("合成内容")
        first = self.vault / reading_canvas.catalog_path(name)
        second = reading_canvas.catalog_path(name, 2)
        path = self.vault / second
        with patch.object(reading_canvas, "CATALOG_PAGE_SIZE", 120):
            path.write_text("现有同名文件")
            self.assertIn(second, self.refresh()["protected_paths"])
            self.assertEqual(path.read_text(), "现有同名文件")
            self.assertNotIn(second, first.read_text())
            self.assertEqual(first.read_text().count("/固定原文.md"), 126)
            path.rename(self.vault.parent / "已有笔记")
            self.assertFalse(self.refresh()["protected_paths"])
            self.assertIn(second, first.read_text())
            path.write_text("手写内容")
            self.assertIn(second, self.refresh()["protected_paths"])
            self.assertEqual(path.read_text(), "手写内容")
            self.assertEqual(first.read_text().count("/固定原文.md"), 126)
            path.rename(self.vault.parent / "移动后的笔记")
            self.assertIn(second, self.refresh()["protected_paths"])
            self.assertFalse(path.exists())
            self.assertNotIn(second, first.read_text())

    def catalog_sample(self):
        name = "科技与产业"
        self.enterContext(patch.object(reading_canvas, "CATALOG_PAGE_SIZE", 120))
        for n in range(121):
            folder = self.vault / "资料档案" / name / f"样本{n:03d}"
            folder.mkdir(parents=True)
            (folder / "固定原文.md").write_text("合成内容")
        self.refresh()
        self.refresh()
        self.assertFalse(self.cache.changed(self.vault, ()))
        return [self.vault / reading_canvas.catalog_path(name, i) for i in (1, 2)]

    def test_front_insertions_only_rebuild_the_first_page_after_rebalancing(self):
        first, _ = self.catalog_sample()
        for n in range(121, 369):
            folder = first.parent / f"样本{n:03d}"
            folder.mkdir()
            (folder / "固定原文.md").write_text(str(n))
        self.refresh()
        paths = [self.vault / reading_canvas.catalog_path("科技与产业", i) for i in range(1, 5)]
        saved = {}
        for n in range(11):
            folder = first.parent / f"新增{20-n:02d}"
            folder.mkdir()
            (folder / "固定原文.md").write_text(str(n))
            with patch.object(reading_canvas, "_catalog_rows", wraps=reading_canvas._catalog_rows) as render:
                self.assertFalse(self.refresh()["protected_paths"])
            if n:
                self.assertEqual({call.kwargs["offset"] for call in render.call_args_list}, {0})
            self.assertIn(f"{folder.name}/固定原文.md", first.read_text())
            for path in paths[1:]:
                state = path.read_bytes(), path.stat().st_mtime_ns
                self.assertEqual(saved.setdefault(path, state), state)
        published = [page.read_bytes() for page in paths]
        self.assertFalse(dashboard.refresh_canvas(self.vault)["protected_paths"])
        self.assertEqual([page.read_bytes() for page in paths], published)
        catalog = vault_links.Vault(self.vault)
        links = [raw for path in paths for raw in catalog.document_refs(path.relative_to(self.vault).as_posix())
                 if raw.endswith("/固定原文.md")]
        self.assertCountEqual(links, (path.relative_to(self.vault).as_posix()
                                      for path in first.parent.glob("*/固定原文.md")))

    def test_page_hints_never_filter_entries_or_create_empty_or_oversize_pages(self):
        self.enterContext(patch.object(reading_canvas, "CATALOG_PAGE_SIZE", 23))
        group = [("分类", str(i)) for i in range(100)]
        packed = reading_canvas.page_bounds(group)
        for broken in (None, [], ["0"] * 4, ["1", "2", "4", "3"], ["3", "9", "12", "移走"], [1] * 4):
            self.assertEqual(reading_canvas.page_bounds(group, broken), packed)
        randomizer = random.Random(42)
        prior = None
        for i in range(800):
            if randomizer.random() < 0.35:
                group.pop(randomizer.randrange(len(group)))
            else:
                group.insert(randomizer.randrange(len(group) + 1), ("分类", f"新增{i}"))
            bounds = reading_canvas.page_bounds(group, prior)
            self.assertEqual(bounds[0], 0)
            self.assertEqual(bounds[-1], len(group))
            self.assertEqual(len(bounds) - 1, (len(group) + 22) // 23)
            self.assertTrue(all(1 <= b - a <= 23 for a, b in zip(bounds, bounds[1:])))
            prior = [group[index][1] for index in bounds[1:-1]]

    def test_in_place_page_edit_wakes_hot_dashboard(self):
        first, second = self.catalog_sample()
        second.write_text("手写内容")
        self.assertTrue(self.cache.changed(self.vault, ()))
        self.refresh()
        self.assertEqual(second.read_text(), "手写内容")
        self.assertEqual(first.read_text().count("/固定原文.md"), 121)

    def test_retained_pages_skip_layout_but_move_or_title_change_invalidates_them(self):
        first, second = self.catalog_sample()
        for n in range(121, 369):
            folder = first.parent / f"样本{n:03d}"
            folder.mkdir()
            (folder / "固定原文.md").write_text(str(n))
        self.refresh()
        self.assertEqual(len(self.cache.catalog_pages), 3)
        stamp = second.stat().st_mtime_ns
        last = first.parent / "样本369"
        last.mkdir()
        (last / "固定原文.md").write_text("追加")
        with patch.object(reading_canvas, "_catalog_rows", wraps=reading_canvas._catalog_rows) as render:
            self.assertFalse(self.refresh()["protected_paths"])
        self.assertEqual({call.kwargs["offset"] for call in render.call_args_list}, {0, 360})
        self.assertEqual(second.stat().st_mtime_ns, stamp)
        (first.parent / "样本124").rename(first.parent / "样本124修订")
        with patch.object(reading_canvas, "_catalog_rows", wraps=reading_canvas._catalog_rows) as render:
            self.assertFalse(self.refresh()["protected_paths"])
        self.assertEqual({call.kwargs["offset"] for call in render.call_args_list}, {0, 120})
        self.assertIn("样本124修订/固定原文.md", second.read_text())
        published = {page: (self.vault / page).read_bytes() for page in self.cache.catalog_pages}
        dashboard.refresh_canvas(self.vault)
        self.assertTrue(all((self.vault / name).read_bytes() == content for name, content in published.items()))

    def test_move_cached_page_as_parent_is_written_recovers_with_complete_list(self):
        first, second = self.catalog_sample()
        first_name = first.relative_to(self.vault).as_posix()
        second_name = second.relative_to(self.vault).as_posix()
        publish = catalog_publication.Publication.write

        def move(publication, path, content):
            self.assertNotEqual(path, second_name)
            if path == first_name and second.exists():
                second.rename(self.vault.parent / "移走后保留")
            return publish(publication, path, content)

        with patch.object(catalog_publication.Publication, "write", new=move):
            self.assertIn(second_name, self.refresh()["protected_paths"])
        self.assertFalse(second.exists())
        self.assertFalse(self.cache.catalog_pages)
        self.assertNotIn(second.name, first.read_text())
        self.assertEqual(first.read_text().count("/固定原文.md"), 121)

    def test_hand_edit_between_write_and_receipt_never_becomes_a_cached_generation(self):
        first, second = self.catalog_sample()
        extra = first.parent / "样本121"
        extra.mkdir()
        (extra / "固定原文.md").write_text("新增内容")
        publish = knowledge._publish_projection
        page = second.relative_to(self.vault).as_posix()

        def edit_before_receipt(path, *args, **kwargs):
            observed = publish(path, *args, **kwargs)
            if path == second:
                second.write_text("写入之后补上的手写内容")
            return observed

        with patch.object(knowledge, "_publish_projection", side_effect=edit_before_receipt):
            self.assertIn(page, self.refresh()["protected_paths"])
        self.assertNotIn(page, self.cache.catalog_pages)
        self.assertEqual(first.read_text().count("/固定原文.md"), 122)
        self.assertIn(page, self.refresh()["protected_paths"])
        self.assertEqual(second.read_text(), "写入之后补上的手写内容")

    def test_missing_child_during_publication_falls_back_before_index_write(self):
        first, second = self.catalog_sample()
        for n in range(121, 241):
            folder = first.parent / f"样本{n:03d}"
            folder.mkdir()
            (folder / "固定原文.md").write_text("新增内容")
        third = self.vault / reading_canvas.catalog_path(first.parent.name, 3)
        publish = catalog_publication.Publication.write

        def move_after_check(publication, path, content):
            if path == second.relative_to(self.vault).as_posix() and second.exists():
                self.assertIn("样本240/固定原文.md", third.read_text())
                second.rename(self.vault.parent / "移动后的第二页")
            return publish(publication, path, content)

        with patch.object(catalog_publication.Publication, "write", new=move_after_check):
            self.assertIn(second.relative_to(self.vault).as_posix(), self.refresh()["protected_paths"])
        self.assertFalse(second.exists())
        self.assertNotIn(second.name, first.read_text())
        self.assertEqual(first.read_text().count("/固定原文.md"), 241)
        self.assertIn("返回分类首页", third.read_text())
        self.assertNotIn("固定原文", third.read_text())
        self.assertNotIn(second.name, third.read_text())

    def test_manual_area_page_retains_its_subpages_and_current_archive_after_shrink(self):
        first, second = self.catalog_sample()
        original = second.read_bytes()
        data = json.loads(first.read_bytes())
        data["nodes"][0]["text"] += "\n\n## 自由笔记\n这一段是我写的。"
        first.write_text(json.dumps(data, ensure_ascii=False))
        protected = first.read_bytes()
        (first.parent / "样本000").rename(self.vault.parent / "已移出的材料")
        for _ in range(2):
            result = self.refresh()
            self.assertIn(first.relative_to(self.vault).as_posix(), result["protected_paths"])
            self.assertEqual(first.read_bytes(), protected)
            self.assertEqual(second.read_bytes(), original)
        archive = (self.vault / reading_canvas.ARCHIVE).read_text()
        self.assertNotIn("样本000", archive)
        self.assertIn("样本120/固定原文.md", archive)
        self.assertEqual(archive.count("/固定原文.md"), 120)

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

    def register_titles(self, area, titles):
        # 模拟已收录目录。显示时有真实登记可核对，不从手写的 16 位编号猜身份。
        intake.scan(self.vault, self.fixture.inbox)
        with closing(storage.connect(self.vault / ".afr/intake.sqlite")) as db, db:
            for i, title in enumerate(titles):
                folder = self.vault / "资料档案" / area / f"{title} · {i:016x}"
                folder.mkdir(parents=True)
                (folder / "固定原文.md").write_text("合成样例")
                db.execute("INSERT INTO articles(sha,folder) VALUES(?,?)",
                           (f"{i:016x}" + "0"*48, folder.relative_to(self.vault).as_posix()))

    def test_legacy_date_codes_do_not_merge_and_only_explicit_aliases_collapse(self):
        area = "科技与产业"
        suffix = " · 2026122920261229"
        old = f"资料库/{area}/旧单位甲{suffix}"
        second = f"资料库/{area}/旧单位乙{suffix}"
        target = f"资料档案/{area}/迁入甲{suffix}"
        for name in (old, second, target):
            (self.vault / name).mkdir(parents=True)
            (self.vault / name / "固定原文.md").write_text(name)
        self.refresh()
        page = self.vault / reading_canvas.catalog_path(area)
        raw = page.read_text()
        self.assertEqual(raw.count("/固定原文.md|"), 3)
        for title in ("旧单位甲", "旧单位乙", "迁入甲"):
            self.assertIn(f"## {title}{suffix}", raw)
        (self.vault / locations.MANIFEST).write_text(json.dumps({"version": 1, "folders": {old: target}}))
        self.refresh()
        self.assertEqual(page.read_text().count("/固定原文.md|"), 2)
        self.assertIn(target + "/固定原文.md", page.read_text())
        self.assertIn(second + "/固定原文.md", page.read_text())
        self.assertNotIn(old + "/固定原文.md", page.read_text())
        (self.vault / target / "固定原文.md").rename(self.vault / "待核实.md")
        dashboard.refresh_canvas(self.vault)
        self.assertIn(old + "/固定原文.md", page.read_text())
        self.assertIn(second + "/固定原文.md", page.read_text())

    def test_title_only_hides_the_registered_digest_and_refreshes_after_record_changes(self):
        area = "科技与产业"
        title = "手工 · 项目编号"
        self.register_titles(area, [title])
        page = self.vault / reading_canvas.catalog_path(area)
        self.refresh()
        self.assertIn(f"## {title}\\n", page.read_text())
        with closing(storage.connect(self.vault / ".afr/intake.sqlite")) as db, db:
            db.execute("UPDATE articles SET sha=?", ("a"*64,))
        self.refresh()
        self.assertIn(f"## {title} · 0000000000000000", page.read_text())

    def test_page_ranges_disambiguate_nested_groups_of_long_titles(self):
        self.enterContext(patch.object(reading_canvas, "CATALOG_PAGE_SIZE", 4))
        self.enterContext(patch.object(reading_canvas, "COMPACT_AFTER", 4))
        area = "科技与产业"
        prefix = "很长的同一系列周报补充说明"
        mid = "本次统计明确列出相关部门过去六周的排查结果和复核方式以及具体适用边界"
        suffix = "指标分母统一复核归档"
        titles = [f"{prefix}{dept}{mid}第{n:03d}期{suffix}"
                  for dept, n in [("A", 41), ("A", 42), ("Z", 43)] for _ in range(4)]
        self.register_titles(area, titles)
        self.refresh()
        page = self.vault / reading_canvas.catalog_path(area)
        lookup = next(card["text"] for card in json.loads(page.read_bytes())["nodes"] if card["id"] == "pages-0")
        for issue in ("第041期", "第042期"):
            self.assertIn(issue, lookup)
        self.assertEqual(len({line.rsplit("　", 1)[-1] for line in lookup.splitlines() if line.startswith("- ")}), 3)

    def test_paged_lookup_distinguishes_issues_and_retains_long_legacy_titles(self):
        self.enterContext(patch.object(reading_canvas, "CATALOG_PAGE_SIZE", 40))
        area = "科技与产业"
        prefix = "设备使用情况及分母变动观察月报补充说明"
        suffix = "第一组和第二组未扣除检修的统计"
        path = self.vault / reading_canvas.catalog_path(area)
        titles = [prefix + "本地稿"] * 80 + [f"{prefix}第{i:03d}期{suffix}" for i in range(40)]
        titles.extend(f"{prefix}附录第{i:03d}期" for i in range(40))
        self.register_titles(area, titles)
        legacy = path.parent / "旧题名 · 针对甲组"
        legacy.mkdir()
        (legacy / "固定原文.md").write_text("旧件")
        self.assertFalse(self.refresh()["protected_paths"])
        index = next(card for card in json.loads(path.read_bytes())["nodes"] if card["id"] == "pages-0")
        for entry in ("第 1 至 40 篇", "第 41 至 80 篇", "第038期第一组", "第039期第一组", "附录第039期"):
            self.assertIn(entry, index["text"])
        pages = [(self.vault / reading_canvas.catalog_path(area, i)).read_text() for i in range(1, 6)]
        self.assertEqual(sum(page.count("/固定原文.md") for page in pages), 161)
        self.assertIn("- 旧题名 · 针对甲组　", pages[0])
        self.assertIn(f"- {prefix}第038期{suffix}　", "".join(pages))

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
        self.assertIn("2 篇仅本机阅读", self.home.read_text())
