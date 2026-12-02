"""Server for Us, softly: static app plus private, independently keyed couple spaces."""
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(HERE, "us-data.json")
INDEX_FILE = os.path.join(HERE, "index.html")
COLLS = ["notes", "reminders", "memories", "checkins", "answers", "plans"]
MAX_BODY = 5 * 1024 * 1024
SESSION_TTL = 60 * 60 * 24 * 30
PASSWORD_ROUNDS = 250_000
ROOM_RE = re.compile(r"^[A-Za-z0-9_-]{12,32}$")
lock = threading.Lock()

MERGE_SCRIPT = r'''
local previous = redis.call('GET', KEYS[1])
local left = previous and cjson.decode(previous) or {}
local right = cjson.decode(ARGV[1])
local collections = {'notes', 'reminders', 'memories', 'checkins', 'answers', 'plans'}
local out = {}
for _, collection in ipairs(collections) do
  local by_id = {}
  for _, source in ipairs({left[collection] or {}, right[collection] or {}}) do
    for _, item in ipairs(source) do
      if type(item) == 'table' and item.id ~= nil then
        local id = tostring(item.id)
        local old = by_id[id]
        if old == nil or (tonumber(item.u) or 0) > (tonumber(old.u) or 0) then
          by_id[id] = item
        end
      end
    end
  end
  local list = {}
  for _, item in pairs(by_id) do table.insert(list, item) end
  table.sort(list, function(a, b) return (tonumber(a.at) or 0) < (tonumber(b.at) or 0) end)
  out[collection] = list
end
local left_settings = left.settings or {}
local right_settings = right.settings or {}
if (tonumber(right_settings.u) or 0) > (tonumber(left_settings.u) or 0) then
  out.settings = right_settings
else
  out.settings = left_settings
end
local merged = cjson.encode(out)
redis.call('SET', KEYS[1], merged)
return merged
'''


def shared_state_enabled():
    return bool(os.environ.get("UPSTASH_REDIS_REST_URL") and os.environ.get("UPSTASH_REDIS_REST_TOKEN"))


def on_vercel():
    return bool(os.environ.get("VERCEL"))


def redis_command(command):
    endpoint = os.environ["UPSTASH_REDIS_REST_URL"].rstrip("/")
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(command).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['UPSTASH_REDIS_REST_TOKEN']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        payload = json.loads(response.read())
    if "error" in payload:
        raise RuntimeError("Redis command failed")
    return payload.get("result")


def state_key(room_id):
    return f"us-softly:room:{room_id}:state"


def auth_key(room_id):
    return f"us-softly:room:{room_id}:auth"


def session_key(token):
    return "us-softly:session:" + hashlib.sha256(token.encode()).hexdigest()


def load_db():
    try:
        with open(DATA_FILE) as f:
            saved = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        saved = {}
    if isinstance(saved, dict) and isinstance(saved.get("rooms"), dict):
        return saved
    # Keep any pre-room local data available to seed the first new space.
    return {"rooms": {}, "legacy": saved if isinstance(saved, dict) else {}}


def save_db(db):
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(db, f)
    os.replace(tmp, DATA_FILE)


def blank_state():
    return {**{collection: [] for collection in COLLS}, "settings": {}}


def merge(a, b):
    out = {}
    for collection in COLLS:
        items = {}
        for item in (a.get(collection) or []) + (b.get(collection) or []):
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            previous = items.get(item["id"])
            if previous is None or (item.get("u") or 0) > (previous.get("u") or 0):
                items[item["id"]] = item
        out[collection] = sorted(items.values(), key=lambda item: item.get("at") or 0)
    old_settings, new_settings = a.get("settings") or {}, b.get("settings") or {}
    out["settings"] = new_settings if (new_settings.get("u") or 0) > (old_settings.get("u") or 0) else old_settings
    return out


def valid_state(value):
    return (isinstance(value, dict)
            and all(isinstance(value.get(c), list) and len(value[c]) <= 2000 for c in COLLS)
            and isinstance(value.get("settings"), dict)
            and all(isinstance(item, dict) and isinstance(item.get("id"), str)
                    for c in COLLS for item in value[c]))


def read_body(environ, limit=MAX_BODY):
    size = int(environ.get("CONTENT_LENGTH") or 0)
    if size <= 0 or size > limit:
        raise ValueError("invalid body size")
    return json.loads(environ["wsgi.input"].read(size))


