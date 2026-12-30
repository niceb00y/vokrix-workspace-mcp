"""Workspace tools: read_file, list_dir, glob, grep.

Read-only and root-scoped: every path argument is resolved with realpath and
rejected if it escapes WORKSPACE_ROOT, so a symlink pointing outside the
project cannot be read. write_file / edit_file (next step) gate on _read_full.
"""
from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

MAX_READ_BYTES = 400_000
READ_CHAR_BUDGET = 30_000
LIST_LIMIT = 400
GLOB_LIMIT = 100
GREP_DEFAULT_LIMIT = 30
SKIP_DIRS = {
    ".vokrix", ".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".next", ".turbo",
}

# Files fully read through read_file this session. write_file / edit_file will
# refuse to touch anything not in here (the read-before-write rule).
import threading as _threading

_SESSION = _threading.local()
_STATE_LOCK = _threading.Lock()
_read_sessions: dict = {}
_cmd_sessions: dict = {}


def set_session(sid: str):
    """Per-request session from the engine (X-Vokrix-Session). The cwd and the
    read-before-write memory hang off it, so one assistant's shell state is
    not another assistant's."""
    _SESSION.sid = sid or ""


def _sid() -> str:
    return getattr(_SESSION, "sid", "") or ""


class _SessionMap:
    """Dict-like view over one dict per session: the module-level names below
    stay the same while the state behind them is per session."""

    def __init__(self, kind):
        self._kind = kind

    def _d(self):
        sid = _sid()
        with _STATE_LOCK:
            if self._kind == "read":
                return _read_sessions.setdefault(sid, {})
            st = _cmd_sessions.get(sid)
            if st is None:
                st = {"cwd": None, "count": 0, "at": 0.0}
                _cmd_sessions[sid] = st
            return st

    def __contains__(self, k):
        return k in self._d()

    def __getitem__(self, k):
        return self._d()[k]

    def __setitem__(self, k, v):
        self._d()[k] = v

    def __delitem__(self, k):
        del self._d()[k]

    def get(self, k, default=None):
        return self._d().get(k, default)


_read_full = _SessionMap("read")


def text_result(text):
    return {"content": [{"type": "text", "text": text}]}


