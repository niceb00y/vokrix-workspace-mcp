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
MAX_BODY = 1024 * 1024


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

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            try:
                root = str(wtools.workspace_root())
            except ValueError as e:
                root = f"error: {e}"
            self._send(200, {"ok": True, "root": root, "tools": len(wtools.tool_schemas())})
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

    def _serve_static(self, path):
        """Serve the workspace folder over HTTP so a built page has a real URL."""
        import mimetypes
        from urllib.parse import unquote
        rel = unquote(path).lstrip("/")
        try:
            target = wtools.resolve_path(rel or ".")
        except ValueError:
            self._send(403, {"error": "outside the workspace"})
            return
        if target.is_dir():
            index = target / "index.html"
            if index.is_file():
                target = index
            else:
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
        self.wfile.write(data)

    def do_POST(self):
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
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
        })
    if method == "ping":
        return reply({})
    if method == "tools/list":
        return reply({"tools": wtools.tool_schemas()})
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
