"""大账本可被旧版 JSON 读取；局部视图只能用于查询，不能被签发或覆盖整库。"""
from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from afr_agent import anchor_views, intake, knowledge, ledger_io, native_files, storage, workflow
from afr_agent.library import RequestError


def sample():
    return {
        "contract": knowledge.CONTRACT,
        "topics": {
            "k-a": {"color_index": 1, "events": []},
            'k-b"\n': {
                "object": "📊 机柜\u2028口径",
                "dimension": "同一基准",
                "color_index": 2,
                "events": [
                    {"id": f"e-{i}", "sha256": f"{i:064x}", "source_modified_ns": 1720000000000000000 + i,
                     "quote": '−8% [单位] \n \n}],"events":[', "proofs": [i, "甲\t乙"]} for i in range(519)
                ],
            },
            "k-c": {"color_index": 3, "events": [{"id": "e-c", "sha256": "a" * 64, "quote": "完整引文",
                                                    "published_at": "2026-01-01"}]},
        },
        "view_mode": anchor_views.VIEW_MODE, "view_revision": knowledge.VIEW_REVISION,
        "batches": {"ck": {"event_ids": ["e-1", "e-2"], "topic_ids": ["k-a"]}},
        "projections": {"知识/测试 \t\n.canvas": "f" * 64},
        "merged_into": {"历史": "k-a"},
        "extra": {"非标准字段也应保留": [True, False, None, 0, "🌱"]},
    }


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.vault = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.vault / knowledge.STATE / "ledger.json"
        self.path.parent.mkdir(parents=True)
        self.data = sample()

    def test_roundtrip_json_unknown_fields_stale_updates_and_replay(self):
        knowledge._save(self.path, self.data)
        saved = self.path.read_bytes()
        self.assertEqual(json.loads(saved), self.data)
        with patch.object(ledger_io, "_MAX_LEGACY", 2):  # 禁止悄悄回退到整库一次解码
            state = knowledge._state(self.path)
            self.assertEqual(state, self.data)
            before = self.path.stat()
            knowledge._save(self.path, state)
            self.assertEqual(self.path.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(self.path.stat().st_ino, before.st_ino)
            second = knowledge._state(self.path)
            state["batches"]["batch-2"] = {"topic_ids": ["k-a"]}
            knowledge._save(self.path, state)
            state["extra"]["more"] = 1
            knowledge._save(self.path, state)
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                knowledge._save(self.path, second)
            self.assertEqual(knowledge._state(self.path), state)
            self.assertEqual(json.loads(self.path.read_bytes()), state)

    def test_old_pretty_print_and_external_reformat_read_without_rewriting(self):
        for indent in (None, 2, "\t"):
            original = json.dumps(self.data, sort_keys=True, indent=indent, ensure_ascii=False).encode()
            self.path.write_bytes(original)
            state = knowledge._state(self.path)
            self.assertEqual(state, self.data)
            self.assertEqual(original, self.path.read_bytes())
            state["merged_into"]["旧的"] = "k-c"
            knowledge._save(self.path, state)
            self.assertEqual(json.loads(self.path.read_bytes()), state)

    def test_partial_view_only_holds_requested_fields_and_cannot_overwrite(self):
        knowledge._save(self.path, self.data)
        original = self.path.read_bytes()

        def keep(header, key):
            self.assertEqual(header["merged_into"]["历史"], "k-a")
            return None if key == "k-c" else ("sha256",)

        preview = knowledge._state(self.path, select=keep)
        self.assertFalse(preview["batches"])
        self.assertEqual(preview["topics"]["k-c"], self.data["topics"]["k-c"])
        rows = preview["topics"]['k-b"\n']["events"]
        self.assertEqual(len(rows), 519)
        self.assertEqual(rows[518], {"sha256": f"{518:064x}"})
        with self.assertRaisesRegex(RequestError, "invalid_knowledge_state"):
            knowledge._save(self.path, preview)
        self.assertEqual(original, self.path.read_bytes())

    def test_empty_or_legacy_preview_cannot_publish_a_page_or_create_a_ledger(self):
        view = knowledge._state(self.path, select=lambda *_: ())
        with self.assertRaisesRegex(RequestError, "invalid_knowledge_state"):
            knowledge._save(self.path, view)
        self.assertFalse(self.path.exists())
        self.path.write_bytes(knowledge._json_bytes(self.data))
        view = knowledge._state(self.path, select=lambda *_: ("sha256",))
        self.assertEqual(view["batches"], {})
        self.assertEqual(view["topics"]["k-c"]["events"], [{"sha256": "a" * 64}])
        with self.assertRaisesRegex(RequestError, "invalid_knowledge_state"):
            knowledge._publish(self.vault, self.path, view)
        self.assertFalse((self.vault / knowledge.VIEWS_DIRTY).exists())
        self.assertFalse((self.vault / knowledge.ROOT).exists())

    def test_nonfinite_numbers_are_rejected_on_read_and_write(self):
        self.data["extra"]["bad"] = float("nan")
        with self.assertRaisesRegex(RequestError, "invalid_knowledge_state"):
            knowledge._save(self.path, self.data)
        self.assertFalse(self.path.exists())
        self.path.write_text(json.dumps(self.data))
        with self.assertRaisesRegex(RequestError, "invalid_review_receipt"):
            knowledge._state(self.path)

    def test_malformed_topic_does_not_block_real_admission(self):
        with tempfile.TemporaryDirectory() as drop:
            inbox = Path(drop).resolve()
            for i, bad in enumerate(({"events": [None]}, [])):
                self.data["topics"]["k-a"] = bad
                self.path.write_bytes(knowledge._json_bytes(self.data))
                (inbox / f"第{i}篇.md").write_text(f"新材料 {i}")
                with workflow.WatchJobs() as jobs:
                    result = workflow.cycle(self.vault, inbox, jobs=jobs, settle_seconds=0)
                self.assertIn("invalid_knowledge_state", {issue["error"] for issue in result["errors"]})
                self.assertEqual(result["collected"], 1)
                self.assertEqual(len(result["articles"]), i + 1)

    def test_stale_ledger_before_swap_is_restored_and_rejected(self):
        knowledge._save(self.path, self.data)
        state = knowledge._state(self.path)
        state["extra"]["new"] = 1
        external = knowledge._json_bytes({**self.data, "external_update": True})
        exchange = native_files.exchange
        made_edit = False

        def replace_and_exchange(*args):
            nonlocal made_edit
            if not made_edit:
                made_edit = True
                incoming = self.vault / "外部账本"
                incoming.write_bytes(external)
                os.replace(incoming, self.path)
            return exchange(*args)

        with patch.object(native_files, "exchange", side_effect=replace_and_exchange):
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                knowledge._save(self.path, state)
        self.assertTrue(made_edit)
        self.assertEqual(self.path.read_bytes(), external)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_late_replacement_cannot_sign_a_foreign_inode_or_erase_it_on_retry(self):
        knowledge._save(self.path, self.data)
        state = knowledge._state(self.path)
        state["extra"]["new"] = 1
        external = knowledge._json_bytes({**self.data, "external_update": True})
        publish = storage.write_checked

        def replace_after_publish(*args, **kwargs):
            installed = publish(*args, **kwargs)
            incoming = self.vault / "外部账本"
            incoming.write_bytes(external)
            os.replace(incoming, self.path)
            return installed

        with patch.object(storage, "write_checked", side_effect=replace_after_publish):
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                knowledge._save(self.path, state)
        with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
            knowledge._save(self.path, state)
        self.assertEqual(self.path.read_bytes(), external)

    def test_interrupt_and_record_limit_leave_last_good_file(self):
        knowledge._save(self.path, self.data)
        original = self.path.read_bytes()
        self.data["batches"]["new"] = {"topic_ids": ["k-a"]}

        def interrupted(state):
            yield b"{"
            raise OSError("中断")

        with patch.object(ledger_io, "_rows", new=interrupted):
            with self.assertRaisesRegex(OSError, "中断"):
                knowledge._save(self.path, self.data)
        with patch.object(ledger_io, "_MAX_LINE", 512):
            with self.assertRaisesRegex(RequestError, "knowledge_record_too_large"):
                knowledge._save(self.path, self.data)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_external_replacement_while_encoding_is_not_overwritten(self):
        knowledge._save(self.path, self.data)
        state = knowledge._state(self.path)
        rows = ledger_io._rows
        incoming = knowledge._json_bytes({**self.data, "external": "保留"})

        def replaced(data):
            yield from rows(data)
            other = self.vault / "other"
            other.write_bytes(incoming)
            os.replace(other, self.path)

        with patch.object(ledger_io, "_rows", new=replaced):
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                knowledge._save(self.path, state)
        self.assertEqual(self.path.read_bytes(), incoming)

    def test_truncated_malformed_or_changed_during_read_never_produces_a_valid_snapshot(self):
        knowledge._save(self.path, self.data)
        payload = self.path.read_bytes()
        for content in (payload[:-3], payload + b"null", payload.replace(b'\n,"k-c"', b'\n"k-c"'),
                        payload.replace(b'[1,', b'[x,', 1), b'[]', b''):
            self.path.write_bytes(content)
            with self.assertRaises(RequestError):
                knowledge._state(self.path)

        self.path.write_bytes(payload)

        def concurrent_update(header, key):
            if key == "k-a":
                with self.path.open("ab") as stream:
                    stream.write(b" ")
            return ()

        with self.assertRaisesRegex(RequestError, "file_in_progress"):
            knowledge._state(self.path, select=concurrent_update)

    def test_refuses_symlinks_and_preserves_size_limit_for_uploaded_material(self):
        external = self.vault / "external.json"
        external.write_bytes(knowledge._json_bytes(self.data))
        self.path.symlink_to(external)
        with self.assertRaises(OSError):
            knowledge._state(self.path)
        with self.assertRaisesRegex(RequestError, "unsupported_file"):
            knowledge._save(self.path, self.data)
        self.path.unlink()
        with patch.object(intake, "MAX_BYTES", 1024):
            with self.assertRaisesRegex(RequestError, "unsupported_file"):
                intake.source_bytes(external)
            knowledge._save(self.path, self.data)
            self.assertEqual(knowledge._state(self.path), self.data)
            self.assertEqual(knowledge._state(external), self.data)

    def test_unmodified_dates_remembered_without_full_snapshot_changes_require_full_state(self):
        knowledge._save(self.path, self.data)
        index = knowledge.SourceDateIndex()
        with patch.object(knowledge, "_publish", side_effect=AssertionError):
            knowledge.refresh_views(self.vault, source_dates_changed=True, date_index=index)
        self.assertEqual(len(index.sources), 520)
        sha = "a" * 64
        with closing(storage.connect(self.vault / ".afr/intake.sqlite")) as db, db:
            intake._create_schema(db)
            db.execute("INSERT INTO source_times(sha, modified_ns) VALUES (?,?)", (sha, 345678901234567899))
        before = knowledge._state(self.path)
        with patch.object(knowledge, "_projections", return_value={}), \
                patch.object(knowledge, "_publish", return_value=[]) as publish:
            knowledge.refresh_views(self.vault, source_dates_changed=True, date_index=index, changed_sources=(sha,))
        full_state = publish.call_args.args[2]
        self.assertFalse(full_state.partial)
        self.assertEqual(full_state["batches"], before["batches"])
        self.assertEqual(full_state["topics"]["k-c"]["events"][0]["quote"], "完整引文")
        self.assertEqual(full_state["topics"]["k-c"]["events"][0]["source_modified_ns"], 345678901234567899)