def _slug(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", (raw or "").strip())[:64].strip("_")


def session_assistant() -> str:
    """The assistant this request belongs to. The engine sends
    X-Vokrix-Session: <user_id>|<assistant_type>; each assistant gets its own
    folder under the workspace, so two assistants never share site/index.html."""
    sid = _sid()
    return _slug(sid.split("|", 1)[1]) if "|" in sid else ""


def base_root() -> Path:
    """The account workspace root (WORKSPACE_ROOT) - it holds one folder per assistant."""
    raw = (os.environ.get("WORKSPACE_ROOT") or "").strip()
    if not raw and Path("/data").is_dir():
        raw = "/data"
    if not raw:
        raise ValueError("WORKSPACE_ROOT is not set - choose a project folder first")
    root = Path(os.path.realpath(raw))
    if not root.is_dir():
        raise ValueError(f"WORKSPACE_ROOT is not a directory: {raw}")
    return root


def workspace_root() -> Path:
    """Where the tools work: <base_root>/<assistant> when the session names one,
    the base root otherwise. Every path is resolved inside it, so one assistant
    cannot read or write another assistant's files."""
    base = base_root()
    who = session_assistant()
    if not who:
        return base
    root = base / who
    root.mkdir(parents=True, exist_ok=True)
    return root


def resolve_static(rel: str) -> Path:
    """Resolve a public URL path against the BASE root, so /<assistant>/<folder>/
    serves that assistant's folder. Used by the HTTP publishing side only."""
    base = base_root()
    rel = (rel or "").strip().lstrip("/") or "."
    target = Path(os.path.realpath(os.path.join(base, rel)))
    try:
        target.relative_to(base)
    except ValueError:
        raise ValueError(f"path is outside the workspace root: {rel}")
    return target


def resolve_path(p):
    root = workspace_root()
    rel = (p or "").strip() or "."
    target = Path(os.path.realpath(rel if os.path.isabs(rel) else os.path.join(root, rel)))
    try:
        target.relative_to(root)
    except ValueError:
        raise ValueError(f"path is outside the workspace root: {p}")
    return target


class Ignores:
    """Root .gitignore; slash-less patterns matched against the basename."""

    def __init__(self, root: Path):
        self.root = root
        self.pats = []
        gi = root / ".gitignore"
        if gi.is_file():
            for line in gi.read_text(errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or line.startswith("!"):
                    continue
                self.pats.append(line.rstrip("/"))

    def match(self, rel: str, name: str) -> bool:
        for p in self.pats:
            if "/" in p:
                if rel == p or rel.startswith(p + "/") or fnmatch.fnmatch(rel, p):
                    return True
            elif fnmatch.fnmatch(name, p):
                return True
        return False


def read_file(args):
    raw = args.get("path")
    if not raw:
        raise ValueError("path is required")
    target = resolve_path(raw)
    if not target.exists():
        raise ValueError(f"no such file: {raw}")
    if target.is_dir():
        raise ValueError(f"{raw} is a directory - use list_dir")
    size = target.stat().st_size
    if size > MAX_READ_BYTES:
        raise ValueError(f"{raw} is {size} bytes, over the {MAX_READ_BYTES} byte read limit")
    data = target.read_bytes()
    if b"\x00" in data[:8192]:
        raise ValueError(f"{raw} looks like a binary file ({size} bytes)")
    lines = data.decode("utf-8", "replace").splitlines()
    total = len(lines)
    offset = int(args.get("offset") or 1)
    if offset < 1:
        offset = 1
    limit = int(args.get("limit") or 0)
    start = offset - 1
    if total and start >= total:
        raise ValueError(f"offset {offset} is past the end of {raw} ({total} lines)")
    end = min(total, start + limit) if limit > 0 else total
    width = len(str(max(total, 1)))
    out = []
    used = 0
    i = start
    while i < end:
        line = f"{i + 1:>{width}}\t{lines[i]}"
        if out and used + len(line) + 1 > READ_CHAR_BUDGET:
            break
        out.append(line)
        used += len(line) + 1
        i += 1
    body = "\n".join(out)
    if offset == 1 and i >= total:
        _read_full[str(target)] = target.stat().st_mtime
        tail = f"\n\n[end of file - {total} lines]" if total else "\n\n[empty file]"
    else:
        tail = f"\n\n[showing lines {offset}-{i} of {total} - call read_file again with offset={i + 1}]"
    return text_result(body + tail)


def list_dir(args):
    raw = args.get("path") or "."
    target = resolve_path(raw)
    if not target.exists():
        raise ValueError(f"no such directory: {raw}")
    if not target.is_dir():
        raise ValueError(f"{raw} is not a directory")
    depth = max(1, min(int(args.get("depth") or 2), 4))
    out = []
    truncated = False

    def walk(d: Path, level: int):
        nonlocal truncated
        try:
            entries = sorted(d.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return
        for e in entries:
            if len(out) >= LIST_LIMIT:
                truncated = True
                return
            if e.is_dir() and e.name in SKIP_DIRS:
                continue
            indent = "  " * level
            try:
                if e.is_dir() and not e.is_symlink():
                    out.append(f"{indent}{e.name}/")
                    if level + 1 < depth:
                        walk(e, level + 1)
                else:
                    sz = e.stat().st_size if e.exists() else 0
                    out.append(f"{indent}{e.name}  ({sz}B)")
            except OSError:
                continue

    walk(target, 0)
    body = "\n".join(out) if out else "(empty directory)"
    if truncated:
        body += f"\n\n[{LIST_LIMIT} entries shown - narrow the path or lower depth]"
    return text_result(body)


def glob_tool(args):
    pattern = str(args.get("pattern") or "").strip().lstrip("/")
    if not pattern:
        raise ValueError("pattern is required")
    raw = args.get("path") or "."
    base = resolve_path(raw)
    if not base.is_dir():
        raise ValueError(f"{raw} is not a directory")
    ignores = Ignores(workspace_root())
    try:
        candidates = list(base.glob(pattern))
    except Exception as e:
        raise ValueError(f"invalid glob pattern {pattern!r}: {e}")
    hits = []
    for p in candidates:
        try:
            rel_base = p.relative_to(base)
        except ValueError:
            continue
        if set(rel_base.parts) & SKIP_DIRS or p.is_dir():
            continue
        rel = p.relative_to(ignores.root).as_posix()
        if ignores.match(rel, p.name):
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            mt = 0.0
        hits.append((mt, rel))
    if not hits:
        return text_result(f"No files matched {pattern} in {raw}")
    hits.sort(key=lambda t: (-t[0], t[1]))
    body = "\n".join(h[1] for h in hits[:GLOB_LIMIT])
    if len(hits) > GLOB_LIMIT:
        body += f"\n\n[{len(hits)} files matched, showing the {GLOB_LIMIT} most recently modified]"
    return text_result(body)


def _walk(base: Path, ignores: Ignores):
    for dirpath, dirnames, filenames in os.walk(base):
        d = Path(dirpath)
        kept = []
        for name in sorted(dirnames):
            p = d / name
            if name in SKIP_DIRS or p.is_symlink():
                continue
            if ignores.match(p.relative_to(ignores.root).as_posix(), name):
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            p = d / name
            if ignores.match(p.relative_to(ignores.root).as_posix(), name):
                continue
            yield p


def grep(args):
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("pattern is required")
    raw = args.get("path") or "."
    base = resolve_path(raw)
    if not base.exists():
        raise ValueError(f"no such path: {raw}")
    mode = args.get("output_mode") or "files_with_matches"
    if mode not in ("files_with_matches", "content", "count"):
        raise ValueError("output_mode must be files_with_matches, content or count")
    flags = re.IGNORECASE if (args.get("-i") or args.get("ignore_case")) else 0
    try:
        rx = re.compile(pattern, flags)
    except re.error as e:
        raise ValueError(f"invalid regular expression: {e}")
    globs = args.get("glob") or []
    if isinstance(globs, str):
        globs = [globs]
    gtype = str(args.get("type") or "").strip().lstrip(".").lower()
    ctx_c = int(args.get("-C") or 0)
    ctx_a = int(args.get("-A") or ctx_c)
    ctx_b = int(args.get("-B") or ctx_c)
    limit = int(args.get("head_limit") or GREP_DEFAULT_LIMIT)
    ignores = Ignores(workspace_root())
    files = [base] if base.is_file() else list(_walk(base, ignores))
    out = []
    files_hit = 0
    total_hits = 0
    for path in files:
        try:
            rel = path.relative_to(ignores.root).as_posix()
        except ValueError:
            rel = path.name
        if globs and not any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(path.name, g) for g in globs):
            continue
        if gtype and path.suffix.lstrip(".").lower() != gtype:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        lines = data.decode("utf-8", "replace").splitlines()
        hits = [i for i, ln in enumerate(lines) if rx.search(ln)]
        if not hits:
            continue
        files_hit += 1
        total_hits += len(hits)
        if mode == "files_with_matches":
            out.append(rel)
        elif mode == "count":
            out.append(f"{rel}:{len(hits)}")
        else:
            printed = set()
            stop = False
            for i in hits:
                lo = max(0, i - ctx_b)
                hi = min(len(lines), i + ctx_a + 1)
                for j in range(lo, hi):
                    if j in printed:
                        continue
                    printed.add(j)
                    out.append(f"{rel}:{j + 1}{':' if j == i else '-'}{lines[j]}")
                    if len(out) >= limit:
                        stop = True
                        break
                if stop:
                    break
        if len(out) >= limit:
            break
    if not out:
        return text_result(f"No matches for {pattern!r} in {raw}")
    body = "\n".join(out[:limit])
    if len(out) >= limit:
        body += (f"\n\n[head_limit {limit} reached - {files_hit} files, {total_hits} matches so far; "
                 "narrow the path or raise head_limit]")
    return text_result(body)


TOOL_SCHEMAS = [
    {
        "name": "read_file",
        "description": ("Read a text file from the workspace. Returns numbered lines. A long file comes back "
                        "a page at a time: call again with offset to continue."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the workspace root."},
                "offset": {"type": "integer", "description": "1-based line to start from (default 1)."},
                "limit": {"type": "integer", "description": "Maximum number of lines to return."},
            },
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "list_dir",
        "description": "List the directories and files under a workspace path, sorted, skipping .git/node_modules/venv.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path, relative to the workspace root (default the root)."},
                "depth": {"type": "integer", "description": "How many levels deep to walk (default 2, max 4)."},
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "glob",
        "description": ("Find files by glob pattern, e.g. **/*.py or src/**/test_*.js. Results are sorted by "
                        "most recently modified, capped at 100."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern; ** is supported."},
                "path": {"type": "string", "description": "Directory to search under (default the workspace root)."},
            },
            "required": ["pattern"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "grep",
        "description": ("Search file contents with a regular expression. Respects the root .gitignore and skips "
                        ".git/node_modules/venv. Default output is the list of matching files."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regular expression to search for."},
                "path": {"type": "string", "description": "File or directory to search (default the workspace root)."},
                "glob": {"type": "string", "description": "Only search files matching this glob, e.g. *.py."},
                "type": {"type": "string", "description": "Only search files with this extension, e.g. py."},
                "output_mode": {"type": "string", "enum": ["files_with_matches", "content", "count"],
                                "description": "files_with_matches (default), content, or count."},
                "-i": {"type": "boolean", "description": "Case-insensitive."},
                "-A": {"type": "integer", "description": "Lines of context after a match (content mode)."},
                "-B": {"type": "integer", "description": "Lines of context before a match (content mode)."},
                "-C": {"type": "integer", "description": "Lines of context before and after (content mode)."},
                "head_limit": {"type": "integer", "description": "Maximum lines returned (default 30)."},
            },
            "required": ["pattern"],
        },
        "annotations": {"readOnlyHint": True},
    },
]

_DISPATCH = {"read_file": read_file, "list_dir": list_dir, "glob": glob_tool, "grep": grep}


def tool_names():
    return set(_DISPATCH)


def tool_schemas():
    return TOOL_SCHEMAS


def call_tool(name, args):
    fn = _DISPATCH.get(name)
    if fn is None:
        raise ValueError(f"Unknown tool: {name}")
    return fn(args or {})


MAX_WRITE_BYTES = 1_000_000


def _gate(target: Path, raw: str):
    """Read-before-write: refuse unless this session read the whole file."""
    key = str(target)
    if key not in _read_full:
        if target.exists():
            raise ValueError(
                f"{raw} has not been read in this session - call read_file on it first"
            )
        return
    try:
        disk = target.stat().st_mtime
    except OSError:
        return
    if _read_full[key] != disk:
        del _read_full[key]
        raise ValueError(
            f"{raw} changed on disk since it was read - call read_file on it again"
        )


def write_file(args):
    raw = args.get("path")
    if not raw:
        raise ValueError("path is required")
    content = args.get("content")
    if not isinstance(content, str):
        raise ValueError("content is required and must be a string")
    data = content.encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise ValueError(f"content is {len(data)} bytes, over the {MAX_WRITE_BYTES} byte write limit")
    target = resolve_path(raw)
    if target.is_dir():
        raise ValueError(f"{raw} is a directory")
    existed = target.exists()
    _gate(target, raw)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    _read_full[str(target)] = target.stat().st_mtime
    verb = "Overwrote" if existed else "Created"
    return text_result(f"{verb} {raw} - {len(data)} bytes, {len(content.splitlines())} lines")


def edit_file(args):
    raw = args.get("path")
    if not raw:
        raise ValueError("path is required")
    old = args.get("old_string")
    new = args.get("new_string")
    if not isinstance(old, str) or not old:
        raise ValueError("old_string is required and must not be empty")
    if not isinstance(new, str):
        raise ValueError("new_string is required and must be a string")
    target = resolve_path(raw)
    if not target.exists():
        raise ValueError(f"no such file: {raw}")
    if target.is_dir():
        raise ValueError(f"{raw} is a directory")
    _gate(target, raw)
    text = target.read_bytes().decode("utf-8", "replace")
    n = text.count(old)
    if n == 0:
        raise ValueError(
            f"old_string was not found in {raw} - it must match the file exactly, "
            "including whitespace and indentation"
        )
    replace_all = bool(args.get("replace_all"))
    if n > 1 and not replace_all:
        raise ValueError(
            f"old_string appears {n} times in {raw} - include more surrounding context so it "
            "is unique, or pass replace_all=true"
        )
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    target.write_bytes(updated.encode("utf-8"))
    _read_full[str(target)] = target.stat().st_mtime
    count = n if replace_all else 1
    return text_result(f"Edited {raw} - replaced {count} occurrence{'s' if count != 1 else ''}")


TOOL_SCHEMAS = TOOL_SCHEMAS + [
    {
        "name": "write_file",
        "description": (
            "Create a file, or overwrite one that already exists. Overwriting requires that the "
            "file was fully read in this session. Prefer edit_file for changing part of a file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the workspace root."},
                "content": {"type": "string", "description": "The complete new contents of the file."},
            },
            "required": ["path", "content"],
        },
        "annotations": {"readOnlyHint": False},
    },
    {
        "name": "edit_file",
        "description": (
            "Replace an exact string in a file. old_string must match character for character and "
            "be unique in the file unless replace_all is true. The file must have been read in "
            "this session first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the workspace root."},
                "old_string": {"type": "string", "description": "The exact text to replace."},
                "new_string": {"type": "string", "description": "The text to put in its place."},
                "replace_all": {"type": "boolean", "description": "Replace every occurrence instead of requiring a unique match."},
            },
            "required": ["path", "old_string", "new_string"],
        },
        "annotations": {"readOnlyHint": False},
    },
]

