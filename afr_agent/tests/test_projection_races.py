"""在真实的同卷交换点保存另一份文档，核对所有者、字节和失败清理。"""
import errno
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from afr_agent import native_files, storage
from afr_agent.library import RequestError
from afr_agent.vault_links import Vault


class ProjectionRaceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.root / "母题白板.canvas"
        self.original = "未改动".encode()
        self.target = "新生成".encode()
        self.manual = "我刚补充的 −8%".encode()
        self.path.write_bytes(self.original)

    def require_exchange(self):
        # 只在真实支持交换的文件系统跑这些用例。其他卷另测不支持时的路径。
        other = self.root / "测试交换"
        other.write_bytes(self.original)
        directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            if not storage._exchange(self.path.name, other.name, directory):
                self.skipTest("此测试卷不支持原子交换")
        finally:
            os.close(directory)
            other.unlink()

    def write(self):
        storage.write_projection(self.path, self.original, self.target)

    def test_last_instant_save_or_inplace_edit_is_reinstated(self):
        self.require_exchange()
        exchange = native_files.exchange
        for replacement in (False, True):
            for suffix in (".md", ".canvas", ".base"):
                with self.subTest(suffix=suffix, replacement=replacement):
                    new_name = self.path.with_suffix(suffix)
                    self.path.rename(new_name)
                    self.path = new_name
                    self.path.write_bytes(self.original)
                    saved = []

                    def edit_then_swap(*args):
                        if not saved:
                            if replacement:
                                draft = self.root / "另存版本"
                                draft.write_bytes(self.manual)
                                os.replace(draft, self.path)
                            else:
                                self.path.write_bytes(self.manual)
                            saved.append(self.path.stat().st_ino)
                        return exchange(*args)

                    with patch.object(native_files, "exchange", side_effect=edit_then_swap) as swap:
                        with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                            self.write()
                    self.assertEqual(swap.call_count, 2)
                    self.assertEqual(self.path.stat().st_ino, saved[0])
                    self.assertEqual(self.path.read_bytes(), self.manual)
                    self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_third_save_during_recovery_keeps_both_manual_versions(self):
        self.require_exchange()
        exchange = native_files.exchange
        newer = "再次保存了修正后的口径".encode()

        def edit_both(*args):
            self.path.write_bytes(self.manual)
            exchange(*args)
            self.path.write_bytes(newer)

        with patch.object(native_files, "exchange", side_effect=edit_both) as swap:
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                self.write()
        self.assertEqual(swap.call_count, 1)
        self.assertEqual(self.path.read_bytes(), newer)
        self.assertEqual([p.read_bytes() for p in self.root.glob(".afr-write-*")], [self.manual])

    def test_interruption_just_after_native_swap_never_unlinks_manual_version(self):
        self.require_exchange()
        exchange = native_files.exchange

        def interrupted(*args):
            self.path.write_bytes(self.manual)
            exchange(*args)
            raise KeyboardInterrupt

        with patch.object(native_files, "exchange", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.write()
        self.assertEqual(self.path.read_bytes(), self.target)
        self.assertEqual([p.read_bytes() for p in self.root.glob(".afr-write-*")], [self.manual])

        vault = Vault(self.root)
        self.assertEqual(len(vault.interrupted_writes), 1)
        self.assertEqual((self.root / vault.interrupted_writes[0]).read_bytes(), self.manual)
        self.assertNotIn(vault.interrupted_writes[0], vault.files)

    def test_move_during_save_does_not_recreate_path(self):
        self.require_exchange()
        exchange = native_files.exchange
        moved = self.root / "读者移走的文件"

        def move_then_swap(*args):
            self.path.rename(moved)
            return exchange(*args)

        with patch.object(native_files, "exchange", side_effect=move_then_swap):
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                self.write()
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.root.iterdir()), [moved])
        self.assertEqual(moved.read_bytes(), self.original)

    def test_unsupported_volume_rechecks_before_replacing(self):
        def edited(*args):
            self.path.write_bytes(self.manual)
            raise OSError(errno.ENOTSUP, "no swap")

        with patch.object(native_files, "exchange", side_effect=edited):
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                self.write()
        self.assertEqual(self.path.read_bytes(), self.manual)
        self.path.write_bytes(self.original)
        with patch.object(native_files, "exchange", side_effect=OSError(errno.ENOTSUP, "no swap")):
            self.write()
        self.assertEqual(self.path.read_bytes(), self.target)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_portable_install_rechecks_the_bytes_it_actually_moved(self):
        self.enterContext(patch.object(native_files, "exchange", side_effect=OSError(errno.ENOTSUP, "no swap")))
        replace = os.replace

        def racing_save(src, dest, **kwargs):
            if src == self.path.name:
                other = self.root / "新手稿"
                other.write_bytes(self.manual)
                replace(other, self.path)
            return replace(src, dest, **kwargs)

        with patch.object(os, "replace", side_effect=racing_save):
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                self.write()
        self.assertEqual(self.path.read_bytes(), self.manual)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_portable_install_does_not_overwrite_a_new_file_when_the_path_is_vacant(self):
        self.enterContext(patch.object(native_files, "exchange", side_effect=OSError(errno.ENOTSUP, "no swap")))
        link = os.link

        def saved_in_between(src, dest, **kwargs):
            if dest == self.path.name and not self.path.exists():
                self.path.write_bytes(self.manual)
            return link(src, dest, **kwargs)

        with patch.object(os, "link", side_effect=saved_in_between):
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                self.write()
        self.assertEqual(self.path.read_bytes(), self.manual)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_interruption_right_after_hard_link_keeps_the_original_exception(self):
        self.enterContext(patch.object(native_files, "exchange", side_effect=OSError(errno.ENOTSUP, "no swap")))
        link = os.link

        def after_hard_link(src, dest, **kwargs):
            link(src, dest, **kwargs)
            if dest == self.path.name:
                raise KeyboardInterrupt

        with patch.object(os, "link", side_effect=after_hard_link):
            with self.assertRaises(KeyboardInterrupt):
                self.write()
        self.assertEqual(self.path.read_bytes(), self.target)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_portable_install_without_hard_link_support_never_moves_original(self):
        self.enterContext(patch.object(native_files, "exchange", side_effect=OSError(errno.ENOTSUP, "no swap")))
        with patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "no hard link")):
            with self.assertRaises(OSError):
                self.write()
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_internal_json_and_first_write_do_not_require_native_exchange(self):
        path = self.root / "内部记录.json"
        with patch.object(native_files, "exchange", side_effect=AssertionError("不应交换")):
            storage.write_projection(path, None, self.original)
            storage.write_projection(path, self.original, self.target)
            with self.assertRaisesRegex(RequestError, "user_edit_conflict"):
                storage.write_projection(self.path, None, self.target)
        self.assertEqual(path.read_bytes(), self.target)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(sorted(self.root.iterdir()), sorted((path, self.path)))
