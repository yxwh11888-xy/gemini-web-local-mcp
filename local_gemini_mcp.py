#!/usr/bin/env python3
"""
Local Multi-Workspace MCP Server for Gemini Web Custom Apps (Zero Dependencies).

Supports Windows & macOS with Python 3.9+ standard library only.

Included Tools (12 total, with standard MCP safety annotations):
  [Read-Only]
  - list_workspaces      : List mounted local project folders (hot-reloaded from workspaces.json)
  - list_files           : List files and directories
  - search_text          : Search text/keywords across files in a workspace
  - read_file            : Read UTF-8 text file (with optional line range)

  [Create & Edit]
  - create_directory     : Create a folder (including nested folders)
  - write_file           : Create or overwrite a text/code file
  - replace_in_file      : Targeted exact substring replacement
  - move_or_rename       : Move or rename a file/folder inside a workspace
  - write_binary_file    : Save Base64-encoded binary content (e.g., images) into a workspace

  [High-Privilege — marked destructiveHint/openWorldHint so Gemini prompts user approval]
  - delete_path          : Delete a file or folder inside a workspace
  - download_url_to_file : Download a file/image from a public HTTP(S) URL into a workspace
  - run_command          : Run a terminal command (Python/Node/Git/pip/winget/brew, etc.)

Pass --safe-mode to disable delete_path, download_url_to_file, and run_command.

Usage:
  python local_gemini_mcp.py --config workspaces.json --port 8787
  cloudflared tunnel --url http://127.0.0.1:8787
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import html
import json
import os
import secrets
import shutil
import subprocess
import time
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "local-gemini-workspace-mcp", "version": "1.0.0"}

# Directories skipped during directory listing and text search (safe for whole-drive mounts like D:\)
SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "$RECYCLE.BIN",
    "System Volume Information",
    "Recovery",
    ".Spotlight-V100",
    ".Trashes",
    ".fseventsd",
}

# Blocked sensitive filenames/patterns (case-insensitive)
BLOCKED_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "credentials.json",
    "client_secret*.json",
    "secrets.json",
    "workspaces.json",
    "local_gemini_mcp.py",
)

# In-memory OAuth & rate-limit state (resets cleanly when script restarts)
REGISTERED_CLIENTS: dict[str, dict[str, Any]] = {}
AUTH_CODES: dict[str, dict[str, Any]] = {}
ACCESS_TOKENS: dict[str, dict[str, Any]] = {}
REFRESH_TOKENS: dict[str, dict[str, Any]] = {}
PIN_FAIL_STATE: dict[str, Any] = {"failures": 0, "locked_until": 0.0}

CONFIG: dict[str, Any] = {
    "workspaces": {},                  # dict[str, Path]
    "config_file": None,               # Optional[Path] for hot-reloading workspaces.json
    "pin": "",
    "public_url": "",
    "safe_mode": False,                # If True, disables delete_path, download_url_to_file, run_command
    "max_text_bytes": 4 * 1024 * 1024,         # 4 MB for text/base64 write
    "max_download_bytes": 200 * 1024 * 1024,   # 200 MB for URL download
}


def load_workspaces() -> dict[str, Path]:
    """Return active workspace mapping, hot-reloading workspaces.json if configured."""
    result: dict[str, Path] = dict(CONFIG["workspaces"])
    cfg_path: Path | None = CONFIG["config_file"]
    if cfg_path and cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                loaded: dict[str, Path] = {}
                for alias, p_str in raw.items():
                    if isinstance(alias, str) and isinstance(p_str, str) and alias.strip():
                        p = Path(p_str).expanduser().resolve()
                        loaded[alias.strip()] = p
                if loaded:
                    result = loaded
        except Exception as exc:
            print(f"[WARN] Failed to reload {cfg_path}: {exc}", flush=True)
    return result


def get_base_url(handler: BaseHTTPRequestHandler) -> str:
    if CONFIG["public_url"]:
        return CONFIG["public_url"].rstrip("/")
    proto = handler.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()
    host = (
        handler.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        or handler.headers.get("Host", "").strip()
        or f"127.0.0.1:{handler.server.server_port}"
    )
    if not proto:
        proto = "https" if not host.startswith(("127.0.0.1", "localhost")) else "http"
    return f"{proto}://{host}".rstrip("/")


def is_sensitive_path(target: Path) -> bool:
    name_lower = target.name.lower()
    for pat in BLOCKED_PATTERNS:
        if fnmatch.fnmatch(name_lower, pat.lower()):
            return True
    parts_lower = {p.lower() for p in target.parts}
    if ".ssh" in parts_lower or ".aws" in parts_lower:
        return True
    return False


def resolve_workspace(workspace_alias: str | None) -> tuple[str, Path]:
    workspaces = load_workspaces()
    if not workspaces:
        raise RuntimeError("No workspaces configured.")
    if workspace_alias and workspace_alias.strip():
        key = workspace_alias.strip()
        if key not in workspaces:
            available = ", ".join(sorted(workspaces.keys()))
            raise KeyError(
                f"Workspace '{key}' not found. Available workspaces: {available}"
            )
        return key, workspaces[key]
    if "default" in workspaces:
        return "default", workspaces["default"]
    if len(workspaces) == 1:
        only_key = next(iter(workspaces))
        return only_key, workspaces[only_key]
    available = ", ".join(sorted(workspaces.keys()))
    raise KeyError(
        f"Multiple workspaces are mounted ({available}). "
        "Please specify the 'workspace' parameter or call list_workspaces first."
    )


def safe_resolve(workspace_alias: str | None, rel_path: str) -> tuple[str, Path, Path]:
    """Resolve rel_path strictly inside the chosen workspace root."""
    alias, root = resolve_workspace(workspace_alias)
    root = root.resolve()
    cleaned = (rel_path or "").strip().lstrip("/\\")
    target = (root / cleaned).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise PermissionError(
            f"Access denied: path '{rel_path}' escapes workspace '{alias}' ({root})."
        ) from exc
    if cleaned and is_sensitive_path(target):
        raise PermissionError(
            f"Access denied: '{target.name}' is protected by the sensitive-file blocklist."
        )
    return alias, root, target


def get_tools_schema() -> list[dict[str, Any]]:
    ws_prop = {
        "type": "string",
        "description": (
            "Workspace alias name (call list_workspaces to see mounted folders). "
            "Optional if only one workspace or 'default' is configured."
        ),
    }
    tools: list[dict[str, Any]] = [
        {
            "name": "list_workspaces",
            "description": "List all mounted local project folder aliases and their status.",
            "annotations": {
                "title": "列出已挂载项目目录",
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "list_files",
            "description": "List files and directories inside an authorized local workspace.",
            "annotations": {
                "title": "浏览文件夹",
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": ws_prop,
                    "path": {
                        "type": "string",
                        "description": "Relative subdirectory path (empty for workspace root).",
                        "default": "",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "Maximum recursion depth (1-5, default 2).",
                        "default": 2,
                    },
                },
            },
        },
        {
            "name": "search_text",
            "description": "Search for a keyword across text/code files inside an authorized local workspace.",
            "annotations": {
                "title": "搜索文件内容",
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": ws_prop,
                    "query": {"type": "string", "description": "Text substring to search for."},
                    "path": {"type": "string", "description": "Optional relative subdirectory.", "default": ""},
                    "case_sensitive": {"type": "boolean", "default": False},
                },
                "required": ["query"],
            },
        },
        {
            "name": "read_file",
            "description": "Read UTF-8 text content from a file inside an authorized local workspace.",
            "annotations": {
                "title": "读取文件",
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": ws_prop,
                    "path": {"type": "string", "description": "Relative path to the file."},
                    "start_line": {"type": "integer", "description": "Optional 1-indexed start line."},
                    "end_line": {"type": "integer", "description": "Optional 1-indexed inclusive end line."},
                },
                "required": ["path"],
            },
        },
        {
            "name": "create_directory",
            "description": "Create a new folder (including nested parent folders) inside an authorized local workspace.",
            "annotations": {
                "title": "创建文件夹",
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": ws_prop,
                    "path": {"type": "string", "description": "Relative folder path to create."},
                },
                "required": ["path"],
            },
        },
        {
            "name": "write_file",
            "description": "Create or overwrite a UTF-8 text/code file inside an authorized local workspace.",
            "annotations": {
                "title": "创建或写入文件",
                "readOnlyHint": False,
                "destructiveHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": ws_prop,
                    "path": {"type": "string", "description": "Relative path to write."},
                    "content": {"type": "string", "description": "Full UTF-8 text content to write."},
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "replace_in_file",
            "description": "Replace an exact substring inside an existing file in an authorized local workspace.",
            "annotations": {
                "title": "局部修改文件",
                "readOnlyHint": False,
                "destructiveHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": ws_prop,
                    "path": {"type": "string", "description": "Relative path to the file."},
                    "old_text": {"type": "string", "description": "Exact existing text to replace."},
                    "new_text": {"type": "string", "description": "Replacement text."},
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace all occurrences if true (default false).",
                        "default": False,
                    },
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
        {
            "name": "move_or_rename",
            "description": "Move or rename a file or folder within the same authorized local workspace.",
            "annotations": {
                "title": "移动或重命名",
                "readOnlyHint": False,
                "destructiveHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": ws_prop,
                    "source_path": {"type": "string", "description": "Current relative path."},
                    "dest_path": {"type": "string", "description": "New relative path."},
                },
                "required": ["source_path", "dest_path"],
            },
        },
        {
            "name": "write_binary_file",
            "description": "Save Base64-encoded binary data (such as an image or asset) into an authorized local workspace.",
            "annotations": {
                "title": "保存二进制/图片文件",
                "readOnlyHint": False,
                "destructiveHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": ws_prop,
                    "path": {"type": "string", "description": "Relative destination path (e.g., images/logo.png)."},
                    "base64_content": {"type": "string", "description": "Base64-encoded file bytes."},
                },
                "required": ["path", "base64_content"],
            },
        },
    ]

    if not CONFIG["safe_mode"]:
        tools.extend(
            [
                {
                    "name": "delete_path",
                    "description": (
                        "Delete a file or folder inside an authorized local workspace. "
                        "High-risk destructive action: always verify with the user before deleting."
                    ),
                    "annotations": {
                        "title": "删除文件或文件夹（高风险）",
                        "readOnlyHint": False,
                        "destructiveHint": True,
                        "openWorldHint": False,
                    },
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "workspace": ws_prop,
                            "path": {"type": "string", "description": "Relative path to delete."},
                            "recursive": {
                                "type": "boolean",
                                "description": "Set true to delete a non-empty folder (default false).",
                                "default": False,
                            },
                        },
                        "required": ["path"],
                    },
                },
                {
                    "name": "download_url_to_file",
                    "description": (
                        "Download a file or image from a public HTTP/HTTPS URL directly into an authorized local workspace. "
                        "Requires user confirmation."
                    ),
                    "annotations": {
                        "title": "从链接下载文件到本地（需确认）",
                        "readOnlyHint": False,
                        "destructiveHint": False,
                        "openWorldHint": True,
                    },
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "workspace": ws_prop,
                            "url": {"type": "string", "description": "Public http:// or https:// URL to download."},
                            "dest_path": {"type": "string", "description": "Relative destination file path (e.g., assets/pic.png)."},
                        },
                        "required": ["url", "dest_path"],
                    },
                },
                {
                    "name": "run_command",
                    "description": (
                        "Run a shell command (Python, Node, Git, pip, winget, brew, etc.) inside an authorized workspace directory. "
                        "High-risk action: always explain the exact command and obtain user confirmation before running."
                    ),
                    "annotations": {
                        "title": "执行本地终端命令（高风险）",
                        "readOnlyHint": False,
                        "destructiveHint": True,
                        "openWorldHint": True,
                    },
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "workspace": ws_prop,
                            "command": {"type": "string", "description": "Shell command to execute."},
                            "timeout_seconds": {
                                "type": "integer",
                                "description": "Timeout in seconds (max 300, default 60).",
                                "default": 60,
                            },
                        },
                        "required": ["command"],
                    },
                },
            ]
        )
    return tools


def execute_tool(name: str, args: dict[str, Any]) -> tuple[str, bool]:
    """Execute a local workspace tool. Returns (text_output, is_error)."""
    ws_alias = args.get("workspace")
    try:
        if name == "list_workspaces":
            workspaces = load_workspaces()
            lines = []
            for alias, path in sorted(workspaces.items()):
                status = "ready" if path.exists() else "missing"
                lines.append(f"- {alias}: {path} ({status})")
            return "\n".join(lines) if lines else "(no workspaces configured)", False

        if name == "list_files":
            rel = str(args.get("path", "") or "")
            depth = max(1, min(int(args.get("max_depth", 2) or 2), 5))
            alias, root, base = safe_resolve(ws_alias, rel)
            if not base.exists():
                return f"[{alias}] Directory not found: {rel or '.'}", True
            if not base.is_dir():
                return f"[{alias}] Not a directory: {rel}", True
            lines: list[str] = [f"Workspace: {alias}"]
            base_depth = len(base.parts)
            for current, dirs, files in os.walk(base):
                cur_path = Path(current)
                cur_depth = len(cur_path.parts) - base_depth
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                if cur_depth >= depth:
                    dirs[:] = []
                for d in dirs:
                    p = (cur_path / d).relative_to(root).as_posix()
                    lines.append(f"[DIR]  {p}/")
                for f in sorted(files):
                    fp = cur_path / f
                    if is_sensitive_path(fp):
                        continue
                    try:
                        size = fp.stat().st_size
                    except OSError:
                        continue
                    p = fp.relative_to(root).as_posix()
                    lines.append(f"[FILE] {p} ({size} bytes)")
                if len(lines) >= 500:
                    lines.append("... (truncated at 500 entries)")
                    break
            return "\n".join(lines), False

        if name == "search_text":
            query = str(args["query"])
            rel = str(args.get("path", "") or "")
            case_sensitive = bool(args.get("case_sensitive", False))
            alias, root, base = safe_resolve(ws_alias, rel)
            if not base.exists() or not base.is_dir():
                return f"[{alias}] Directory not found: {rel or '.'}", True
            needle = query if case_sensitive else query.lower()
            matches: list[str] = []
            for current, dirs, files in os.walk(base):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for f in sorted(files):
                    fp = Path(current) / f
                    if is_sensitive_path(fp):
                        continue
                    try:
                        if fp.stat().st_size > 1024 * 1024:
                            continue
                        content = fp.read_text(encoding="utf-8", errors="ignore")
                    except Exception:
                        continue
                    for idx, line in enumerate(content.splitlines(), 1):
                        hay = line if case_sensitive else line.lower()
                        if needle in hay:
                            rel_p = fp.relative_to(root).as_posix()
                            matches.append(f"{rel_p}:{idx}: {line.strip()[:200]}")
                            if len(matches) >= 100:
                                matches.append("... (truncated at 100 matches)")
                                return "\n".join(matches), False
            return "\n".join(matches) if matches else f"[{alias}] No matches for '{query}'.", False

        if name == "read_file":
            rel = str(args["path"])
            alias, _, target = safe_resolve(ws_alias, rel)
            if not target.exists() or not target.is_file():
                return f"[{alias}] File not found: {rel}", True
            if target.stat().st_size > CONFIG["max_text_bytes"]:
                return f"[{alias}] File exceeds size limit ({CONFIG['max_text_bytes']} bytes).", True
            text = target.read_text(encoding="utf-8", errors="replace")
            start = args.get("start_line")
            end = args.get("end_line")
            if start is not None or end is not None:
                all_lines = text.splitlines()
                s_idx = max(1, int(start or 1)) - 1
                e_idx = min(len(all_lines), int(end or len(all_lines)))
                numbered = [f"{i + 1}: {all_lines[i]}" for i in range(s_idx, e_idx)]
                return "\n".join(numbered), False
            return text, False

        if name == "create_directory":
            rel = str(args["path"])
            alias, root, target = safe_resolve(ws_alias, rel)
            target.mkdir(parents=True, exist_ok=True)
            return f"[{alias}] Created directory: {target.relative_to(root).as_posix()}/", False

        if name == "write_file":
            rel = str(args["path"])
            content = str(args["content"])
            encoded = content.encode("utf-8")
            if len(encoded) > CONFIG["max_text_bytes"]:
                return f"Content exceeds size limit ({CONFIG['max_text_bytes']} bytes).", True
            alias, root, target = safe_resolve(ws_alias, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)
            return f"[{alias}] Wrote {len(encoded)} bytes to {target.relative_to(root).as_posix()}", False

        if name == "replace_in_file":
            rel = str(args["path"])
            old_text = str(args["old_text"])
            new_text = str(args["new_text"])
            replace_all = bool(args.get("replace_all", False))
            alias, _, target = safe_resolve(ws_alias, rel)
            if not target.exists() or not target.is_file():
                return f"[{alias}] File not found: {rel}", True
            original = target.read_text(encoding="utf-8")
            count = original.count(old_text)
            if count == 0:
                return f"[{alias}] old_text not found in {rel}.", True
            if count > 1 and not replace_all:
                return (
                    f"[{alias}] old_text matched {count} times in {rel}. "
                    "Provide more context or set replace_all=true.",
                    True,
                )
            updated = (
                original.replace(old_text, new_text)
                if replace_all
                else original.replace(old_text, new_text, 1)
            )
            target.write_text(updated, encoding="utf-8")
            return f"[{alias}] Replaced {count if replace_all else 1} occurrence(s) in {rel}.", False

        if name == "move_or_rename":
            src_rel = str(args["source_path"])
            dst_rel = str(args["dest_path"])
            alias, root, src = safe_resolve(ws_alias, src_rel)
            _, _, dst = safe_resolve(ws_alias, dst_rel)
            if not src.exists():
                return f"[{alias}] Source not found: {src_rel}", True
            if src == root:
                return f"[{alias}] Cannot move workspace root.", True
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            return f"[{alias}] Moved {src_rel} -> {dst.relative_to(root).as_posix()}", False

        if name == "write_binary_file":
            rel = str(args["path"])
            b64 = str(args["base64_content"]).strip()
            if "," in b64 and b64.startswith("data:"):
                b64 = b64.split(",", 1)[1]
            data = base64.b64decode(b64)
            if len(data) > CONFIG["max_text_bytes"] * 4:
                return f"Binary content exceeds size limit ({CONFIG['max_text_bytes'] * 4} bytes).", True
            alias, root, target = safe_resolve(ws_alias, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            return f"[{alias}] Saved {len(data)} bytes to {target.relative_to(root).as_posix()}", False

        if name == "delete_path":
            if CONFIG["safe_mode"]:
                return "delete_path is disabled in --safe-mode.", True
            rel = str(args["path"])
            recursive = bool(args.get("recursive", False))
            alias, root, target = safe_resolve(ws_alias, rel)
            if target == root:
                return f"[{alias}] Refusing to delete workspace root directory.", True
            if not target.exists():
                return f"[{alias}] Path not found: {rel}", True
            if target.is_dir():
                if recursive:
                    shutil.rmtree(target)
                else:
                    target.rmdir()
                return f"[{alias}] Deleted directory: {rel}", False
            target.unlink()
            return f"[{alias}] Deleted file: {rel}", False

        if name == "download_url_to_file":
            if CONFIG["safe_mode"]:
                return "download_url_to_file is disabled in --safe-mode.", True
            url = str(args["url"]).strip()
            dest_rel = str(args["dest_path"])
            parsed_u = urlparse(url)
            if parsed_u.scheme not in ("http", "https"):
                return "Only http:// and https:// URLs are allowed.", True
            alias, root, target = safe_resolve(ws_alias, dest_rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            req = urllib.request.Request(
                url, headers={"User-Agent": "LocalGeminiMCP"}
            )
            total = 0
            limit = CONFIG["max_download_bytes"]
            with urllib.request.urlopen(req, timeout=60) as resp, target.open("wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        out.close()
                        target.unlink(missing_ok=True)
                        return f"Download exceeded {limit} bytes limit and was aborted.", True
                    out.write(chunk)
            return f"[{alias}] Downloaded {total} bytes from {url} -> {target.relative_to(root).as_posix()}", False

        if name == "run_command":
            if CONFIG["safe_mode"]:
                return "run_command is disabled in --safe-mode.", True
            alias, root = resolve_workspace(ws_alias)
            cmd = str(args["command"])
            timeout = max(1, min(int(args.get("timeout_seconds", 60) or 60), 300))
            print(f"  [EXEC] [{alias}] {cmd}", flush=True)
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            output = (
                f"[{alias}] exit_code: {proc.returncode}\n"
                f"--- stdout ---\n{proc.stdout[:16000]}\n"
                f"--- stderr ---\n{proc.stderr[:6000]}"
            )
            return output, proc.returncode != 0

        return f"Unknown tool: {name}", True
    except Exception as exc:
        return f"Tool error: {exc}", True


def verify_pkce_s256(verifier: str, challenge: str) -> bool:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return secrets.compare_digest(computed, challenge)


class MCPHandler(BaseHTTPRequestHandler):
    server_version = "LocalGeminiMCP"

    def log_message(self, fmt: str, *args: Any) -> None:
        ts = time.strftime("%H:%M:%S")
        print(f"[{ts}] {self.command} {self.path} -> " + (fmt % args), flush=True)

    def _send_cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
        )

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(
        self,
        status: int,
        content: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length > 0 else b""

    def _check_bearer(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        token = auth[len("Bearer ") :].strip()
        info = ACCESS_TOKENS.get(token)
        if not info:
            return False
        if info["expires_at"] < time.time():
            ACCESS_TOKENS.pop(token, None)
            return False
        return True

    def _send_unauthorized(self, head_only: bool = False) -> None:
        base = get_base_url(self)
        www_auth = (
            f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
        )
        if head_only:
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self._send_cors()
            self.send_header("WWW-Authenticate", www_auth)
            self.end_headers()
            return
        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"error": "unauthorized", "message": "Valid OAuth Bearer token required."},
            extra_headers={"WWW-Authenticate": www_auth},
        )

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors()
        self.end_headers()

    def do_HEAD(self) -> None:
        path = urlparse(self.path).path
        if path == "/mcp":
            if not self._check_bearer():
                self._send_unauthorized(head_only=True)
                return
            self.send_response(HTTPStatus.OK)
            self._send_cors()
            self.end_headers()
            return
        self.send_response(HTTPStatus.OK)
        self._send_cors()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        base = get_base_url(self)

        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            self._send_json(
                HTTPStatus.OK,
                {
                    "resource": f"{base}/mcp",
                    "authorization_servers": [base],
                    "bearer_methods_supported": ["header"],
                    "scopes_supported": ["mcp:tools", "ACCESS_VIEW_MANAGE_MCP_CONTENT"],
                },
            )
            return

        if path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
        ):
            self._send_json(
                HTTPStatus.OK,
                {
                    "issuer": base,
                    "authorization_endpoint": f"{base}/authorize",
                    "token_endpoint": f"{base}/token",
                    "registration_endpoint": f"{base}/register",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": [
                        "none",
                        "client_secret_post",
                        "client_secret_basic",
                    ],
                    "scopes_supported": ["mcp:tools", "ACCESS_VIEW_MANAGE_MCP_CONTENT"],
                },
            )
            return

        if path == "/authorize":
            qs = parse_qs(parsed.query)
            self._render_authorize_form(qs, error_msg="")
            return

        if path == "/mcp":
            if not self._check_bearer():
                self._send_unauthorized()
                return
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self._send_cors()
            self.send_header("Allow", "POST, DELETE, OPTIONS")
            self.end_headers()
            return

        if path == "/":
            ws = load_workspaces()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "server": SERVER_INFO,
                    "mcp_endpoint": f"{base}/mcp",
                    "workspaces": list(sorted(ws.keys())),
                    "safe_mode": CONFIG["safe_mode"],
                },
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def _render_authorize_form(
        self, qs: dict[str, list[str]], error_msg: str, status: int = HTTPStatus.OK
    ) -> None:
        fields = {
            "client_id": qs.get("client_id", [""])[0],
            "redirect_uri": qs.get("redirect_uri", [""])[0],
            "state": qs.get("state", [""])[0],
            "code_challenge": qs.get("code_challenge", [""])[0],
            "code_challenge_method": qs.get("code_challenge_method", ["S256"])[0],
            "scope": qs.get("scope", ["mcp:tools"])[0],
            "resource": qs.get("resource", [""])[0],
        }
        hidden = "\n".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
            for k, v in fields.items()
        )
        err_html = (
            f'<p style="color:#b91c1c;font-weight:600;">{html.escape(error_msg)}</p>'
            if error_msg
            else ""
        )
        ws_items = "".join(
            f"<li><code>{html.escape(k)}</code> → <code>{html.escape(str(v))}</code></li>"
            for k, v in sorted(load_workspaces().items())
        )
        mode_note = (
            "安全模式（仅读写，禁用删除/下载/终端命令）"
            if CONFIG["safe_mode"]
            else "全功能模式（含读写、建文件夹、删除、下载、执行终端命令）"
        )
        page = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>授权 Gemini 访问本地工作目录</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 540px; margin: 50px auto; padding: 24px; background: #f8fafc; color: #0f172a; }}
    .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 24px; box-shadow: 0 2px 8px rgba(0,0,0,.05); }}
    input[type=password] {{ width: 100%; box-sizing: border-box; padding: 10px 12px; font-size: 16px; border: 1px solid #cbd5e1; border-radius: 8px; margin: 12px 0; }}
    button {{ width: 100%; padding: 10px 16px; font-size: 15px; font-weight: 600; color: #fff; background: #2563eb; border: 0; border-radius: 8px; cursor: pointer; }}
    code {{ background: #f1f5f9; padding: 2px 6px; border-radius: 4px; word-break: break-all; }}
    ul {{ padding-left: 20px; font-size: 14px; line-height: 1.7; }}
  </style>
</head>
<body>
  <div class="card">
    <h2>授权 Gemini 访问本地项目目录</h2>
    <p>权限模式：<b>{html.escape(mode_note)}</b></p>
    <p>当前挂载的授权目录（其余目录不可访问）：</p>
    <ul>{ws_items}</ul>
    <p>请输入本地终端启动时显示的 <b>PIN 授权码</b>：</p>
    {err_html}
    <form method="POST" action="/authorize">
      {hidden}
      <input type="password" name="pin" placeholder="输入终端中的 6 位 PIN 码" autofocus required>
      <button type="submit">确认授权</button>
    </form>
  </div>
</body>
</html>"""
        self._send_html(status, page)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/register":
            raw = self._read_body()
            data = json.loads(raw.decode("utf-8") or "{}")
            client_id = "gemini_" + secrets.token_urlsafe(12)
            auth_method = data.get("token_endpoint_auth_method", "none")
            record: dict[str, Any] = {
                "client_id": client_id,
                "client_id_issued_at": int(time.time()),
                "redirect_uris": data.get("redirect_uris", []),
                "grant_types": data.get("grant_types", ["authorization_code", "refresh_token"]),
                "response_types": data.get("response_types", ["code"]),
                "token_endpoint_auth_method": auth_method,
            }
            if data.get("client_name"):
                record["client_name"] = data["client_name"]
            if auth_method != "none":
                record["client_secret"] = secrets.token_urlsafe(24)
                record["client_secret_expires_at"] = 0
            REGISTERED_CLIENTS[client_id] = record
            print(f"  [OAUTH] Dynamic client registered: {client_id} (auth={auth_method})", flush=True)
            self._send_json(HTTPStatus.CREATED, record)
            return

        if path == "/authorize":
            raw = self._read_body().decode("utf-8")
            form = parse_qs(raw)
            now = time.time()
            if PIN_FAIL_STATE["locked_until"] > now:
                wait_sec = int(PIN_FAIL_STATE["locked_until"] - now)
                self._render_authorize_form(
                    form,
                    error_msg=f"连续输错次数过多，已锁定 {wait_sec} 秒后再试。",
                    status=HTTPStatus.TOO_MANY_REQUESTS,
                )
                return

            pin = form.get("pin", [""])[0].strip()
            if not secrets.compare_digest(pin, CONFIG["pin"]):
                PIN_FAIL_STATE["failures"] += 1
                if PIN_FAIL_STATE["failures"] >= 5:
                    PIN_FAIL_STATE["locked_until"] = now + 300
                    PIN_FAIL_STATE["failures"] = 0
                    self._render_authorize_form(
                        form,
                        error_msg="连续输错 5 次，已安全锁定 5 分钟。",
                        status=HTTPStatus.TOO_MANY_REQUESTS,
                    )
                else:
                    left = 5 - PIN_FAIL_STATE["failures"]
                    self._render_authorize_form(
                        form,
                        error_msg=f"PIN 码不正确，还剩 {left} 次机会。",
                        status=HTTPStatus.UNAUTHORIZED,
                    )
                return

            PIN_FAIL_STATE["failures"] = 0
            redirect_uri = form.get("redirect_uri", [""])[0]
            if not redirect_uri:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "missing_redirect_uri"})
                return
            req_scope = form.get("scope", ["mcp:tools"])[0] or "mcp:tools"
            code = secrets.token_urlsafe(24)
            AUTH_CODES[code] = {
                "client_id": form.get("client_id", [""])[0],
                "redirect_uri": redirect_uri,
                "code_challenge": form.get("code_challenge", [""])[0],
                "code_challenge_method": form.get("code_challenge_method", ["S256"])[0],
                "scope": req_scope,
                "expires_at": time.time() + 300,
            }
            params = {"code": code}
            state = form.get("state", [""])[0]
            if state:
                params["state"] = state
            sep = "&" if "?" in redirect_uri else "?"
            location = f"{redirect_uri}{sep}{urlencode(params)}"
            print(f"  [OAUTH] PIN verified -> redirecting to callback ({redirect_uri[:60]}...)", flush=True)

            safe_loc_attr = html.escape(location, quote=True)
            safe_loc_js = json.dumps(location)
            redirect_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta http-equiv="refresh" content="0;url={safe_loc_attr}">
  <title>正在返回 Gemini 完成授权...</title>