_DISPATCH["write_file"] = write_file
_DISPATCH["edit_file"] = edit_file


MAX_UPLOAD_BYTES = 8 * 1024 * 1024


def upload_file(args):
    """Save binary bytes (a photo, a PDF) into the workspace from base64.

    write_file takes text only, so this is how an image gets into a folder a
    page can point at. Overwriting needs overwrite=true: read_file refuses
    binary files, so the read-before-write rule can never be satisfied for one.
    """
    import base64 as _b64
    raw = args.get("path")
    if not raw:
        raise ValueError("path is required")
    b64 = args.get("content_base64")
    if not isinstance(b64, str) or not b64.strip():
        raise ValueError("content_base64 is required and must be a base64 string")
    b64 = b64.strip()
    if b64.startswith("data:") and "," in b64:
        b64 = b64.split(",", 1)[1]
    try:
        data = _b64.b64decode("".join(b64.split()))
    except Exception as e:
        raise ValueError(f"content_base64 is not valid base64: {e}")
    if not data:
        raise ValueError("content_base64 decoded to 0 bytes")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(
            f"file is {len(data)} bytes, over the {MAX_UPLOAD_BYTES} byte upload limit"
        )
    target = resolve_path(raw)
    if target.is_dir():
        raise ValueError(f"{raw} is a directory")
    existed = target.exists()
    if existed and not bool(args.get("overwrite")):
        raise ValueError(f"{raw} already exists - pass overwrite=true to replace it")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    _read_full[str(target)] = target.stat().st_mtime
    verb = "Overwrote" if existed else "Created"
    return text_result(f"{verb} {raw} - {len(data)} bytes")