def password_record(passcode):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", passcode.encode(), salt, PASSWORD_ROUNDS)
    return {"salt": salt.hex(), "hash": digest.hex()}


def check_passcode(passcode, metadata):
    try:
        candidate = hashlib.pbkdf2_hmac("sha256", passcode.encode(), bytes.fromhex(metadata["salt"]), PASSWORD_ROUNDS)
        return hmac.compare_digest(candidate.hex(), metadata["hash"])
    except (KeyError, ValueError, TypeError):
        return False


def respond(start, status, body, ctype="application/json; charset=utf-8"):
    start(status, [("Content-Type", ctype), ("Cache-Control", "no-store"), ("Content-Length", str(len(body)))])
    return [body]


def json_response(start, status, value):
    return respond(start, status, json.dumps(value).encode())


def create_room(passcode, initial_state):
    room_id = secrets.token_urlsafe(12)
    metadata = password_record(passcode)
    token = secrets.token_urlsafe(32)
    if shared_state_enabled():
        created = redis_command(["SET", auth_key(room_id), json.dumps(metadata), "NX"])
        if created != "OK":
            raise RuntimeError("Could not allocate a room")
        redis_command(["SET", state_key(room_id), json.dumps(initial_state)])
        redis_command(["SET", session_key(token), room_id, "EX", SESSION_TTL])
    else:
        with lock:
            db = load_db()
            state = initial_state
            if not db["rooms"] and db.get("legacy"):
                state = merge(blank_state(), db["legacy"])
            db["rooms"][room_id] = {"auth": metadata, "state": state}
            db.setdefault("sessions", {})[hashlib.sha256(token.encode()).hexdigest()] = {
                "room": room_id, "expires": int(time.time()) + SESSION_TTL,
            }
            save_db(db)
    return room_id, token


def room_metadata(room_id):
    if shared_state_enabled():
        raw = redis_command(["GET", auth_key(room_id)])
        return json.loads(raw) if raw else None
    with lock:
        return load_db().get("rooms", {}).get(room_id, {}).get("auth")


def issue_session(room_id):
    token = secrets.token_urlsafe(32)
    if shared_state_enabled():
        redis_command(["SET", session_key(token), room_id, "EX", SESSION_TTL])
    else:
        with lock:
            db = load_db()
            db.setdefault("sessions", {})[hashlib.sha256(token.encode()).hexdigest()] = {
                "room": room_id, "expires": int(time.time()) + SESSION_TTL,
            }
            save_db(db)
    return token


def create_or_join(environ, start):
    try:
        body = read_body(environ, 16_384)
    except (ValueError, json.JSONDecodeError):
        return json_response(start, "400 Bad Request", {"error": "Invalid request"})
    passcode = body.get("passcode", "") if isinstance(body, dict) else ""
    if not isinstance(passcode, str) or len(passcode) < 12 or len(passcode) > 256:
        return json_response(start, "400 Bad Request", {"error": "Choose a passphrase of at least 12 characters"})

    action = body.get("action")
    if action == "create":
        initial = body.get("state") or blank_state()
        if not valid_state(initial):
            initial = blank_state()
        try:
            room_id, token = create_room(passcode, initial)
        except (OSError, RuntimeError, urllib.error.URLError):
            return json_response(start, "503 Service Unavailable", {"error": "Shared storage is unavailable"})
        return json_response(start, "201 Created", {"roomId": room_id, "token": token})

    room_id = body.get("roomId", "")
    if action != "join" or not isinstance(room_id, str) or not ROOM_RE.fullmatch(room_id):
        return json_response(start, "400 Bad Request", {"error": "Invalid invite link"})
    try:
        metadata = room_metadata(room_id)
        if not metadata:
            return json_response(start, "404 Not Found", {"error": "That space was not found"})
        if not check_passcode(passcode, metadata):
            return json_response(start, "401 Unauthorized", {"error": "That passphrase did not match"})
        token = issue_session(room_id)
    except (OSError, ValueError, RuntimeError, urllib.error.URLError):
        return json_response(start, "503 Service Unavailable", {"error": "Shared storage is unavailable"})
    return json_response(start, "200 OK", {"roomId": room_id, "token": token})


