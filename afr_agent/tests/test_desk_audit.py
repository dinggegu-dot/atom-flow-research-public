"""阅读台的环回 HTTP 回归用例。仅使用合成证据和由系统分配的端口。"""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.parse import urlencode

from afr_agent import columns, workbench
from afr_agent.column_model import Permission
from afr_agent.tests.reading_fixture import bundle, policy, sha


class DeskAudit(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.root = Path(temp)
        self.vault = self.root / "vault"
        self.vault.mkdir()
        columns.import_bundle(self.vault, bundle())

    def start(self, permission=None):
        self.server = self.enterContext(workbench.Workbench(self.vault, 0, permission=permission))
        thread = Thread(target=self.server.serve_forever, args=(.01,))
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def get(self, path, headers=None):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)) as client:
            client.request("GET", path, headers=headers or {})
            response = client.getresponse()
            return response.status, json.loads(response.read()), response.getheader("ETag")

    def test_explicit_evidence_pages_preserve_unique_order(self):
        self.start()
        ids = "e-test-1,e-test-1,e-test-2,e-test-3,e-test-4,e-test-5"
        path = "/api/evidence?" + urlencode({"ids": ids, "limit": 2})
        for offset, expected, following in [
            (0, ["e-test-1", "e-test-2"], 2),
            (2, ["e-test-3", "e-test-4"], 4),
            (4, ["e-test-5"], None),
            (6, [], None),
        ]:
            with self.subTest(offset=offset):
                status, page, _ = self.get(path + f"&offset={offset}")
                self.assertEqual(status, 200)
                self.assertEqual([item["id"] for item in page["items"]], expected)
                self.assertEqual(page["next"], following)

    def test_revoked_session_refuses_previously_readable_etag(self):
        license_path = policy(self.root, [sha(i) for i in range(1, 6)])
        self.start(Permission(license_path))
        status, _, tag = self.get("/api/bootstrap")
        self.assertEqual(status, 200)
        self.assertTrue(tag)
        license_path.unlink()
        outside = self.root / "outside-policy"
        outside.write_text(json.dumps({"destination": "OpenAI Codex", "sha256": [sha(1)]}))
        outside.chmod(0o600)
        license_path.symlink_to(outside)
        status, body, _ = self.get("/api/bootstrap", {"If-None-Match": tag})
        self.assertEqual((status, body["error"]), (403, "forbidden"))