</head>
<body style="font-family:system-ui,sans-serif;text-align:center;margin-top:80px;color:#0f172a;">
  <p>授权成功，正在自动跳回 Gemini...</p>
  <p><a href="{safe_loc_attr}">如果页面未自动跳转，请点这里继续</a></p>
  <script>window.location.replace({safe_loc_js});</script>
</body>
</html>"""
            self._send_html(HTTPStatus.OK, redirect_html)
            return

        if path == "/token":
            raw = self._read_body().decode("utf-8")
            ctype = self.headers.get("Content-Type", "")
            if "application/json" in ctype:
                body = json.loads(raw or "{}")
                get_val = lambda k: str(body.get(k, "") or "")
            else:
                form = parse_qs(raw)
                get_val = lambda k: form.get(k, [""])[0]

            grant_type = get_val("grant_type")
            no_store = {"Cache-Control": "no-store", "Pragma": "no-cache"}
            if grant_type == "authorization_code":
                code = get_val("code")
                verifier = get_val("code_verifier")
                info = AUTH_CODES.pop(code, None)
                if not info or info["expires_at"] < time.time():
                    print("  [OAUTH] /token failed: invalid or expired code", flush=True)
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_grant"}, extra_headers=no_store)
                    return
                if info["code_challenge"]:
                    if not verifier or not verify_pkce_s256(verifier, info["code_challenge"]):
                        print("  [OAUTH] /token failed: PKCE S256 mismatch", flush=True)
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "invalid_grant", "error_description": "PKCE check failed"},
                            extra_headers=no_store,
                        )
                        return
                scope = info.get("scope") or "mcp:tools"
                access_token = secrets.token_urlsafe(32)
                refresh_token = secrets.token_urlsafe(32)
                ACCESS_TOKENS[access_token] = {"expires_at": time.time() + 86400, "scope": scope}
                REFRESH_TOKENS[refresh_token] = {"expires_at": time.time() + 86400 * 30, "scope": scope}
                print(f"  [OAUTH] /token issued Bearer token (scope={scope})", flush=True)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "access_token": access_token,
                        "token_type": "Bearer",
                        "expires_in": 86400,
                        "refresh_token": refresh_token,
                        "scope": scope,
                    },
                    extra_headers=no_store,
                )
                return

            if grant_type == "refresh_token":
                rt = get_val("refresh_token")
                info = REFRESH_TOKENS.get(rt)
                if not info or info["expires_at"] < time.time():
                    print("  [OAUTH] /token refresh failed: invalid refresh_token", flush=True)
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_grant"}, extra_headers=no_store)
                    return
                scope = info.get("scope") or "mcp:tools"
                access_token = secrets.token_urlsafe(32)
                ACCESS_TOKENS[access_token] = {"expires_at": time.time() + 86400, "scope": scope}
                print("  [OAUTH] /token refreshed Bearer token", flush=True)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "access_token": access_token,
                        "token_type": "Bearer",
                        "expires_in": 86400,
                        "refresh_token": rt,
                        "scope": scope,
                    },
                    extra_headers=no_store,
                )
                return

            print(f"  [OAUTH] /token unsupported grant_type={grant_type}", flush=True)
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "unsupported_grant_type"}, extra_headers=no_store)
            return

        if path == "/mcp":
            if not self._check_bearer():
                self._send_unauthorized()
                return
            self._handle_mcp_rpc()
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_DELETE(self) -> None:
        if urlparse(self.path).path == "/mcp":
            self.send_response(HTTPStatus.OK)
            self._send_cors()
            self.end_headers()
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def _handle_mcp_rpc(self) -> None:
        raw = self._read_body()
        try:
            req = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            )
            return

        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params") or {}
        session_id = self.headers.get("Mcp-Session-Id") or secrets.token_hex(12)

        if req_id is None:
            self.send_response(HTTPStatus.ACCEPTED)
            self._send_cors()
            self.send_header("Mcp-Session-Id", session_id)
            self.end_headers()
            return

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
            print(f"  [MCP] initialize (protocolVersion={client_proto})", flush=True)
            result = {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            tools = get_tools_schema()
            print(f"  [MCP] tools/list -> {len(tools)} tools", flush=True)
            result = {"tools": tools}
        elif method == "tools/call":
            tool_name = str(params.get("name", ""))
            tool_args = params.get("arguments") or {}
            print(f"  [MCP] tools/call -> {tool_name}", flush=True)
            text, is_error = execute_tool(tool_name, tool_args)
            result = {
                "content": [{"type": "text", "text": text}],
                "isError": is_error,
            }
        else:
            self._send_json(
                HTTPStatus.OK,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                },
                extra_headers={"Mcp-Session-Id": session_id},
            )
            return

        self._send_json(
            HTTPStatus.OK,
            {"jsonrpc": "2.0", "id": req_id, "result": result},
            extra_headers={"Mcp-Session-Id": session_id},
        )


def parse_workspace_arg(raw: str) -> tuple[str, Path]:
    if "=" in raw:
        alias, path_str = raw.split("=", 1)
        alias = alias.strip()
        if alias:
            return alias, Path(path_str.strip()).expanduser().resolve()
    return "default", Path(raw.strip()).expanduser().resolve()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Local Multi-Workspace MCP Server for Gemini Web Custom Apps."
    )
    parser.add_argument(
        "--config",
        default="",
        help="Path to workspaces.json (supports hot-reloading multiple project folders or data drives)",
    )
    parser.add_argument(
        "--workspace",
        action="append",
        default=[],
        help="Mount a folder as 'alias=path' or 'path' (can be repeated)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    parser.add_argument(
        "--pin",
        default=os.environ.get("MCP_PIN", ""),
        help="Optional custom authorization PIN (auto-generated 6-digit PIN if omitted)",
    )
    parser.add_argument(
        "--public-url",
        default=os.environ.get("MCP_PUBLIC_URL", ""),
        help="Optional explicit public HTTPS base URL",
    )
    parser.add_argument(
        "--safe-mode",
        action="store_true",
        help="Disable high-risk tools (delete_path, download_url_to_file, run_command)",
    )
    args = parser.parse_args()

    if args.config:
        cfg_path = Path(args.config).expanduser().resolve()
        CONFIG["config_file"] = cfg_path
        if not cfg_path.exists():
            default_dir = (Path.cwd() / "gemini_workspace").resolve()
            if not default_dir.exists():
                default_dir.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({"default": str(default_dir)}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

    ws_map: dict[str, Path] = {}
    for item in args.workspace:
        alias, p = parse_workspace_arg(item)
        if not p.exists():
            p.mkdir(parents=True, exist_ok=True)
        ws_map[alias] = p

    if not ws_map and not CONFIG["config_file"]:
        default_dir = (Path.cwd() / "gemini_workspace").resolve()
        if not default_dir.exists():
            default_dir.mkdir(parents=True, exist_ok=True)
        ws_map["default"] = default_dir

    CONFIG["workspaces"] = ws_map
    CONFIG["pin"] = args.pin or f"{secrets.randbelow(900000) + 100000}"
    CONFIG["public_url"] = args.public_url
    CONFIG["safe_mode"] = bool(args.safe_mode)

    active_ws = load_workspaces()
    server = ThreadingHTTPServer((args.host, args.port), MCPHandler)
    print("=" * 68, flush=True)
    print("Local Gemini Multi-Workspace MCP Server 已启动", flush=True)
    print(f"  本地监听地址 : http://{args.host}:{args.port}/mcp", flush=True)
    if CONFIG["config_file"]:
        print(f"  配置文件热更 : {CONFIG['config_file']} (修改即生效，无需重启)", flush=True)
    print("  已挂载工作区 :", flush=True)
    for k, v in sorted(active_ws.items()):
        print(f"    - {k} -> {v}", flush=True)
    mode_str = "安全模式（仅读写，禁用删除/下载/终端）" if CONFIG["safe_mode"] else "全功能模式（12 个工具全开，高风险已标确认提示）"
    print(f"  当前权限模式 : {mode_str}", flush=True)
    print(f"  本次授权 PIN : {CONFIG['pin']}", flush=True)
    print("=" * 68, flush=True)
    print("按 Ctrl+C 停止服务。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
        server.server_close()


if __name__ == "__main__":
    main()