def authenticated_room(environ):
    room_id = environ.get("HTTP_X_ROOM_ID", "")
    token = environ.get("HTTP_X_ROOM_TOKEN", "")
    if not ROOM_RE.fullmatch(room_id) or len(token) < 32:
        return None
    if shared_state_enabled():
        return room_id if redis_command(["GET", session_key(token)]) == room_id else None
    with lock:
        session = load_db().get("sessions", {}).get(hashlib.sha256(token.encode()).hexdigest())
        return room_id if session and session["room"] == room_id and session["expires"] > int(time.time()) else None


def application(environ, start):
    path, method = environ.get("PATH_INFO", "/"), environ["REQUEST_METHOD"]
    if path in ("/", "/index.html") and method == "GET":
        with open(INDEX_FILE, "rb") as f:
            return respond(start, "200 OK", f.read(), "text/html; charset=utf-8")
    if path == "/install.html" and method == "GET":
        with open(os.path.join(HERE, "install.html"), "rb") as f:
            return respond(start, "200 OK", f.read(), "text/html; charset=utf-8")
    if path == "/install-on-iphone.mp4" and method == "GET":
        with open(os.path.join(HERE, "install-on-iphone.mp4"), "rb") as f:
            return respond(start, "200 OK", f.read(), "video/mp4")
    if path in ("/manifest.json", "/icon.png") and method == "GET":
        with open(os.path.join(HERE, path[1:]), "rb") as f:
            return respond(start, "200 OK", f.read(), "application/manifest+json" if path.endswith("json") else "image/png")
    if path not in ("/api/rooms", "/api/state"):
        return json_response(start, "404 Not Found", {})
    if on_vercel() and not shared_state_enabled():
        return json_response(start, "503 Service Unavailable", {"error": "Shared storage is not connected yet"})
    if path == "/api/rooms" and method == "POST":
        return create_or_join(environ, start)
    if path != "/api/state":
        return json_response(start, "405 Method Not Allowed", {"error": "Method not allowed"})
    if method not in ("GET", "POST"):
        return json_response(start, "405 Method Not Allowed", {"error": "Method not allowed"})

    try:
        room_id = authenticated_room(environ)
    except (OSError, RuntimeError, urllib.error.URLError):
        return json_response(start, "503 Service Unavailable", {"error": "Shared storage is unavailable"})
    if not room_id:
        return json_response(start, "401 Unauthorized", {"error": "Please unlock this space again"})

    if method == "GET":
        try:
            if shared_state_enabled():
                value = redis_command(["GET", state_key(room_id)])
                return respond(start, "200 OK", (value or "{}").encode())
            with lock:
                value = load_db().get("rooms", {}).get(room_id, {}).get("state", blank_state())
            return json_response(start, "200 OK", value)
        except (OSError, ValueError, RuntimeError, urllib.error.URLError):
            return json_response(start, "503 Service Unavailable", {"error": "Shared storage is unavailable"})

    try:
        incoming = read_body(environ)
    except (ValueError, json.JSONDecodeError):
        return json_response(start, "400 Bad Request", {"error": "Invalid state"})
    if not valid_state(incoming):
        return json_response(start, "400 Bad Request", {"error": "Invalid state"})
    try:
        if shared_state_enabled():
            merged = redis_command(["EVAL", MERGE_SCRIPT, 1, state_key(room_id), json.dumps(incoming)])
            return respond(start, "200 OK", merged.encode())
        with lock:
            db = load_db()
            room = db.get("rooms", {}).get(room_id)
            if not room:
                return json_response(start, "404 Not Found", {"error": "That space was not found"})
            room["state"] = merge(room.get("state", blank_state()), incoming)
            save_db(db)
            result = room["state"]
        return json_response(start, "200 OK", result)
    except (OSError, ValueError, RuntimeError, urllib.error.URLError):
        return json_response(start, "503 Service Unavailable", {"error": "Shared storage is unavailable"})


class ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


# Vercel's Python runtime detects a WSGI application exposed as `app` in
# server.py and serves it as the project entry point.
app = application


def lan_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return "localhost"
    finally:
        sock.close()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8765))
    print(f"Us, softly is running ♡\n  On this Mac:  http://localhost:{port}\n  On your phones (same Wi-Fi):  http://{lan_ip()}:{port}")
    make_server("0.0.0.0", port, application, ThreadingServer, QuietHandler).serve_forever()
