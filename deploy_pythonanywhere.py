"""Publish "Us, softly" to a free PythonAnywhere account.

Needs .env.deploy next to this file with PA_USERNAME, PA_API_TOKEN and US_PASSCODE.
Run:  python3 deploy_pythonanywhere.py
Safe to run again after changing the app; your saved notes are kept.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ["index.html", "server.py", "manifest.json", "icon.png"]


def read_env(path):
    env = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


env = read_env(os.path.join(HERE, ".env.deploy"))
USER, TOKEN, PASSCODE = env["PA_USERNAME"], env["PA_API_TOKEN"], env["US_PASSCODE"]
HOST = env.get("PA_HOST", "www.pythonanywhere.com")
DOMAIN = f"{USER}.pythonanywhere.com" if HOST.startswith("www") else f"{USER}.eu.pythonanywhere.com"
API = f"https://{HOST}/api/v0/user/{USER}"
APP_DIR = f"/home/{USER}/us-softly"


def call(method, path, data=None, files=None):
    headers = {"Authorization": f"Token {TOKEN}"}
    body = None
    if files is not None:
        boundary = uuid.uuid4().hex
        parts = []
        for name, content in files.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{name}"\r\n'
                         f"Content-Type: application/octet-stream\r\n\r\n".encode() + content + b"\r\n")
        body = b"".join(parts) + f"--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(API + path, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            text = r.read().decode()
            return r.status, (json.loads(text) if text.strip().startswith(("{", "[")) else text)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]


def upload(remote_path, content):
    status, resp = call("POST", f"/files/path{remote_path}", files={"content": content})
    if status not in (200, 201):
        raise SystemExit(f"Upload of {remote_path} failed ({status}): {resp}")


for name in FILES:
    with open(os.path.join(HERE, name), "rb") as f:
        upload(f"{APP_DIR}/{name}", f.read())
print(f"Uploaded {len(FILES)} files")

status, apps = call("GET", "/webapps/")
if status == 401:
    raise SystemExit("PythonAnywhere rejected the API token. Check PA_USERNAME and PA_API_TOKEN.")
if not any(a.get("domain_name") == DOMAIN for a in (apps if isinstance(apps, list) else [])):
    for version in ("python313", "python312", "python311", "python310"):
        status, resp = call("POST", "/webapps/", {"domain_name": DOMAIN, "python_version": version})
        if status in (200, 201):
            print(f"Created web app {DOMAIN} ({version})")
            break
    else:
        raise SystemExit(f"Could not create the web app ({status}): {resp}")

wsgi = (
    "import os, sys\n"
    f"os.environ['US_PASSCODE'] = {PASSCODE!r}\n"
    f"sys.path.insert(0, {APP_DIR!r})\n"
    "from server import application  # noqa\n"
)
upload(f"/var/www/{DOMAIN.replace('.', '_')}_wsgi.py", wsgi.encode())
call("PATCH", f"/webapps/{DOMAIN}/", {"force_https": "true"})
status, resp = call("POST", f"/webapps/{DOMAIN}/reload/")
if status != 200:
    raise SystemExit(f"Reload failed ({status}): {resp}")
print(f"Live at https://{DOMAIN}")
