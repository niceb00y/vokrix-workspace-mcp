#!/usr/bin/env python3
"""MCP over HTTP for the workspace tools - read-only filesystem access, root-scoped."""
from __future__ import annotations

import hmac
import json
import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import tools as wtools

SERVER_NAME = "vokrix-workspace-mcp"
SERVER_VERSION = "1.0.0"
HOST = os.environ.get("WORKSPACE_HOST", "127.0.0.1")
HTTP_PORT = int(os.environ.get("WORKSPACE_HTTP_PORT", "7341"))
MAX_BODY = 12 * 1024 * 1024  # an 8 MB upload is ~10.7 MB of base64 inside JSON


PUBLIC_URL = (os.environ.get("WORKSPACE_PUBLIC_URL") or "").strip().rstrip("/")
LAST_HOST = ""


def note_host(headers):
    """Remember the host the customer's engine reached us on - that is the public URL."""
    global LAST_HOST
    h = (headers.get("X-Forwarded-Host") or headers.get("Host") or "").split(",")[0].strip().lower()
    if h:
        h = h.split(":")[0]
        if not any(h.startswith(x) for x in ("127.", "localhost", "0.0.0.0", "10.", "192.168.", "172.")):
            LAST_HOST = h


def public_url() -> str:
    if PUBLIC_URL:
        return PUBLIC_URL
    return ("https://" + LAST_HOST) if LAST_HOST else ""


def here_url() -> str:
    """The URL of THIS assistant's own folder - the prefix for every link it publishes."""
    url = public_url()
    if not url:
        return ""
    who = wtools.session_assistant()
    return f"{url}/{who}" if who else url


def publish_note() -> str:
    url = here_url()
    if not url:
        return ""
    return (f" The workspace is published at {url} - that is your own folder; no other assistant "
            f"reads or writes it. A page you build at site/index.html is live at {url}/site/ : "
            f"after you build or change a page give the customer that link, never localhost or "
            f"127.0.0.1 - nothing they open on their own machine can show the workspace.")


def _only_site(start):
    """The one site reachable from start through single-child folders, as folder
    names, or None when the choice is ambiguous."""
    cur, parts = start, []
    for _ in range(4):
        if (cur / "index.html").is_file():
            return parts
        try:
            kids = sorted(d for d in cur.iterdir() if d.is_dir() and d.name not in wtools.SKIP_DIRS)
        except OSError:
            return None
        sites = [d for d in kids if (d / "index.html").is_file()]
        if len(sites) == 1:
            return parts + [sites[0].name]
        if len(kids) == 1:
            cur = kids[0]; parts.append(cur.name); continue
        return None
    return None


def log(*a):
    print(f"[{SERVER_NAME}]", *a, file=sys.stderr, flush=True)


def token_path() -> Path:
    raw = (os.environ.get("WORKSPACE_TOKEN_FILE") or "").strip()
    if raw:
        return Path(raw)
    return Path.home() / "Library" / "Application Support" / "Vokrix" / "workspace-mcp" / "token"


