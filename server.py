"""Server for "Us, softly". Serves the app and keeps the shared data in us-data.json.

On your Mac:   python3 server.py            (optional: US_PASSCODE=... python3 server.py)
On a host:     any WSGI host can import `application` from this file (e.g. PythonAnywhere).

If the US_PASSCODE environment variable is set, the app asks for it once per phone,
and the shared data can't be read or changed without it.
"""
import hmac
import json
import os
import socket
import threading
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(HERE, "us-data.json")
INDEX_FILE = os.path.join(HERE, "index.html")
COLLS = ["notes", "reminders", "memories", "checkins", "answers", "plans"]
MAX_BODY = 5 * 1024 * 1024
lock = threading.Lock()


def load():
    try:
        with open(DATA_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def merge(a, b):
    """Same rule as the app: for each item id, keep the most recently updated one."""
    out = {}
    for c in COLLS:
        items = {}
        for it in (a.get(c) or []) + (b.get(c) or []):
            if not isinstance(it, dict) or "id" not in it:
                continue
            prev = items.get(it["id"])
            if prev is None or (it.get("u") or 0) > (prev.get("u") or 0):
                items[it["id"]] = it
        out[c] = sorted(items.values(), key=lambda x: x.get("at") or 0)
    sa, sb = a.get("settings") or {}, b.get("settings") or {}
    out["settings"] = sb if (sb.get("u") or 0) > (sa.get("u") or 0) else sa
    return out


def respond(start, status, body, ctype="application/json"):
    start(status, [("Content-Type", ctype), ("Cache-Control", "no-store"), ("Content-Length", str(len(body)))])
    return [body]


def application(environ, start):
    path, method = environ.get("PATH_INFO", "/"), environ["REQUEST_METHOD"]
    if path in ("/", "/index.html") and method == "GET":
        with open(INDEX_FILE, "rb") as f:
            return respond(start, "200 OK", f.read(), "text/html; charset=utf-8")
    if path in ("/manifest.json", "/icon.png") and method == "GET":
        with open(os.path.join(HERE, path[1:]), "rb") as f:
            return respond(start, "200 OK", f.read(), "application/manifest+json" if path.endswith("json") else "image/png")
    if path != "/api/state":
        return respond(start, "404 Not Found", b"{}")

    passcode = os.environ.get("US_PASSCODE", "")
    given = environ.get("HTTP_X_PASSCODE", "")
    if passcode and not hmac.compare_digest(given.encode(), passcode.encode()):
        return respond(start, "401 Unauthorized", b'{"error":"passcode"}')

    if method == "GET":
        with lock:
            return respond(start, "200 OK", json.dumps(load()).encode())
    if method == "POST":
        try:
            size = int(environ.get("CONTENT_LENGTH") or 0)
            if size > MAX_BODY:
                return respond(start, "413 Payload Too Large", b"{}")
            incoming = json.loads(environ["wsgi.input"].read(size))
        except (ValueError, json.JSONDecodeError):
            return respond(start, "400 Bad Request", b"{}")
        with lock:
            merged = merge(load(), incoming)
            tmp = DATA_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(merged, f)
            os.replace(tmp, DATA_FILE)
        return respond(start, "200 OK", json.dumps(merged).encode())
    return respond(start, "405 Method Not Allowed", b"{}")


class ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "localhost"
    finally:
        s.close()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8765))
    print(f"Us, softly is running ♡\n  On this Mac:  http://localhost:{port}\n  On your phones (same Wi-Fi):  http://{lan_ip()}:{port}")
    make_server("0.0.0.0", port, application, ThreadingServer, QuietHandler).serve_forever()
