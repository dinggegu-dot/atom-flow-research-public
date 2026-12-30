"""旧知识库切换母题树时，先验明生成区和去向，再考虑移除旧文件。"""
import json
import unittest
from unittest.mock import patch

from afr_agent import consolidate, knowledge
from afr_agent.library import RequestError
from afr_agent.tests import test_knowledge


class ConsolidationSafetyTests(unittest.TestCase):
    def setUp(self):
        fixture = test_knowledge.KnowledgeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.vault = fixture.vault
        shas = fixture.evidence()
        seed = fixture.proposal(*shas)
        result = knowledge.run(self.vault, list(shas), fixture.policy, lambda *_: seed)
        tid, = result["topic_ids"]
        self.ledger = self.vault / knowledge.STATE / "ledger.json"
        self.state = knowledge._state(self.ledger)
        self.note, self.board = (self.vault / path for path in fixture.topic_paths(tid))
        topic = self.state["topics"][tid]
        title = "合成机柜投入与交付"
        self.plan = {"version": 1, "anchors": [{
            "key": "test", "primary_topic_id": tid, "object": topic["object"],
            "dimension": topic["dimension"], "category": topic["category"], "short_title": title,
        }]}
        self.target = self.vault / knowledge.ROOT / knowledge.CATEGORIES[topic["category"]] / (title + ".md")

    def test_external_ledger_replacement_after_planning_stops_before_publication(self):
        prepare = consolidate._prepare_consolidation
        external = knowledge._json_bytes({**self.state, "external": "新增状态"})

        def replace_after_planning(*args):
            ready = prepare(*args)
            incoming = self.vault / "外部账本"
            incoming.write_bytes(external)
            incoming.replace(self.ledger)
            return ready

        with patch.object(consolidate, "_prepare_consolidation", side_effect=replace_after_planning):
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                self.migrate()
        self.assertEqual(self.ledger.read_bytes(), external)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.note.is_file())

    def migrate(self):
        return consolidate.run(self.vault, self.plan, rebuild_outputs=False, refresh_home=False)

    def assert_protected(self, path):
        before = {p: p.read_bytes() for p in (self.vault / knowledge.ROOT).rglob("*") if p.is_file()}
        saved = self.ledger.read_bytes()
        result = self.migrate()
        self.assertIn(path.relative_to(self.vault).as_posix(), result["protected_paths"])
        self.assertEqual(result["removed_old_files"], 0)
        self.assertEqual(self.ledger.read_bytes(), saved)
        self.assertEqual(before, {p: p.read_bytes() for p in (self.vault / knowledge.ROOT).rglob("*") if p.is_file()})

    def test_historical_collision_stops_before_saving_a_plan_or_touching_notes(self):
        topic, = self.state["topics"].values()
        seed = topic["events"][0]
        topic["events"] = [{**seed, "claim": f"产量同比{sign}8%"} for sign in ("+", "-")]
        knowledge._save(self.ledger, self.state)
        self.note.write_bytes(self.note.read_bytes() + "手写补充，待复核方向。".encode())
        before = {p: p.read_bytes() for p in (self.ledger, self.note, self.board)}
        with self.assertRaisesRegex(knowledge.RequestError, "conflicting_event_identity"):
            self.migrate()
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertFalse(self.target.exists())

    def test_legacy_support_preserves_missing_fields_without_inventing_a_pointer(self):
        topic, = self.state["topics"].values()
        seed = topic["events"][0]
        old = {"quote": "甲组"}
        events = [{**seed, "evidence_links": [old]}, {**seed, "evidence_links": [old, {"quote": "乙组"}]}]
        merged, = consolidate._dedupe_events(events)
        self.assertEqual(merged["evidence_links"], [old, {"quote": "乙组"}])

    def test_valid_canvas_edits_block_the_whole_move_with_links_in_place(self):
        canvas = json.loads(self.board.read_bytes())
        card = next(node for node in canvas["nodes"] if node["type"] == "text")
        card["x"] += 31
        card["text"] += "\n手工调整卡片与排版。"
        self.board.write_bytes(knowledge._json_bytes(canvas))
        self.assertIsNotNone(knowledge._canvas_by_id(self.board.read_bytes()))
        self.assert_protected(self.board)

    def test_last_moment_replacement_is_restored_instead_of_unlinked(self):
        before = self.board.read_bytes()
        after = before + b"  "
        rel = self.board.relative_to(self.vault).as_posix()
        read = consolidate.source_bytes
        calls = 0

        def replace_after_last_read(path, **kwargs):
            nonlocal calls
            raw = read(path, **kwargs)
            if path == self.board:
                calls += 1
                if calls == 2:
                    incoming = self.board.with_name("另存中")
                    incoming.write_bytes(after)
                    incoming.replace(self.board)
            return raw

        with patch.object(consolidate, "source_bytes", side_effect=replace_after_last_read):
            report = consolidate._cleanup_old_projections(
                self.vault, {rel: knowledge.digest(before)}, {"projections": {}})
        self.assertEqual(calls, 2)
        self.assertEqual(report, (0, [rel]))
        self.assertEqual(self.board.read_bytes(), after)

    def test_open_editor_can_still_save_to_retired_file_after_migration(self):
        from pathlib import Path
        import os
        import stat
        rel = self.note.relative_to(self.vault)
        with self.note.open("ab") as editor:
            report = self.migrate()
            recovery = Path(report["retired_directory"])
            self.assertEqual(recovery.parent, self.vault.parent.resolve())
            self.assertEqual(stat.S_IMODE(recovery.stat().st_mode), 0o700)
            self.assertFalse(self.note.exists())
            saved = "归并之后，原来的编辑器仍能保存。".encode()
            editor.write(saved)
            editor.flush()
            os.fsync(editor.fileno())
            self.assertEqual(os.fstat(editor.fileno()).st_ino, (recovery / rel).stat().st_ino)
        self.assertTrue((recovery / rel).read_bytes().endswith(saved))
        self.assertNotIn(saved, self.target.read_bytes())

    def test_unwritable_recovery_parent_keeps_original_entries(self):
        before = self.board.read_bytes()
        rel = self.board.relative_to(self.vault).as_posix()
        with patch.object(consolidate.tempfile, "mkdtemp", side_effect=PermissionError):
            result = consolidate._cleanup_old_projections(self.vault, {rel: knowledge.digest(before)}, {"projections": {}})
        self.assertEqual(result, (0, [rel]))
        self.assertEqual(self.board.read_bytes(), before)

    def test_retire_interrupt_and_simultaneous_save_keep_both_versions(self):
        rel = self.board.relative_to(self.vault).as_posix()
        raw = self.board.read_bytes()
        expected = knowledge.digest(raw)
        staged = self.board.with_name(consolidate._retiring_name(rel, expected))

        def clean():
            return consolidate._cleanup_old_projections(self.vault, {rel: expected}, {"projections": {}})

        move = consolidate._rename_exclusive

        def recreate(source, target, fd):
            move(source, target, fd)
            if source == self.board.name:
                self.board.write_bytes(raw + b" ")

        with patch.object(consolidate, "_rename_exclusive", side_effect=recreate):
            self.assertEqual(clean(), (0, [rel]))
        self.assertEqual(clean(), (0, [rel]))
        self.assertEqual(self.board.read_bytes(), raw + b" ")
        self.assertEqual(staged.read_bytes(), raw)
        # 模拟另存已被用户移走，只剩清理中断时尚未核验的临时文件。
        self.board.rename(self.vault.parent / "另存的白板.canvas")
        staged.write_bytes(raw + b"  ")
        self.assertEqual(clean(), (0, [rel]))
        self.assertFalse(staged.exists())
        self.assertEqual(self.board.read_bytes(), raw + b"  ")
        self.board.rename(staged)
        staged.write_bytes(raw)
        self.assertEqual(clean(), (1, []))
        self.assertFalse(staged.exists())
        self.assertFalse(self.board.exists())

    def test_direct_cleanup_rejects_even_valid_modified_canvas(self):
        rel = self.board.relative_to(self.vault).as_posix()
        changed = json.loads(self.board.read_bytes())
        changed["nodes"][1]["y"] += 1
        raw = knowledge._json_bytes(changed)
        self.board.write_bytes(raw)
        self.assertEqual(consolidate._cleanup_old_projections(
            self.vault, {rel: self.state["projections"][rel]}, self.state), (0, [rel]))
        self.assertEqual(self.board.read_bytes(), raw)

    def test_edited_generated_text_without_free_note_is_not_disposable(self):
        self.note.write_text("手改正文，没有自由笔记标题。\n", encoding="utf-8")
        self.assert_protected(self.note)

    def test_unmigrated_manual_prefix_is_not_deleted_with_the_generated_block(self):
        self.note.write_bytes("<!-- MANUAL_NOTES_START -->\n亲笔\n<!-- MANUAL_NOTES_END -->\n".encode()
                              + self.note.read_bytes())
        self.assert_protected(self.note)

    def test_occupied_destination_is_never_appended_to(self):
        self.note.write_bytes(self.note.read_bytes() + "保留原笔记。".encode())
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.target.write_text("我的既有笔记。", encoding="utf-8")
        self.assert_protected(self.target)

    def test_interrupted_publication_keeps_source_and_handwriting(self):
        raw = self.note.read_bytes() + "尚未交接的笔记。".encode()
        self.note.write_bytes(raw)
        with patch.object(knowledge, "_publish", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.migrate()
        self.assertEqual(self.note.read_bytes(), raw)
        self.assertTrue(self.board.exists())

    def test_free_note_bytes_move_before_cleanup_and_unused_folders_stay(self):
        manual = "    缩进代码\r\n第二行  \r\n\r\n".encode()
        self.note.write_bytes(self.note.read_bytes() + manual)
        folder = self.vault / knowledge.ROOT / "我的空文件夹"
        folder.mkdir()
        result = self.migrate()
        self.assertIn(manual, self.target.read_bytes())
        self.assertEqual(result["restored_free_notes"], 1)
        self.assertFalse(self.note.exists())
        self.assertTrue(folder.is_dir())
        self.assertEqual(knowledge.refresh_views(self.vault, force=True), [])
        self.assertIn(manual, self.target.read_bytes())

    def test_late_edit_is_rechecked_after_publishing(self):
        publish = knowledge._publish
        raw = self.note.read_bytes() + "归并中新增。".encode()

        def publish_and_edit(*args, **kwargs):
            protected = publish(*args, **kwargs)
            self.note.write_bytes(raw)
            return protected

        with patch.object(knowledge, "_publish", side_effect=publish_and_edit):
            report = self.migrate()
        self.assertIn(self.note.relative_to(self.vault).as_posix(), report["skipped_old_files"])
        self.assertEqual(self.note.read_bytes(), raw)

    def test_root_brief_collision_keeps_the_original_ledger(self):
        brief = self.vault / "00_知识动态简报.md"
        brief.write_text("我的每日手写简报。", encoding="utf-8")
        self.assert_protected(brief)
        self.assertEqual(brief.read_text(encoding="utf-8"), "我的每日手写简报。")

    def test_free_note_and_unmanaged_links_keep_old_targets(self):
        old_board = self.board.relative_to(self.vault).as_posix()
        old_page = self.note.relative_to(self.vault).as_posix()
        self.note.write_bytes(self.note.read_bytes() + f"手写 [[{old_board}|我的位置]]".encode())
        manual = self.vault / "独立笔记.md"
        manual.write_text(f"[[{old_page}]]", encoding="utf-8")
        self.assert_protected(self.board)
        self.assertEqual(manual.read_text(encoding="utf-8"), f"[[{old_page}]]")

    def test_resumes_after_merged_id_disappears_without_duplicate_handwriting(self):
        from copy import deepcopy
        from afr_agent import storage
        from afr_agent.library import RequestError
        key = next(iter(self.state["topics"]))
        second = "k-" + "f" * 24
        self.state["topics"][second] = dict(self.state["topics"][key], object="虚构配套件", color_index=3)
        self.plan["anchors"][0]["merge_topic_ids"] = [second]
        knowledge._save(self.ledger, self.state)
        self.assertEqual(knowledge.refresh_views(self.vault, force=True), [])
        topics = knowledge._state(self.ledger)["topics"]
        other = self.vault / knowledge._topic_paths(second, knowledge._topic_path_map(topics))[0]
        manual = "这一行只迁一次，保留末尾空格。  \r\n".encode()
        other.write_bytes(other.read_bytes() + manual)
        write = storage.write_projection

        def interrupted(path, old, new):
            write(path, old, new)
            if path == self.target.resolve() and manual in new:
                raise OSError("after note replacement")

        with patch.object(storage, "write_projection", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "after note replacement"):
                self.migrate()
        self.assertTrue(other.exists())
        self.assertNotIn(manual.decode().strip(), self.ledger.read_text())
        self.assertNotIn(second, knowledge._state(self.ledger)["topics"])
        wrong = deepcopy(self.plan)
        wrong["anchors"][0]["short_title"] = "另一个目标"
        with self.assertRaisesRegex(RequestError, "consolidation_plan_mismatch"):
            consolidate.run(self.vault, wrong, rebuild_outputs=False, refresh_home=False)
        report = self.migrate()
        self.assertEqual(report["before_topics"], 2)
        self.assertEqual(report["after_topics"], 1)
        self.assertEqual(report["protected_paths"], [])
        self.assertEqual(self.target.read_bytes().count(manual), 1)
        self.assertFalse(other.exists())
        self.assertNotIn("pending_consolidation", knowledge._state(self.ledger))

    def test_boundary_escape_in_preexisting_manifest_cannot_touch_a_manual_file(self):
        manual = self.vault / "个人记录.md"
        raw = "独立手写，不归引擎管理。".encode()
        manual.write_bytes(raw)
        rel = knowledge.ROOT + "/../" + manual.name
        self.state["projections"][rel] = knowledge.digest(raw)
        knowledge._save(self.ledger, self.state)
        report = self.migrate()
        self.assertIn(rel, report["protected_paths"])
        self.assertEqual(manual.read_bytes(), raw)

    def test_cli_conflict_is_nonzero_and_identifies_the_untouched_path(self):
        import subprocess
        import sys
        source = self.vault.parent / "plan.json"
        source.write_text(json.dumps(self.plan), encoding="utf-8")
        self.board.write_bytes(self.board.read_bytes() + b" ")
        before = self.ledger.read_bytes()
        result = subprocess.run([sys.executable, "-B", "-m", "afr_agent", "consolidate",
                                 "--plan", str(source), "--vault", str(self.vault), "--skip-outputs"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        report = json.loads(result.stdout)
        self.assertFalse(report["ok"])
        self.assertFalse(report["pending"])
        self.assertEqual(report["error"], "user_edit_conflict")
        self.assertIn(self.board.relative_to(self.vault).as_posix(), report["protected_paths"])
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_relative_reference_cannot_silently_change_target(self):
        adjacent = self.note.with_name("手工附件.md")
        adjacent.write_text("独立记录。", encoding="utf-8")
        self.note.write_bytes(self.note.read_bytes() + "我写的 [[./手工附件.md]]".encode())
        self.assert_protected(self.note)
        self.assertTrue(adjacent.exists())

    def test_retry_after_cleanup_commits_without_rereading_removed_sources(self):
        from scripts import check_vault_release
        from collections import Counter
        from types import SimpleNamespace

        save = knowledge._save
        body = "发生中断时，新笔记中应保留这一行。".encode()
        self.note.write_bytes(self.note.read_bytes() + body)

        def last_write_fails(path, state):
            if "pending_consolidation" not in state and not self.note.exists():
                raise OSError("last receipt interrupted")
            save(path, state)

        with patch.object(knowledge, "_save", side_effect=last_write_fails):
            with self.assertRaisesRegex(OSError, "last receipt interrupted"):
                self.migrate()
        self.assertFalse(self.note.exists())
        self.assertIn("pending_consolidation", knowledge._state(self.ledger))
        errors = []
        check_vault_release.knowledge_checks(check_vault_release.Vault(self.vault),
                                            SimpleNamespace(expected_topics=1, expected_events=2), errors, Counter())
        self.assertTrue(any("归并尚未完成" in item for item in errors))
        extra = "读者在中断后继续写的笔记。".encode()
        self.target.write_bytes(self.target.read_bytes() + extra)
        self.assertEqual(self.migrate()["state"], "consolidated")
        self.assertEqual(self.target.read_bytes().count(body), 1)
        self.assertTrue(self.target.read_bytes().endswith(extra))
        self.assertNotIn("pending_consolidation", knowledge._state(self.ledger))

    def test_duplicate_run_keeps_shared_files_and_notes_in_place(self):
        self.assertEqual(self.migrate()["state"], "consolidated")
        handwritten = "保留同名投影中的手写结论。".encode()
        self.target.write_bytes(self.target.read_bytes() + handwritten)
        self.assertEqual(self.migrate()["state"], "consolidated")
        self.assertEqual(self.target.read_bytes().count(handwritten), 1)

    def test_symlink_inside_knowledge_tree_cannot_remove_external_manual_notes(self):
        linked = self.note.parent / "手写链接.md"
        outside = self.vault.parent / "手工补充.md"
        body = "我写的内容。".encode()
        outside.write_bytes(body)
        linked.symlink_to(outside)
        rel = linked.relative_to(self.vault).as_posix()
        self.state["projections"][rel] = knowledge.digest(body)
        knowledge._save(self.ledger, self.state)
        report = self.migrate()
        self.assertIn(rel, report["protected_paths"])
        self.assertTrue(linked.is_symlink())
        self.assertEqual(outside.read_bytes(), body)

    def test_standard_markdown_links_preserve_their_own_targets(self):
        from urllib.parse import quote
        board = self.board.relative_to(self.vault).as_posix()
        note = self.note.relative_to(self.vault).as_posix()
        self.note.write_bytes(self.note.read_bytes() + f"[自用入口](<{board}>)".encode())
        manual = self.vault / "手写索引.md"
        manual.write_text(f'[主题]({quote(note)} "记录")', encoding="utf-8")
        before = self.ledger.read_bytes()
        result = self.migrate()
        self.assertEqual(set(result["protected_paths"]), {board, note})
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertTrue(self.note.exists())
        self.assertTrue(self.board.exists())

    def test_web_links_are_not_local_documents(self):
        from afr_agent.vault_links import refs
        text = "[远端](https://example.invalid/document.md) [站外](//example.invalid/a.canvas)"
        self.assertEqual(list(refs(text)), [])
        self.assertEqual(list(refs("[示例](<folder/测试 (1).canvas#n>)")), ["folder/测试 (1).canvas#n"])
        self.assertEqual(list(refs("[链接]: ../../参照.md")), ["../../参照.md"])

    def test_missing_transferred_bytes_keep_the_source_on_resume(self):
        manual = "手写原件先留在旧路径。".encode()
        self.note.write_bytes(self.note.read_bytes() + manual)
        with patch.object(consolidate, "_cleanup_old_projections", side_effect=OSError("before cleanup")):
            with self.assertRaisesRegex(OSError, "before cleanup"):
                self.migrate()
        self.target.write_bytes(self.target.read_bytes().replace(manual, "改写过的手工内容。".encode()))
        report = self.migrate()
        self.assertTrue(report["pending"])
        self.assertIn(self.target.relative_to(self.vault).as_posix(), report["protected_paths"])
        self.assertIn(manual, self.note.read_bytes())
        self.assertIn("改写过的手工内容。".encode(), self.target.read_bytes())
