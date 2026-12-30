"""P0 稳定性、原文解析、重试去死锁与守护进程容错回归测试。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Timer
import time
import unittest
from unittest.mock import patch

from afr_agent import (codex, dashboard, intake, knowledge, presentation, questions,
                       reading_canvas, semantic, workflow)
from afr_agent.library import RequestError
from afr_agent.tests import test_knowledge


class P0ReliabilityTests(unittest.TestCase):
    def test_reading_canvas_parses_modern_and_legacy_fixed_blocks_without_double_escaping(self):
        with TemporaryDirectory() as directory:
            vault = Path(directory)
            modern_ev = {
                "folder": "资料档案/科技与产业/测试 · " + "a" * 16,
                "suffix": ".md",
                "title": "Nvidia's HBM3E 供给",
                "gaps": [],
                "parts": [
                    {"kind": "paragraph", "text": "Nvidia's HBM3E 需求旺盛，因为海外产能转向 HBM4。", "locator": {"offset": 0}},
                    {"kind": "paragraph", "text": "长鑫存储 2027 年良率假设约 50% (待核) > 40%。", "locator": {"offset": 40}},
                ],
            }
            files = intake.initial_files(modern_ev, b"raw")
            modern_path = vault / modern_ev["folder"] / "固定原文.md"
            modern_path.parent.mkdir(parents=True)
            modern_path.write_bytes(files["固定原文.md"])

            legacy_path = vault / "资料库/旧格式/固定原文.md"
            legacy_path.parent.mkdir(parents=True)
            legacy_path.write_text("## e1\n\nApple&\\#x27;s &quot;AI&quot; 进展。\n\n^e1\n", encoding="utf-8")

            cache = {}
            modern_blocks = reading_canvas.fixed_blocks(vault, f"{modern_ev['folder']}/固定原文.md", cache)
            self.assertEqual(modern_blocks[1], "Nvidia's HBM3E 需求旺盛，因为海外产能转向 HBM4。")
            self.assertEqual(modern_blocks[2], "长鑫存储 2027 年良率假设约 50% (待核) > 40%。")

            legacy_blocks = reading_canvas.fixed_blocks(vault, "资料库/旧格式/固定原文.md", cache)
            self.assertEqual(legacy_blocks[1], 'Apple\'s "AI" 进展。')

            event = {
                "id": "e-" + "1" * 24,
                "article_title": modern_ev["title"],
                "origin": "产业访谈",
                "kind": "事实",
                "claim": "Nvidia's HBM3E 需求旺盛",
                "quote": "Nvidia's HBM3E 需求旺盛",
                "evidence_number": 1,
                "source_path": f"{modern_ev['folder']}/固定原文.md#^e1",
                "support_paths": [f"{modern_ev['folder']}/固定原文.md#^e2"],
            }
            board = reading_canvas.argument(
                event, "overview.canvas", "timeline.canvas", "#8faec5", {}, [], [], "",
                "Nvidia's HBM3E 需求旺盛", "2026年11月26日", knowledge._text_node,
                knowledge._card_height, vault, cache,
            )
            joined = "\n\n".join(node["text"] for node in board["nodes"])
            self.assertIn("因为海外产能转向 HBM4", joined)
            self.assertIn("长鑫存储 2027 年良率假设约 50%", joined)
            self.assertNotIn("&amp;gt;", joined)
            self.assertNotIn("&\\#x27;", joined)

    def test_plain_preserves_apostrophes_and_read_topic_accepts_legacy_escaped_publications(self):
        self.assertEqual(intake.plain("Nvidia's \"HBM\""), 'Nvidia\'s "HBM"')
        self.assertIn("&gt;", intake.plain("A > B"))
        with TemporaryDirectory() as directory:
            base = Path(directory)
            inbox, vault = base / "inbox", base / "vault"
            inbox.mkdir()
            vault.mkdir()
            policy = base / "policy.json"
            body = "Nvidia's \"HBM3E\" shipment rose in Q1."
            (inbox / "gpu.md").write_text(body, encoding="utf-8")
            sha = intake.scan(vault, inbox)["added"][0]["sha256"]
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
            policy.chmod(0o600)
            group = {"start": 1, "end": 1, "title": "Nvidia's HBM3E", "branch": "Supply",
                     "summary": body, "argument": body}
            with patch.object(semantic.codex, "run_structured",
                              side_effect=[{"groups": [group]}, {"passed": True, "issues": []}]):
                semantic.process(vault, sha, policy, preserve_original=True)
            # 新签发直接可读且无 &\#x27; 乱码。
            folder, evidence = presentation.evidence_for(vault, sha)
            reading_path = folder / "完整阅读.md"
            canvas_path = folder / "文章白板.canvas"
            self.assertNotIn("&#x27;", reading_path.read_text(encoding="utf-8"))
            self.assertEqual(questions.read_topic(vault, sha, 1)["title"], "Nvidia's HBM3E")

            # 模拟历史旧库中用 legacy_plain 写出的完整阅读与文章白板，确认向后兼容可读。
            plan = semantic.reviewed_plan(vault, sha)
            display = {**evidence, "folder": folder.relative_to(vault).as_posix()}
            legacy_reading = presentation.reading_markdown(display, plan["groups"], layout=plan["reading_layout"])
            legacy_reading = legacy_reading.replace("'", "&\\#x27;").replace('"', "&quot;")
            reading_path.write_text(legacy_reading, encoding="utf-8")
            legacy_board = presentation.board(display, plan["groups"], layout=plan["board_layout"],
                                              escape=intake.legacy_plain)
            from afr_agent.article_argument_boards import project
            project(vault, canvas_path, legacy_board,
                    {reading_path.relative_to(vault).as_posix(): legacy_reading})
            canvas_path.write_text(json.dumps(legacy_board, ensure_ascii=False, indent=2), encoding="utf-8")
            self.assertEqual(questions.read_topic(vault, sha, 1)["title"], "Nvidia's HBM3E")

    def test_watch_jobs_isolate_worker_exceptions_and_wake_when_knowledge_finishes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            inbox, vault, policy = root / "inbox", root / "vault", root / "policy.json"
            inbox.mkdir()
            vault.mkdir()
            sha = "a" * 64
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
            policy.chmod(0o600)
            with workflow.database(vault) as db:
                db.execute("INSERT INTO workflow(sha256,folder,admitted) VALUES (?,'ignored',1)", (sha,))
                # 明确放一项到期的知识任务；没有待办时不应消耗后台线程。
                db.execute("INSERT INTO knowledge_batches(scope,state,result) VALUES ('test','pending','{}')")

            with workflow.WatchJobs() as jobs, \
                    patch.object(workflow, "process_article", side_effect=KeyError("bad_parser_field")), \
                    patch.object(workflow, "_knowledge_worker", side_effect=RuntimeError("db_busy_boom")):
                workflow.cycle(vault, inbox, policy, jobs=jobs, settle_seconds=0)
                # 两个线程都退出后再收集回执，避免依赖哪一个先完成。
                for future in [*jobs.articles, jobs._knowledge]:
                    self.assertIsNotNone(future.exception(timeout=2))
                state = workflow.cycle(vault, inbox, policy, jobs=jobs, settle_seconds=0)
                self.assertEqual(state["articles"][0]["error"], "local_io_failed")
                self.assertTrue(any(item["file"] == "knowledge_summary" for item in state["errors"]))

            # 仅知识后台线程运行时，完成后 wait() 应立即唤醒而不空等 timeout。
            with workflow.WatchJobs() as jobs:
                done = Event()

                def quick_knowledge(_vault, _approvals):
                    time.sleep(0.05)
                    done.set()

                with patch.object(workflow, "_knowledge_worker", side_effect=quick_knowledge):
                    jobs.schedule_knowledge(vault, policy)
                    start = time.monotonic()
                    jobs.wait(5.0)
                    elapsed = time.monotonic() - start
                self.assertTrue(done.is_set())
                self.assertLess(elapsed, 1.5)

    def test_codex_interruptible_shutdown_terminates_child_promptly(self):
        stop = Event()
        timer = Timer(0.15, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        start = time.monotonic()
        real_popen = codex.subprocess.Popen
        with patch.object(codex.shutil, "which", return_value="/bin/sleep"):
            # 用真实短子进程验证 stopping 信号可立即终止进程组。
            def fake_sleep(argv, **kwargs):
                return real_popen(["/bin/sleep", "30"], **{
                    k: v for k, v in kwargs.items() if k != "cwd"
                })

            with patch.object(codex.subprocess, "Popen", side_effect=fake_sleep):
                with self.assertRaisesRegex(RequestError, "^local_only$"):
                    codex.run_structured("指令", {"x": 1}, {}, timeout=30, stopping=stop)
        self.assertLess(time.monotonic() - start, 3.0)

    def test_deferred_only_knowledge_batch_does_not_deadlock_retry(self):
        fixture = test_knowledge.KnowledgeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        first, second = fixture.evidence()
        good = fixture.proposal(first, second)
        bad = {"topics": [{**good["topics"][0], "events": [{**good["topics"][0]["events"][0], "quote": "不存在的原文引句"}]}]}
        calls = []

        def runner(instructions, _payload, _schema):
            calls.append(instructions.splitlines()[0])
            if len(calls) == 1:
                return good
            if len(calls) == 2:
                return bad
            return good

        first_run = knowledge.run(fixture.vault, [first, second], fixture.policy, runner)
        self.assertEqual((first_run["topics"], first_run["deferred_topics"]), (0, 1))
        rejected = list((fixture.vault / knowledge.STATE).glob("*-review-rejected-*.json"))
        self.assertEqual(len(rejected), 1)
        second_run = knowledge.run(fixture.vault, [first, second], fixture.policy, runner)
        self.assertEqual((second_run["topics"], second_run["deferred_topics"]), (1, 0))
        self.assertEqual(len(calls), 3)

    def test_dashboard_does_not_stay_stuck_on_older_exhausted_knowledge_batch(self):
        with TemporaryDirectory() as directory:
            vault = Path(directory)
            first, second = "a" * 64, "b" * 64
            topic = "k-" + "c" * 24
            event = "e-" + "d" * 24
            db = workflow.database(vault)
            self.addCleanup(db.close)
            topic_note, _ = knowledge._topic_paths(topic, {topic: "待归类主题/对象 · 维度"})
            note = vault / topic_note
            note.parent.mkdir(parents=True)
            note.write_text(f"内容 ^{event}", encoding="utf-8")
            state_dir = vault / knowledge.STATE
            state_dir.mkdir(parents=True)
            (state_dir / "ledger.json").write_text(json.dumps({
                "contract": "knowledge-summary-v1", "batches": {}, "projections": {},
                "topics": {topic: {"object": "对象", "dimension": "维度",
                                   "events": [{"id": event, "sha256": second, "kind": "事实",
                                               "headline": "最新进展", "source_path": "原文.md#^e1"}]}},
            }), encoding="utf-8")
            (vault / "原文.md").write_text("原文 ^e1", encoding="utf-8")
            with db:
                for sha, folder in [(first, "旧篇"), (second, "新篇")]:
                    (vault / folder).mkdir()
                    (vault / folder / "文章白板.canvas").touch()
                    db.execute("INSERT INTO workflow(sha256,folder,admitted,phase) VALUES(?,?,100,'ready')",
                               (sha, folder))
                db.execute("INSERT INTO knowledge_batches(scope,state,error,attempts,next_at,result) "
                           "VALUES('old_failed','pending','codex_failed',?,0,?)",
                           (workflow.RETRY_LIMIT, json.dumps({"new_versions": [first]})))
                db.execute("INSERT INTO knowledge_batches(scope,state,result) VALUES('new_ok','ready',?)",
                           (json.dumps({"new_versions": [second], "topic_ids": [topic], "event_ids": [event]}),))
                db.executemany("INSERT INTO workflow_events(scope,kind,at) VALUES(?,?,?)",
                               [(second, "article_signed", 110), ("new_ok", "knowledge_finished", 120)])
            rendered = dashboard.render(vault, db).decode("utf-8")
            self.assertNotIn("知识总结待处理", rendered)
            self.assertIn("新增记录 1 条", rendered)
            self.assertIn("新篇/文章白板.canvas", rendered)

    def test_corrupt_utf8_reading_reports_user_edit_conflict(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            inbox, vault = base / "inbox", base / "vault"
            inbox.mkdir()
            vault.mkdir()
            policy = base / "policy.json"
            (inbox / "sample.md").write_text("测试正文。", encoding="utf-8")
            sha = intake.scan(vault, inbox)["added"][0]["sha256"]
            policy.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha]}))
            policy.chmod(0o600)
            group = {"start": 1, "end": 1, "title": "测试", "branch": "主线",
                     "summary": "测试正文。", "argument": "测试正文。"}
            with patch.object(semantic.codex, "run_structured",
                              side_effect=[{"groups": [group]}, {"passed": True, "issues": []}]):
                with patch.object(presentation, "exclusive_json", side_effect=OSError("stop")):
                    with self.assertRaises(OSError):
                        semantic.process(vault, sha, policy, preserve_original=True)
            folder, _ = presentation.evidence_for(vault, sha)
            (folder / "完整阅读.md").write_bytes(b"\xff\xfeinvalid")
            with self.assertRaisesRegex(RequestError, "^user_edit_conflict$"):
                presentation._publish_reviewed(vault, sha)
