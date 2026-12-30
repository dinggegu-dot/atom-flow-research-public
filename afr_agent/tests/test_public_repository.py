"""夹具用临时 Git 库制造越界变更，不向源码目录写敏感样本。"""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

GATE = Path(__file__).resolve().parents[2] / "scripts" / "check_repository.py"


class PublicRepositoryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "fixture"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Synthetic")
        self.git("config", "user.email", "synthetic@example.invalid")
        self.path = self.root / "sample.py"
        self.save("value = 1\n")
        self.git("commit", "-qm", "clean")
        self.check(True)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root)

    def save(self, text):
        self.path.write_text(text)
        self.git("add", "--", self.path.name)

    def check(self, ok, *args):
        result = subprocess.run([sys.executable, "-B", str(GATE), *args], cwd=self.root,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return result.stderr

    def test_staged_and_unstaged_and_no_credential_echo(self):
        for value in ("/" + "Users" + "/sample/private", "/" + "home" + "/demo",
                      "gh" + "p_" + "z"*35, "Cookie" + ": demo=" + "xyz"*8,
                      "Bearer " + "x"*30, "api_key" + "=" + "z"*30):
            with self.subTest(kind=value[:2]):
                self.save("pass\n# " + value + "\n")
                self.path.write_text("pass\n")
                errors = self.check(False)
                self.assertIn("sample.py:2", errors)
                self.assertNotIn(value, errors)
        self.save("pass\n")
        self.path.write_text("bad syntax !!\n")
        self.assertIn("工作树 sample.py:1", self.check(False))

    def test_prohibited_files_symlinks_and_binary(self):
        for name in ("sample.sqlite", "sample.sqlite-wal", "archive.bak", "approvals.json",
                     "columns_content/data.py", "workbench_bundle.json", "assets/renamed.png"):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"{}" if not name.endswith("png") else b"\0PNG")
            self.git("add", name)
        link = self.root / "pointer"
        link.symlink_to(self.path)
        self.git("add", link.name)
        errors = self.check(False)
        for name in ("sample.sqlite:", "sqlite-wal", "archive.bak", "approvals.json", "data.py",
                     "workbench_bundle", "renamed.png", "pointer"):
            self.assertIn(name, errors)

    def test_private_terms_and_removed_intermediate_version(self):
        bundle = self.root.parent / "local.json"
        title = "仅用于反向测试的虚构文章"
        bundle.write_text(json.dumps({"meta": {"vault_name": "私库"},
                                      "evidence_store": {"item": {"article_title": title}}}))
        self.save("# " + title)
        self.git("commit", "-qm", "bad version")
        self.save("pass\n")
        self.git("commit", "-qm", "removed")
        self.check(True, "--private-bundle", str(bundle))
        errors = self.check(False, "--private-bundle", str(bundle), "--history", "HEAD~2..HEAD")
        self.assertIn("本地私有特征", errors)
        self.assertNotIn(title, errors)
        self.save("# 私库示范")
        self.check(False, "--private-bundle", str(bundle))

    def test_encoded_paths_opaque_credentials_and_locked_examples(self):
        for value in ("／" + "Ｕｓｅｒｓ" + "／demo", r"\u002f" + "home" + r"\u002fdemo",
                      "Cookie" + ": " + "s" * 30, "Authorization" + ": Basic " + "u"*24):
            self.save("# " + value)
            self.assertNotIn(value, self.check(False))
        self.save("pass\n")
        path = self.root / "docs/examples/approvals-antigravity.example.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"destination": "Synthetic", "sha256": ["a"*64]}))
        self.git("add", "--", str(path))
        self.assertIn("禁止入库", self.check(False))

    def test_private_ledger_unicode_escapes_and_sensitive_filename(self):
        ledger = self.root.parent / "ledger.json"
        title = "仅在本次反向测试内使用的合成归档"
        quote = "为了确认原文中间的连续片段也能命中，设置一份只供反向测试使用的合成样本。"
        ledger.write_text(json.dumps({"topics": {"k-fixture": {"events": [{"article_title": title, "quote": quote}]}}}))
        for value in (json.dumps(title), quote[-24:]):
            self.save("# " + value)
            errors = self.check(False, "--private-ledger", str(ledger))
            self.assertIn("本地私有特征", errors)
            self.assertNotIn(value, errors)
        self.save("pass\n")
        link = self.root / title
        link.symlink_to(self.path)
        self.git("add", link.name)
        errors = self.check(False, "--private-ledger", str(ledger))
        self.assertIn("敏感文件名", errors)
        self.assertNotIn(title, errors)
