"""Tiny local web server (stdlib only) exposing the Service to the single-page UI."""
import json
import queue
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .core import BackupError, Service

STATIC = Path(__file__).parent / "static"


class Runner:
    """One backup at a time (disk-bound work); live progress for the UI."""

    def __init__(self, service: Service):
        self.service = service
        self.q = queue.Queue()
        self.state = {}     # batch_id -> dict
        self.lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def submit(self, batches, delete_source, force):
        queued = []
        with self.lock:
            for b in batches:
                cur = self.state.get(b["id"])
                if cur and cur["stage"] in ("queued", "inventory", "compressing", "verifying", "copying", "confirming"):
                    continue
                self.state[b["id"]] = {"stage": "queued", "done": 0, "total": 1, "msg": "", "result": None}
                self.q.put((b, delete_source, force))
                queued.append(b["id"])
        return queued

    def _loop(self):
        while True:
            b, delete_source, force = self.q.get()

            def progress(_bid, stage, done, total, msg=""):
                with self.lock:
                    self.state[b["id"]].update(stage=stage, done=done, total=max(total, 1), msg=msg)
            try:
                res = self.service.run_backup(b, delete_source, force, progress)
            except Exception as e:       # defensive: never kill the worker
                traceback.print_exc()
                res = {"status": "failed", "error": f"Unexpected {type(e).__name__}: {e}"}
            with self.lock:
                self.state[b["id"]].update(stage=res["status"], result=res)

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.state))


def make_handler(service: Service, runner: Runner):
    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def _guard(self, fn):
            try:
                self._send(fn())
            except BackupError as e:
                self._send({"error": str(e)}, 400)
            except Exception as e:
                traceback.print_exc()
                self._send({"error": f"Unexpected {type(e).__name__}: {e}"}, 500)

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            parts = [p for p in u.path.split("/") if p]
            if u.path == "/":
                body = (STATIC / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/config":
                self._guard(lambda: {"source": str(service.source_root), "destination": str(service.dest_root),
                                     "allow_delete": service.allow_delete, "level": service.level})
            elif u.path == "/api/batches":
                self._guard(service.discover)
            elif u.path == "/api/jobs":
                self._guard(runner.snapshot)
            elif u.path == "/api/backups":
                self._guard(lambda: service.db.list_backups())
            elif u.path == "/api/restores":
                self._guard(lambda: service.db.list_restores())
            elif len(parts) == 4 and parts[:2] == ["api", "backups"] and parts[3] == "events":
                self._guard(lambda: service.db.events(int(parts[2])))
            elif len(parts) == 4 and parts[:2] == ["api", "backups"] and parts[3] == "contents":
                self._guard(lambda: service.list_archive(int(parts[2]), qs.get("q", [""])[0]))
            else:
                self._send({"error": "not found"}, 404)

        def do_POST(self):
            try:
                data = self._body()
            except Exception:
                return self._send({"error": "Invalid request body"}, 400)
            if self.path == "/api/backup":
                def go():
                    found = {b["id"]: b for b in service.discover()["batches"] if not b.get("source_removed")}
                    ids = data.get("batches") or []
                    unknown = [i for i in ids if i not in found]
                    if unknown:
                        raise BackupError(f"Unknown batch id(s): {unknown}")
                    queued = runner.submit([found[i] for i in ids], data.get("delete_source"), data.get("force"))
                    return {"queued": queued}
                self._guard(go)
            elif self.path == "/api/restore":
                self._guard(lambda: service.restore(int(data.get("backup_id", 0)), data.get("destination", ""),
                                                    data.get("files") or None, data.get("conflict", "new_folder")))
            else:
                self._send({"error": "not found"}, 404)
    return H


def serve(service: Service, host="127.0.0.1", port=8765):
    runner = Runner(service)
    httpd = ThreadingHTTPServer((host, port), make_handler(service, runner))
    print(f"BatchData utility: http://{host}:{port}")
    print(f"  source      : {service.source_root}")
    print(f"  destination : {service.dest_root}")
    print(f"  deletion    : {'ENABLED (--allow-delete)' if service.allow_delete else 'disabled (dry-run: source is never deleted)'}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
