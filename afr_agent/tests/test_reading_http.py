"""环回实测。每条测试只用自己的临时库和操作系统分配的端口。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from http.client import HTTPConnection
from io import StringIO
import json
import os
from pathlib import Path
import statistics
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from afr_agent import __main__, columns, reading_store, workbench
from afr_agent.column_model import Permission
from afr_agent.tests.reading_fixture import bundle, event, index, ledger, policy, sha, topic


class Desk(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.vault = self.root / "synthetic"
        self.vault.mkdir()
        env = patch.dict(os.environ, {"AFR_SHARED_TAXONOMY_PATH": str(self.root / "unused")})
        env.start()
        self.addCleanup(env.stop)
        self.server = workbench.Workbench(self.vault, 0)
        self.worker = Thread(target=self.server.serve_forever, args=(0.01,))
        self.worker.start()
        self.addCleanup(self.stop)
        self.origin = self.server.origin
        self.headers = {"Origin": self.origin, "Content-Type": "application/json", "X-AFR-Local": "1"}

    def stop(self):
        self.server.shutdown()
        self.worker.join(timeout=2)
        self.server.server_close()
        self.assertFalse(self.worker.is_alive())
        self.assertEqual(self.server.fileno(), -1)

    def request(self, path, body=None, headers=None, method=None):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
            method = method or ("GET" if body is None else "POST")
            headers = headers if headers is not None else (self.headers if body is not None else {})
            raw = (body if isinstance(body, bytes) else json.dumps(body).encode()) if body is not None else None
            conn.request(method, path, raw, headers)
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())

    def api(self, path, body=None):
        status, raw, _ = self.request("/api/" + path, body)
        self.assertEqual(status, 200, raw[:150])
        return json.loads(raw)

    def test_note_update_needs_original_revision_and_only_one_writer_wins(self):
        saved = self.api("notes", {"title": "按原件核对"})
        nid = saved["note_id"]
        for data in ({"note_id": nid, "title": "缺失版本"}, {"note_id": nid, "status": "archived"}):
            status, raw, _ = self.request("/api/notes", data)
            self.assertEqual((status, json.loads(raw)["error"]), (409, "note_changed"))
        def update(text):
            return self.request("/api/notes", {"note_id": nid, "updated_at": saved["updated_at"], "body": text})
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(update, ("手记甲", "手记乙")))
        self.assertEqual(sorted(r[0] for r in replies), [200, 409])
        winner, = [json.loads(body) for status, body, _ in replies if status == 200]
        self.assertEqual(self.api("notes")["items"], [winner])
        self.assertNotEqual(winner["updated_at"], saved["updated_at"])
        self.assertEqual(self.request("/api/notes", {"note_id": "", "title": "漏填标识"})[0], 400)

    def seed(self, count=1):
        evs = [event(i) for i in range(1, 1 + count)]
        ledger(self.vault, {"k-1": topic(*evs)})
        index(self.vault, evs)
        columns.sync_columns(self.vault)

    def test_loopback_assets_static_and_no_boot_writes(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        for asset in ("/", "/app.js", "/styles.css", "/api/bootstrap", "/api/calendar", "/api/notes"):
            status, body, headers = self.request(asset)
            self.assertEqual(status, 200)
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertNotIn("Access-Control-Allow-Origin", headers)
            self.assertEqual(self.request(asset, headers={"If-None-Match": headers["ETag"]})[:2], (304, b""))
        self.assertFalse(self.api("bootstrap")["ready"])
        self.assertFalse(any(self.vault.iterdir()))
        self.assertEqual(self.request("/", method="HEAD")[1], b"")
        self.assertNotIn(b"innerHTML", self.request("/app.js")[1])
        self.assertNotIn(b"workbench_bundle", self.request("/app.js")[1])

    def test_post_requires_all_three_guards_and_json(self):
        for endpoint in ("/api/notes", "/api/watermarks", "/api/suspense/n-" + "f" * 32 + "/deep-dive"):
            for field, bad in (("Host", "localhost"), ("Origin", "null"), ("Origin", "https://invalid.example"),
                               ("Origin", self.origin + ".example"), ("X-AFR-Local", "0"),
                               ("Sec-Fetch-Site", "cross-site")):
                headers = dict(self.headers)
                headers[field] = bad
                self.assertEqual(self.request(endpoint, {}, headers)[0], 403)
            for field in ("Origin", "X-AFR-Local"):
                self.assertEqual(self.request(endpoint, {}, {k: v for k, v in self.headers.items() if k != field})[0], 403)
        self.assertEqual(self.request("/api/notes", {}, dict(self.headers, **{"Content-Type": "text/plain"}))[0], 400)
        self.assertEqual(self.request("/api/notes", b'{"title":"a","title":"b"}')[0], 400)
        self.assertEqual(self.request("/api/notes", {"title": "x" * 66000})[0], 400)
        self.assertFalse((self.vault / reading_store.NOTES).exists())

    def test_bad_path_headers_query_and_symlinks(self):
        for path in ("/../secret", "/%2E%2E/private", "//secret", "/api/../app.js",
                     "/api/columns/col1%00", "/app.js/..", "/api/search?q=a&q=b", "/api/search?q=a&limit=-1"):
            self.assertIn(self.request(path)[0], {400, 404}, path)
        self.assertEqual(self.request("/api/bootstrap", headers={"Host": "localhost"})[0], 403)
        self.assertEqual(self.request("/api/bootstrap", headers={"Origin": "http://invalid.example"})[0], 403)
        other = self.root / "outside"
        other.write_text("unrelated-content")
        static = self.root / "static"
        static.mkdir()
        (static / "app.js").symlink_to(other)
        with patch.object(workbench, "STATIC", static):
            self.assertEqual(self.request("/app.js")[0], 403)
        (self.vault / ".afr").symlink_to(self.root)
        self.assertEqual(self.request("/api/bootstrap")[0], 403)
        self.assertEqual(self.request("/api/notes", {"title": "a"})[0], 403)
        self.assertEqual(other.read_text(), "unrelated-content")

    def test_real_json_routes_and_cache_invalidation(self):
        self.seed(3)
        data = self.api("bootstrap")
        self.assertEqual(data["coverage"]["events"], 3)
        self.assertNotIn("passage_window", json.dumps(data))
        self.assertEqual(len(self.api("columns/col1")["chapters"]), 4)
        self.assertEqual(len(self.api("columns/col1/topics")["items"]), 1)
        self.assertEqual(self.api("clauses/col1.c1.01/depth?limit=2")["next"], 2)
        self.assertEqual(len(self.api("evidence?ids=e-test-1")["items"][0]["passage_window"]), 5)
        self.assertEqual(len(self.api("evidence?clause=col1.c1.01")["items"]), 1)
        self.assertTrue(self.api("search?" + urlencode({"q": "云沚"}))["items"])
        tag = self.request("/api/bootstrap")[2]["ETag"]
        self.api("watermarks", {"global_rev": 1, "column_id": "col1"})
        self.assertEqual(self.api("watermarks")["column_revs"]["col1"], 1)
        self.assertEqual(self.request("/api/bootstrap", headers={"If-None-Match": tag})[0], 200)
        self.assertEqual(self.api("bootstrap")["columns"][0]["changes"], 0)
        note = self.api("notes", {"kind": "suspense", "title": "云沚", "target_clause_id": "col1.c1.01"})
        self.assertEqual(self.api("notes")["items"][0]["note_id"], note["note_id"])
        url = "suspense/" + note["note_id"] + "/deep-dive"
        with patch("afr_agent.codex.run_structured", side_effect=AssertionError):
            self.assertEqual(self.api(url, {})["articles"], 3)
            first = self.api(url)
            self.assertEqual(first["model"], "local_only")
            page = "/api/" + url + "?" + urlencode({"offset": 30, "created_at": first["created_at"]})
            self.assertEqual(self.request(page)[0], 200)
            self.api(url, {})
            self.assertEqual(self.request(page)[0], 409)
            self.assertEqual(self.request("/api/" + url, {"synthesize": True})[0], 403)

    def test_mixed_sessions_revocation_destination_and_fake_model(self):
        self.seed(2)
        self.server.permission = Permission(policy(self.root, [sha(1)]))
        self.assertEqual(self.api("bootstrap")["columns"], [])
        self.assertEqual(self.request("/api/columns/col1")[0], 403)
        self.assertEqual(self.request("/api/clauses/col1.c1.01/depth")[0], 403)
        self.assertEqual(self.request("/api/evidence?ids=e-test-2")[0], 404)
        self.assertNotIn(sha(2), json.dumps(self.api("search?" + urlencode({"q": "云沚"}))))
        policy(self.root, [sha(1), sha(2)])
        n = self.api("notes", {"title": "云沚", "body": "这条个人批注不得外发"})
        path = "/api/suspense/" + n["note_id"] + "/deep-dive"
        with patch("afr_agent.codex.run_structured", return_value={"body_text": "合成微特刊。", "bullets": []}) as model:
            for data in ({}, {"updated_at": "旧版本"}):
                self.assertEqual(self.request(path, {"synthesize": True, **data})[0], 409)
            model.assert_not_called()
            self.assertEqual(self.request(path, {"synthesize": True, "updated_at": n["updated_at"]})[0], 200)
            model.assert_called_once()
            self.assertEqual(model.call_args.args[1]["question"], "云沚")
            self.assertNotIn("这条个人批注", json.dumps(model.call_args.args[1], ensure_ascii=False))
            for file in (policy(self.root, [sha(1)], mode=0o644),):
                self.assertEqual(self.request(path, {"synthesize": True})[0], 403)
                self.assertEqual(self.request("/api/bootstrap")[0], 403)
                file.chmod(0o600)
            policy(self.root, [sha(1), sha(2)], "Google Antigravity")
            self.assertEqual(self.request(path, {"synthesize": True})[0], 403)
            model.assert_called_once()

    def test_budget_pagination_parallel_reads_and_writes(self):
        self.seed(80)
        route = "/api/clauses/col1.c1.01/depth"
        self.assertLess(len(self.request("/api/bootstrap")[1]), 200000)
        for path in (route, "/api/search?" + urlencode({"q": "云沚"})):
            samples = []
            for _ in range(7):
                start = time.perf_counter()
                status, body, _ = self.request(path)
                samples.append(1000 * (time.perf_counter() - start))
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)["next"])
            self.assertLess(statistics.median(samples), 30)
        with ThreadPoolExecutor(max_workers=5) as pool:
            work = [pool.submit(self.api, "notes", {"title": str(i)}) if i % 2
                    else pool.submit(self.api, "columns/col1") for i in range(16)]
            for future in work:
                future.result()
        self.assertEqual(len(self.api("notes")["items"]), 8)

    def test_cli_import_export_sync_snapshot_and_bad_args(self):
        def cli(*args, code=0):
            output = StringIO()
            with patch("sys.argv", ["afr_agent", args[0], "--vault", str(self.vault), *map(str, args[1:])]), \
                    redirect_stdout(output):
                self.assertEqual(__main__.main(), code)
            return json.loads(output.getvalue())
        file = self.root / "sample.json"
        file.write_text(json.dumps(bundle()))
        self.assertEqual(cli("columns-import", "--bundle", file, "--dry-run")["columns"], 5)
        self.assertFalse((self.vault / ".afr").exists())
        self.assertEqual(cli("columns-import", "--bundle", file)["tables"], 6)
        self.assertFalse(cli("columns-sync")["changed"])
        self.assertEqual(cli("columns-export", "--out", self.root / "books")["exported"], 6)
        file.write_text(json.dumps([dict(metric_key="sim", label="试验", unit="台", asof_date="2026-10-08",
                                         latest_value=12, source="合成验收")]))
        self.assertEqual(cli("reality-import", "--json", file)["imported"], 1)
        self.assertEqual(cli("workbench", "--allow-signed", code=2)["error"], "approvals_required")
        self.assertEqual(cli("workbench", "--host", "0.0.0.0", code=2)["error"], "invalid_request")
        self.assertEqual(cli("columns-sync", "--revise", code=2)["error"], "approvals_required")