TOOL_SCHEMAS = TOOL_SCHEMAS + [
    {
        "name": "upload_file",
        "description": (
            "Save a binary file - a photo, a PDF, any bytes - into the workspace from base64. "
            "write_file writes text only, so this is how an image gets into a folder a page "
            "can point at. Up to 8 MB. Pass overwrite=true to replace an existing file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the workspace root, e.g. site/images/hives.jpg."},
                "content_base64": {"type": "string", "description": "The file's bytes, base64 encoded. A data: URL is accepted too."},
                "overwrite": {"type": "boolean", "description": "Replace an existing file at this path."},
            },
            "required": ["path", "content_base64"],
        },
        "annotations": {"readOnlyHint": False},
    },
]

_DISPATCH["upload_file"] = upload_file


import shlex as _shlex
import signal as _signal
import subprocess as _subprocess
import time as _time

MAX_COMMAND_OUTPUT = 30_000
CMD_PREVIEW_HEAD = 20_000
CMD_PREVIEW_TAIL = 8_000
# cwd persists between calls within one session, not across sessions.
_CMD = _SessionMap("cmd")
SESSION_GAP = int(os.environ.get("WORKSPACE_SESSION_GAP", "600"))


def _output_dir() -> Path:
    d = workspace_root() / ".vokrix" / "cmd-output"
    d.mkdir(parents=True, exist_ok=True)
    return d


