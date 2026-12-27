#!/usr/bin/env python3
"""Compares the reserve's Cloudflare workers with this checkout, and uploads their code.

    tools/cloudflare.py edge show|upload
    tools/cloudflare.py brain show|upload|settings

edge is dtek-edge (edge/worker.js and app/static/page.html), brain is dtek-brain (packed by edge/bundle.py).
show prints `same` or `DIFFERS` per module and exits 1 if any differs. upload replaces the code only, and only
from a clean main equal to origin/main, then shows again. settings prints the brain's compatibility settings and
bindings. Credentials: CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID from the environment.
"""
import email
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import NoReturn, Optional

ROOT = Path(__file__).resolve().parents[1]
API = "https://api.cloudflare.com/client/v4/accounts/{account}/workers/scripts/{name}"
TIMEOUT_S = 60


def die(message: str) -> NoReturn:
    print(f"cloudflare: {message}", file=sys.stderr)
    sys.exit(2)


def edge_modules() -> dict[str, tuple[str, bytes]]:
    types = {"edge/worker.js": "application/javascript+module", "app/static/page.html": "text/plain"}
    return {path: (kind, (ROOT / path).read_bytes()) for path, kind in types.items()}


def brain_modules() -> dict[str, tuple[str, bytes]]:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "bundle.json"
        if subprocess.run([sys.executable, "edge/bundle.py", str(out)], cwd=ROOT, stdout=subprocess.DEVNULL).returncode:
            die("edge/bundle.py failed")
        files = json.loads(out.read_text())["files"]
    return {path: ("text/x-python", text.encode()) for path, text in files.items()}


TARGETS = {
    "edge": ("dtek-edge", "edge/worker.js", edge_modules, ("show", "upload")),
    "brain": ("dtek-brain", "worker.py", brain_modules, ("show", "upload", "settings")),
}


def credential(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        die(f"{name} is not set in the environment")
    return value


def call(worker: str, path: str, method: str = "GET", data: Optional[bytes] = None,
         kind: Optional[str] = None) -> tuple[str, bytes]:
    """On failure it prints Cloudflare's errors only: the URL and headers hold the account id and token."""
    url = API.format(account=credential("CLOUDFLARE_ACCOUNT_ID"), name=worker) + path
    headers = {"Authorization": f"Bearer {credential('CLOUDFLARE_API_TOKEN')}"}
    if kind:
        headers["Content-Type"] = kind
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers, method=method), timeout=TIMEOUT_S) as r:
            return r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        try:
            errors = [f"{err.get('code')}: {err.get('message')}" for err in json.loads(e.read())["errors"]]
        except Exception:
            errors = []
        die(f"{method} {worker}{path}: HTTP {e.code} {'; '.join(errors)}".rstrip())
    except OSError as e:
        die(f"{method} {worker}{path}: {getattr(e, 'reason', e)}")


def deployed(worker: str) -> dict[str, tuple[str, bytes]]:
    kind, body = call(worker, "/content/v2")
    message = email.message_from_bytes(f"Content-Type: {kind}\r\n\r\n".encode() + body)
    if not message.is_multipart():
        die(f"GET {worker}/content/v2: not a multipart answer ({kind})")
    return {part.get_param("name", header="content-disposition"):
            (part.get_content_type(), part.get_payload(decode=True)) for part in message.get_payload()}


def show(worker: str, modules: dict[str, tuple[str, bytes]]) -> bool:
    live = deployed(worker)
    differs = False
    for path in sorted(set(live) | set(modules)):
        kind, body = live.get(path, ("missing", None))
        same = path in modules and modules[path][1] == body
        differs = differs or not same
        print(f"  {path} {kind} {'same' if same else 'DIFFERS'}")
    return differs


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def refuse_unless_pushed_main() -> None:
    branch = git("symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
    if branch != "main":
        die(f"the checkout is on '{branch or 'a detached HEAD'}', not main. Only main is uploaded.")
    if git("diff", "--quiet", "HEAD", "--").returncode:
        die("there are uncommitted changes. Commit them to main and push first.")
    if git("fetch", "-q", "origin", "main").returncode:
        die("git fetch origin main failed")
    head, origin = (git("rev-parse", ref).stdout.strip() for ref in ("HEAD", "origin/main"))
    if not head or head != origin:
        die(f"HEAD {head[:7]} is not origin/main {origin[:7]}. Push (or pull) first.")


def upload(worker: str, main: str, modules: dict[str, tuple[str, bytes]]) -> None:
    """Metadata with main_module alone: PUT /content then keeps the worker's settings as they are."""
    boundary = uuid.uuid4().hex
    parts = [('name="metadata"', "application/json", json.dumps({"main_module": main}).encode())]
    parts += [(f'name="{path}"; filename="{path}"', kind, body) for path, (kind, body) in modules.items()]
    data = b"".join(f"--{boundary}\r\nContent-Disposition: form-data; {disposition}\r\nContent-Type: {kind}\r\n\r\n"
                    .encode() + body + b"\r\n" for disposition, kind, body in parts) + f"--{boundary}--\r\n".encode()
    answer = json.loads(call(worker, "/content", "PUT", data, f"multipart/form-data; boundary={boundary}")[1])
    if not answer.get("success"):
        die(f"PUT {worker}/content: {answer.get('errors')}")
    print(f"{worker}: uploaded {len(modules)} modules")


def settings(worker: str) -> None:
    result = json.loads(call(worker, "/settings")[1])["result"]
    for key in ("compatibility_date", "compatibility_flags", "usage_model"):
        print(f"  {key}: {result.get(key)}")
    print(f"  bindings: {sorted((b['name'], b['type']) for b in result.get('bindings', []))}")


def main() -> None:
    args = sys.argv[1:]
    if len(args) != 2 or args[0] not in TARGETS or args[1] not in TARGETS[args[0]][3]:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    (worker, main_module, modules, _), action = TARGETS[args[0]], args[1]
    credential("CLOUDFLARE_API_TOKEN")
    credential("CLOUDFLARE_ACCOUNT_ID")
    if action == "settings":
        return settings(worker)
    if action == "upload":
        refuse_unless_pushed_main()
    files = modules()
    if action == "upload":
        upload(worker, main_module, files)
    sys.exit(1 if show(worker, files) else 0)


if __name__ == "__main__":
    main()
