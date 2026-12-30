"""AFR 本机阅读台。只开放固定资源和明确的 JSON 接口，默认无模型能力。"""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit

from . import column_views as views, reading_notes, reading_search, reality
from .column_model import Permission
from .intake import inside, source_bytes
from .library import RequestError
from .reading_store import BOOKS, encode, local_path, require


STATIC = Path(__file__).with_name("workbench_static")
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/styles.css": ("styles.css", "text/css")}
MAX_POST = 65536


class Workbench(ThreadingHTTPServer):
    # 只在本地处理少量并行分页。拒绝无限制地增开线程或并行启动模型。
    daemon_threads = False
    request_queue_size = 12

    def __init__(self, vault, port=18765, *, permission=None):
        require(type(port) is int and 0 <= port < 65536)
        self.vault = Path(vault)
        local_path(self.vault, BOOKS)
        self.permission = permission
        self.slots = BoundedSemaphore(12)
        self.models = BoundedSemaphore(1)
        super().__init__(("127.0.0.1", port), Handler)
        self.host = "127.0.0.1" + (f":{self.server_port}" if self.server_port != 80 else "")
        self.origin = "http://" + self.host

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # 不把用户的检索词、正文或请求头写进服务日志。
        return


def _number(query, name, default, maximum):
    value = query.get(name, str(default))
    require(re.fullmatch(r"\d{1,8}", value) and int(value) <= maximum)
    return int(value)


def _page(query, size=30):
    offset = _number(query, "offset", 0, 10000000)
    limit = _number(query, "limit", size, 60)
    require(limit)
    return dict(offset=offset, limit=limit)