def run_command(args):
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command is required")
    root = workspace_root()
    timeout = int(args.get("timeout") or 120)
    timeout = max(1, min(timeout, 600))
    cap = 0 if _CONTAINER else int(os.environ.get("WORKSPACE_MAX_COMMANDS", "0"))  # 0 = no cap
    now = _time.time()
    if now - _CMD.get("at", 0.0) > SESSION_GAP:
        _CMD["count"] = 0
    if cap and _CMD["count"] >= cap:
        raise ValueError(
            f"command limit reached for this session ({cap}) - ask the customer before running more"
        )
    cwd = Path(_CMD["cwd"]) if _CMD["cwd"] else root
    try:
        cwd.relative_to(root)
    except ValueError:
        cwd = root
    if not cwd.is_dir():
        cwd = root
    outdir = _output_dir()
    pwd_file = outdir / f".pwd-{os.getpid()}"
    script = (
        f"cd {_shlex.quote(str(cwd))} || exit 97\n"
        f"{command}\n"
        "__vx_rc=$?\n"
        f"pwd > {_shlex.quote(str(pwd_file))} 2>/dev/null || true\n"
        "exit $__vx_rc\n"
    )
    _CMD["count"] += 1
    _CMD["at"] = now
    proc = _subprocess.Popen(
        ["/bin/bash", "-c", script],
        stdin=_subprocess.DEVNULL, stdout=_subprocess.PIPE, stderr=_subprocess.STDOUT,
        text=True, errors="replace", start_new_session=True,
    )
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout)
        rc = proc.returncode
    except _subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), _signal.SIGKILL)
        except OSError:
            proc.kill()
        out, _ = proc.communicate()
        rc = proc.returncode if proc.returncode is not None else -9
        timed_out = True
    out = (out or "").replace("\r\n", "\n")

    moved = ""
    try:
        new = Path(os.path.realpath(pwd_file.read_text().strip().splitlines()[-1]))
    except Exception:
        new = cwd
    try:
        new.relative_to(root)
        if new.is_dir():
            _CMD["cwd"] = str(new)
            if new != cwd:
                moved = f"\n[working directory is now {new.relative_to(root).as_posix() or '.'}]"
    except ValueError:
        _CMD["cwd"] = str(root)
        moved = "\n[the command moved to a directory outside the workspace - reset to the workspace root]"
    try:
        pwd_file.unlink()
    except OSError:
        pass

    cwd_note = ""
    try:
        _rel = Path(_CMD["cwd"]).relative_to(root).as_posix()
        if _rel not in ("", "."):
            cwd_note = f"\n[cwd: {_rel} - workspace root is {root}; run cd {root} to get back]"
    except ValueError:
        pass

    notes = f"{cwd_note}\n[exit code {rc}]"
    if timed_out:
        notes += f"\n[timed out after {timeout}s - process killed]"
    if len(out) > MAX_COMMAND_OUTPUT:
        _tag = re.sub(r"[^A-Za-z0-9_-]", "_", _sid() or "default")[:40]
        save = outdir / f"command-{_tag}-{_CMD['count']}.txt"
        save.write_text(out)
        head, tail = out[:CMD_PREVIEW_HEAD], out[-CMD_PREVIEW_TAIL:]
        omitted = len(out) - len(head) - len(tail)
        rel = save.relative_to(root).as_posix()
        body = (f"{head}\n\n... [{omitted} chars omitted] ...\n\n{tail}"
                f"\n\n[output was {len(out)} chars - full output saved to {rel}; read it with read_file]")
    else:
        body = out.rstrip("\n")
    return text_result((body + moved + notes).strip("\n"))