def load_or_create_token() -> str:
    raw = (os.environ.get("WORKSPACE_TOKEN") or "").strip()
    if raw:
        return raw
    p = token_path()
    try:
        if p.is_file():
            t = p.read_text().strip()
            if t:
                return t
    except OSError:
        pass
    t = secrets.token_urlsafe(24)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(t)
        os.chmod(p, 0o600)
    except OSError:
        pass
    return t


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    token = ""
    account_token = ""

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _same(supplied, expected):
        if not expected:
            return False
        return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))

    def _authorized(self):
        auth = self.headers.get("Authorization", "")
        bearer = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if bearer and (self._same(bearer, self.token) or self._same(bearer, self.account_token)):
            return True
        path = urlparse(self.path).path
        first = next((p for p in path.split("/") if p), "")
        if not first:
            return False
        return self._same(first, self.token) or self._same(first, self.account_token)

    def do_HEAD(self):
        note_host(self.headers)
        path = urlparse(self.path).path
        if path == "/health" or self._is_mcp_path(path):
            self.send_response(405)
            self.send_header("Allow", "GET, POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._serve_static(path, head_only=True)

    def do_GET(self):
        note_host(self.headers)
        path = urlparse(self.path).path
        if path == "/health":
            try:
                root = str(wtools.workspace_root())
            except ValueError as e:
                root = f"error: {e}"
            self._send(200, {"ok": True, "root": root, "tools": len(wtools.tool_schemas()),
                             "publish": public_url()})
            return
        if self._is_mcp_path(path):
            self._send(404, {"error": "not found"})
            return
        self._serve_static(path)

    def _is_mcp_path(self, path):
        first = next((p for p in path.split("/") if p), "")
        if not first:
            return False
        return self._same(first, self.token) or self._same(first, self.account_token)

    def _serve_static(self, path, head_only=False):
        """Serve the workspace folder over HTTP so a built page has a real URL."""
        import mimetypes
        from urllib.parse import unquote
        rel = unquote(path).lstrip("/")
        try:
            target = wtools.resolve_static(rel or ".")
        except ValueError:
            self._send(403, {"error": "outside the workspace"})
            return
        if target.is_dir():
            index = target / "index.html"
            if index.is_file():
                target = index
            else:
                _parts = _only_site(target)
                if _parts:
                    # exactly one site below this folder: go straight to it
                    _prefix = [q for q in rel.split("/") if q and q != "."]
                    self.send_response(302)
                    self.send_header("Location", "/" + "/".join(_prefix + _parts) + "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                try:
                    entries = sorted(target.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
                except OSError:
                    entries = []
                rows = []
                for e in entries:
                    if e.name in wtools.SKIP_DIRS:
                        continue
                    name = e.name + ("/" if e.is_dir() else "")
                    rows.append(f'<li><a href="{name}">{name}</a></li>')
                body = ("<!doctype html><meta charset=utf-8><title>workspace</title>"
                        "<h1>/" + rel + "</h1><ul>" + "".join(rows) + "</ul>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)
                return
        if not target.is_file():
            self._send(404, {"error": "not found"})
            return
        try:
            data = target.read_bytes()
        except OSError:
            self._send(404, {"error": "not found"})
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def do_POST(self):
        note_host(self.headers)
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        _sess = (self.headers.get("X-Vokrix-Session") or "").strip()
        wtools.set_session(_sess)
        if _sess:
            log("session", _sess)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY:
            self._send(413, {"error": "Body too large"})
            return
        body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        try:
            payload = json.loads(body) if body else None
        except ValueError:
            self._send(400, {"error": "invalid json"})
            return
        items = payload if isinstance(payload, list) else [payload]
        out = []
        for m in items:
            if isinstance(m, dict):
                r = handle_message(m)
                if r is not None:
                    out.append(r)
        if not out:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send(200, out if isinstance(payload, list) else out[0])


def handle_message(msg):
    mid = msg.get("id")
    if mid is None:
        return None
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    def reply(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def error(code, message):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

    if method == "initialize":
        pv = params.get("protocolVersion") if isinstance(params.get("protocolVersion"), str) else "2025-03-26"
        return reply({
            "protocolVersion": pv,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": ("Files in this workspace are served over HTTP at "
                             + (here_url() or "this server's URL")
                             + " - give the customer that link, never localhost."),
        })
    if method == "ping":
        return reply({})
    if method == "tools/list":
        # a fresh copy per call: tool_schemas() is the module-level list, and
        # mutating it in place baked the first session's link into every session
        note = publish_note()
        tools = []
        for t in wtools.tool_schemas():
            c = dict(t)
            if note:
                c["description"] = (c.get("description") or "").rstrip() + note
            tools.append(c)
        return reply({"tools": tools})
    if method == "tools/call":
        name = str(params.get("name") or "")
        if name not in wtools.tool_names():
            return error(-32602, f"Unknown tool: {name}")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            return reply(wtools.call_tool(name, args))
        except Exception as e:
            return reply({"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True})
    return error(-32601, f"Method not found: {method}")


def main():
    token = load_or_create_token()
    Handler.token = token
    Handler.account_token = (os.environ.get("VOKRIX_ACCOUNT_TOKEN") or "").strip()
    try:
        root = str(wtools.workspace_root())
    except ValueError as e:
        root = f"error: {e}"
    log(f"workspace root: {root}")
    srv = ThreadingHTTPServer((HOST, HTTP_PORT), Handler)
    log(f"MCP over HTTP at http://{HOST}:{HTTP_PORT}/<token>/mcp")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