def _object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def _get(vault, path, query, versions, permission):
    if path == "/api/bootstrap":
        data = views.bootstrap(vault, versions)
        data.update(mode="permitted" if permission else "local_only",
                    destination=permission.route.destination if permission else "")
        return data
    if path == "/api/daily":
        return views.daily(vault, versions)
    match = re.fullmatch(r"/api/columns/(col[1-5])(/topics)?", path)
    if match:
        return (views.topics if match[2] else views.column)(vault, match[1], versions)
    match = re.fullmatch(r"/api/clauses/([a-z0-9.]+)/depth", path)
    if match:
        return views.depth(vault, match[1], versions=versions, **_page(query))
    if path == "/api/evidence":
        ids = [v for v in query.get("ids", "").split(",") if v]
        require(all(re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", v) for v in ids))
        page = _page(query, 8)
        clause = query.get("clause")
        if clause:
            return views.evidence(vault, ids, clause=clause, versions=versions, **page)
        require(0 < len(ids) <= 30)
        ids = list(dict.fromkeys(ids))
        start = page["offset"]
        stop = start + page["limit"]
        if start >= len(ids):
            return {"items": [], "next": None}
        data = views.evidence(vault, ids[start:stop], versions=versions)
        data["next"] = stop if stop < len(ids) else None
        return data
    if path == "/api/search":
        return reading_search.search(vault, query.get("q"), versions=versions, **_page(query, 25))
    if path == "/api/calendar":
        return reality.calendar(vault, versions=versions, **_page(query, 40))
    if path == "/api/watermarks":
        return views.watermark(vault, versions=versions)
    if path == "/api/notes":
        return reading_notes.notes(vault, versions=versions, clause=query.get("clause"), **_page(query, 40))
    match = re.fullmatch(r"/api/suspense/(n-[a-f0-9]{32})/deep-dive", path)
    if match:
        return reading_notes.dossier(vault, match[1], versions=versions, offset=_page(query)["offset"],
                                     created_at=query.get("created_at"))
    raise RequestError("not_found")


def _post(server, path, obj, versions):
    vault = server.vault
    if path == "/api/watermarks":
        require(obj.keys() <= {"column_id", "global_rev"} and type(obj.get("global_rev")) is int)
        require(obj.get("column_id") is None or re.fullmatch("col[1-5]", obj["column_id"]))
        return views.watermark(vault, obj.get("column_id"), obj["global_rev"], versions=versions)
    if path == "/api/notes":
        require(obj.keys() <= {"note_id", "kind", "status", "target_clause_id", "title", "body",
                              "watch_terms", "updated_at"})
        return reading_notes.save(vault, obj, versions=versions)
    match = re.fullmatch(r"/api/suspense/(n-[a-f0-9]{32})/deep-dive", path)
    if match:
        require(obj.keys() <= {"synthesize", "updated_at"} and type(obj.get("synthesize", False)) is bool)
        synthesize = obj.get("synthesize", False)
        if synthesize:
            require(server.permission and versions, "forbidden")
            require(isinstance(obj.get("updated_at"), str), "note_changed")
            require(server.models.acquire(blocking=False), "model_busy")
        try:
            return reading_notes.deep_dive(vault, match[1], versions=versions, synthesize=synthesize,
                                           permission=server.permission, updated_at=obj.get("updated_at"))
        finally:
            if synthesize:
                server.models.release()
    raise RequestError("not_found")


class Handler(BaseHTTPRequestHandler):
    server_version = "AFR"
    sys_version = ""
    timeout = 10

    def log_message(self, *args):
        pass

    def _check(self, post):
        def exact(field, expected):
            require(self.headers.get_all(field) == [expected], "forbidden")

        exact("Host", self.server.host)
        if post or "Origin" in self.headers:
            exact("Origin", self.server.origin)
        if "Sec-Fetch-Site" in self.headers:
            require(self.headers.get("Sec-Fetch-Site") in ("same-origin", "none"), "forbidden")
        if post:
            exact("X-AFR-Local", "1")
        require("Transfer-Encoding" not in self.headers and "Expect" not in self.headers)
        parts = self.requestline.split()
        require(len(parts) == 3 and parts[1].startswith("/") and not parts[1].startswith("//"))
        require(len(self.path) <= 8192)
        url = urlsplit(self.path)
        require(not (url.netloc or url.scheme or url.fragment) and re.fullmatch(r"/[A-Za-z0-9./-]*", url.path)
                and ".." not in url.path and "//" not in url.path)
        query = parse_qs(url.query, max_num_fields=12, keep_blank_values=True, errors="strict")
        require(not post or not query)
        require(all(len(values) == 1 for values in query.values()))
        return url.path, {key: values[0] for key, values in query.items()}

    def _body(self):
        require(len(self.headers.get_all("Content-Length", [])) == 1)
        require(self.headers.get_content_type() == "application/json")
        value = self.headers.get("Content-Length")
        require(re.fullmatch(r"\d{1,6}", value) and 0 < int(value) <= MAX_POST)
        raw = self.rfile.read(int(value))
        require(len(raw) == int(value))
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
        require(isinstance(obj, dict))
        encode(obj).encode("utf-8")
        return obj

    def _reply(self, code, body=b"", content_type="application/json", *, conditional=False):
        etag = None
        if code == 200 and conditional:
            etag = '"' + hashlib.sha256(body).hexdigest() + '"'
            if etag in [v.strip() for v in self.headers.get("If-None-Match", "").split(",")]:
                code = 304
        self.send_response(code)
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "private, no-store")
        if etag:
            self.send_header("ETag", etag)
        if code != 304:
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if code not in (204, 304) and self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        self._reply(code, b'{"error":"request_rejected"}')

    def _dispatch(self, post=False):
        try:
            path, query = self._check(post)
            if not post and path in ASSETS:
                filename, mime = ASSETS[path]
                require(not STATIC.is_symlink(), "invalid_path")
                file = inside(STATIC, filename)
                require(file.is_file() and file.stat().st_nlink == 1, "invalid_path")
                return self._reply(200, source_bytes(file), mime, conditional=True)
            if path == "/favicon.ico" and not post:
                return self._reply(204)
            vault, permission = self.server.vault, self.server.permission
            versions = permission.versions(vault) if permission else None
            require(permission is None or versions, "forbidden")
            if post:
                data = _post(self.server, path, self._body(), versions)
            else:
                data = _get(vault, path, query, versions, permission)
            if permission:
                require(versions <= permission.versions(vault), "forbidden")
            body = encode(data).encode()
        except RequestError as exc:
            status = {"not_found": 404, "columns_not_ready": 409, "forbidden": 403, "invalid_path": 403,
                      "note_changed": 409, "dossier_changed": 409, "model_busy": 409, "incomplete_wal_snapshot": 409}.get(exc.code, 400)
            return self._reply(status, encode({"error": exc.code}).encode())
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            return self._reply(400, b'{"error":"invalid_request"}')
        except (OSError, sqlite3.Error):
            return self._reply(503, b'{"error":"local_data_unavailable"}')
        return self._reply(200, body, conditional=not post)

    def do_GET(self):
        self._dispatch()

    do_HEAD = do_GET

    def do_POST(self):
        self._dispatch(True)


def serve(vault, port=18765, *, approvals=None, runtime_config=None, allow_signed=False, allow_new=False):
    permission = Permission(approvals, runtime_config, allow_signed, allow_new) if approvals else None
    with Workbench(vault, port, permission=permission) as server:
        print(encode({"ok": True, "url": server.origin, "mode": "permitted" if permission else "local_only"}),
              flush=True)
        server.serve_forever()
