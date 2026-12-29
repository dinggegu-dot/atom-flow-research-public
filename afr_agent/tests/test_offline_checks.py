"""仅发送 Python 审计事件，不执行被测命令，也不尝试建立外部连接。"""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import check_local


class LocalCheckTests(unittest.TestCase):
    def test_isolated_directory_and_provider_overrides(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"AFR_MODEL_CONFIG": "not-for-tests"}):
            root = Path(tmp).resolve()
            env = check_local._environment(root)
            self.assertNotIn("AFR_MODEL_CONFIG", env)
            self.assertFalse(Path(env["AFR_ANTIGRAVITY_EXECUTABLE"]).is_absolute())
            for key in ("HOME", "TMPDIR", "AFR_FINANCE_DATA_DIR", "AFR_SHARED_TAXONOMY_PATH"):
                self.assertTrue(Path(env[key]).is_relative_to(root))
            check_local._run(root, env, "-c", "import sys; assert sys._afr_offline_guard")

    def test_swallowed_failures_are_detected_and_report_contains_only_event_names(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = check_local._environment(root)
            script = """
import os, sys
os.chdir(os.environ["TMPDIR"])
sys.audit("socket.bind", None, ("127.0.0.1", 0))
sys.audit("subprocess.Popen", sys.executable, [sys.executable], None, None)
for event in [
    ("socket.getaddrinfo", "never-contact.invalid", 0),
    ("socket.connect", None, ("192.0.2.1", 0)),
    ("subprocess.Popen", "agy", ["agy"], None, None),
    ("subprocess.Popen", "codex", ["codex"], None, None),
    ("subprocess.Popen", "/usr/bin/sandbox-exec", ["sandbox-exec", "agy"], None, None),
    ("subprocess.Popen", os.path.abspath("unknown"), ["unknown"], None, None),
]:
    try:
        sys.audit(*event)
    except PermissionError:
        continue
    sys.exit(3)
"""
            with self.assertRaisesRegex(SystemExit, "出现未模拟"):
                check_local._run(root, env, "-c", script)
            self.assertEqual((root / "blocked").read_text().splitlines(),
                             ["socket.getaddrinfo", "socket.connect"] + ["subprocess.Popen"] * 4)