_CONTAINER = (os.environ.get("WORKSPACE_CONTAINER") or "").strip() == "1"
_WHERE = (
    "This is the assistant's own hosted workspace container. Your workspace root is your own "
    "folder, private to this assistant - every path you pass is resolved inside it, and an "
    "absolute path elsewhere in the container is refused. Another assistant cannot see or "
    "change your files. pip install and absolute paths under your own root are fine; nothing "
    "outside the container is kept."
    if _CONTAINER else
    "This is a normal shell on the customer's machine and is not fenced: stay inside "
    "the workspace folder."
)

TOOL_SCHEMAS = TOOL_SCHEMAS + [
    {
        "name": "run_command",
        "description": (
            "Run a shell command in the workspace. stdout and stderr come back together with "
            "the exit code. The working directory persists between calls, and every result "
            "ends with [cwd: <dir> - workspace root is <path>] when it is not at the root - "
            "read that line instead of assuming you are at the root. " + _WHERE + " "
            "Long output is truncated and saved to a file you can read with read_file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The shell command to run."},
                "timeout": {"type": "integer", "description": "Seconds before the command is killed (default 120, max 600)."},
                "description": {"type": "string", "description": "Short description of what the command does."},
            },
            "required": ["command"],
        },
        "annotations": {"readOnlyHint": False},
    },
]

_DISPATCH["run_command"] = run_command
