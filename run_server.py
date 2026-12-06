"""Zero-dependency local stdio MCP server for Antigravity <-> Official Codex.

Features:
- Pure local `codex app-server --stdio` bridge (zero reverse proxy, zero network libs).
- Named multi-session routing (`session_name` -> persistent `thread_id`) plus discovery
  of existing local Codex CLI/App threads via `codex_discover_threads`.
- Built-in Antigravity MCP App UI: Global Monitor Dashboard (5h/weekly quota, named
  sessions, call history) and Right-Pane Live Status Sidebar.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any

from bridge import CodexBridgeClient, __version__
from bridge.client import DEFAULT_SYNC_WAIT_SEC, MAX_SAFE_WAIT_SEC, _resolve_sync_wait, _validate_wait


SERVER_INFO = {"name": "local-codex-bridge", "version": __version__}
SIDEBAR_URI = "ui://local-codex/sidebar.html"
DASHBOARD_URI = "ui://local-codex/dashboard.html"
MIME_MCP_APP = "text/html;profile=mcp-app"
UI_DIR = Path(__file__).resolve().parent / "ui"
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
MAX_STRUCTURED_BYTES = 512 * 1024
MAX_CONCURRENT_WAITS = 6
PROGRESS_INTERVAL_SEC = 1.0
SYNC_WAIT_SCHEMA = {"type": "number", "minimum": 0, "maximum": MAX_SAFE_WAIT_SEC, "default": DEFAULT_SYNC_WAIT_SEC}

RESOURCES: list[dict[str, Any]] = [
    {
        "uri": SIDEBAR_URI,
        "name": "Codex 实时状态",
        "description": "右侧边栏：实时显示当前 Codex 任务进度、所属会话、步骤与改动文件。",
        "mimeType": MIME_MCP_APP,
        "_meta": {"ui": {"prefersBorder": False}},
    },
    {
        "uri": DASHBOARD_URI,
        "name": "Codex 控制台",
        "description": "全局监控面板：5小时/周额度、命名会话路由表、历史记录与 Token 统计。",
        "mimeType": MIME_MCP_APP,
        "_meta": {"ui": {"prefersBorder": False}},
    },
]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "codex_list_models",
        "description": "列出本机官方 Codex 可用模型、默认配置及二进制路径。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "codex_discover_threads",
        "description": "列出本机官方 Codex 已有历史会话（thread_id、标题、目录、摘要），方便绑定到命名路由（如“工程推进”）。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}},
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "codex_manage_sessions",
        "description": "管理命名会话路由表（list 列出 / bind 绑定中文会话名到 thread_id / unbind 解绑）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "bind", "unbind"]},
                "session_name": {"type": "string", "description": "会话别名，例如 工程推进、前端改造、排障"},
                "thread_id": {"type": "string", "description": "官方 Codex thread_id（bind 时必填）"},
                "role": {"type": "string", "description": "可选：该会话职责说明"},
                "cwd": {"type": "string", "description": "可选：默认工作目录"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "codex_ask",
        "description": "向本机 Codex 发起只读提问、方案评审或根因排查。支持传 session_name 自动路由到对应会话，或传 thread_id 续聊。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "minLength": 1},
                "session_name": {"type": "string", "description": "可选命名会话路由（如 工程推进、排障）"},
                "thread_id": {"type": "string"},
                "cwd": {"type": "string"},
                "model": {"type": "string"},
                "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max"]},
                "timeout_sec": {"type": "number", "minimum": 10, "maximum": 3600, "default": 600},
                "sync_wait_sec": SYNC_WAIT_SCHEMA.copy(),
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "codex_run_task",
        "description": "将拆解好的开发/修改任务派发给本机 Codex 执行（默认 workspace-write，禁联网）。支持通过 session_name 精准路由到“工程推进”或其他指定会话。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "minLength": 1},
                "cwd": {"type": "string", "minLength": 1},
                "session_name": {"type": "string", "description": "可选命名会话路由（如 工程推进、排障）；首次使用会自动建会话并保存映射"},
                "thread_id": {"type": "string"},
                "model": {"type": "string"},
                "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max"]},
                "sandbox": {"type": "string", "enum": ["workspace-write", "read-only"], "default": "workspace-write"},
                "timeout_sec": {"type": "number", "minimum": 10, "maximum": 3600, "default": 900},
                "sync_wait_sec": SYNC_WAIT_SCHEMA.copy(),
            },
            "required": ["prompt", "cwd"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "codex_start_task",
        "description": "以后台异步方式启动耗时较长的 Codex 任务，立即返回 job_id。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "minLength": 1},
                "cwd": {"type": "string", "minLength": 1},
                "session_name": {"type": "string"},
                "thread_id": {"type": "string"},
                "model": {"type": "string"},
                "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max"]},
                "sandbox": {"type": "string", "enum": ["workspace-write", "read-only"], "default": "workspace-write"},
                "timeout_sec": {"type": "number", "minimum": 10, "maximum": 7200, "default": 1800},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "codex_task_status",
        "description": "查询异步 Codex 任务进度或等待其完成。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "minLength": 1},
                "wait_sec": {"type": "number", "minimum": 0, "maximum": MAX_SAFE_WAIT_SEC, "default": 0},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "codex_cancel_task",
        "description": "中断正在运行的异步 Codex 任务。",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "minLength": 1}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "codex_manage_threads",
        "description": "管理当前进程跟踪的活跃 thread（list / close / reset 重启底层 app-server）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "close", "reset"]},
                "thread_id": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "codex_open_monitor",
        "description": "打开全局 Codex 控制台（5小时/周额度、命名会话路由、调用历史与 Token 统计）。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 60}},
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "_meta": {
            "ui": {"resourceUri": DASHBOARD_URI},
            "com.google.antigravity/ui": {"entrypoints": [{"type": "global", "title": "Codex 控制台"}]},
        },
    },
    {
        "name": "codex_open_status",
        "description": "打开右侧边栏 Codex 实时执行状态监控。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "_meta": {
            "ui": {"resourceUri": SIDEBAR_URI},
            "com.google.antigravity/ui": {"entrypoints": [{"type": "aux_pane", "title": "Codex 状态"}]},
        },
    },
    # App-only tools (visible only to our local UI iframes, hidden from LLM)
    {
        "name": "codex_get_telemetry",
        "description": "App-only: fetch telemetry snapshot and named sessions.",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 60}},
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_clear_telemetry",
        "description": "App-only: clear local telemetry JSONL.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_app_quota",
        "description": "App-only: fetch official 5h/weekly quota via account/rateLimits/read.",
        "inputSchema": {
            "type": "object",
            "properties": {"force": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_app_health",
        "description": "App-only: inspect local bridge health.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_app_sessions",
        "description": "App-only: list or modify named sessions from dashboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "bind", "unbind"]},
                "session_name": {"type": "string"},
                "thread_id": {"type": "string"},
                "role": {"type": "string"},
                "cwd": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_app_discover_threads",
        "description": "App-only: list local Codex threads for one-click binding.",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}},
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_app_models",
        "description": "App-only: list locally available official Codex models.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "codex_app_threads",
        "description": "App-only: manage active app-server threads (list/close/reset).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "close", "reset"]},
                "thread_id": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]

_STDOUT_LOCK = threading.Lock()


def _write_stdout(message: dict[str, Any]) -> None:
    payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
    with _STDOUT_LOCK:
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()


def _bound_structured(data: dict[str, Any]) -> dict[str, Any]:
    encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
    if len(encoded) <= MAX_STRUCTURED_BYTES:
        return data
    bounded = dict(data)
    for k, lim in (("text", 8000), ("diff_stat", 4000)):
        val = bounded.get(k)
        if isinstance(val, str) and len(val) > lim:
            bounded[k] = val[:lim] + "\n...[truncated]"
    return bounded


def _asset_data_uri(filename: str) -> str:
    path = ASSETS_DIR / filename
    if not path.is_file():
        return ""
    ext = path.suffix.lower()
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}.get(ext, "image/png")
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _read_ui_resource(uri: str) -> str:
    uri_map = {SIDEBAR_URI: UI_DIR / "sidebar.html", DASHBOARD_URI: UI_DIR / "dashboard.html"}
    target = uri_map.get(uri)
    if target is None:
        raise LookupError(f"Unknown UI resource: {uri}")
    if not target.is_file():
        raise FileNotFoundError(f"UI file not found: {target}")
    html = target.read_text(encoding="utf-8")
    replacements = {
        "{{MASCOT_ORB_URI}}": _asset_data_uri("mascot_orb.png"),
        "{{MASCOT_CHIBI_URI}}": _asset_data_uri("mascot_chibi.png"),
        "{{MASCOT_STANDEE_URI}}": _asset_data_uri("mascot_standee.png"),
    }
    for token, data_uri in replacements.items():
        if token in html:
            html = html.replace(token, data_uri)
    return html


def _req_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"Parameter '{key}' must be a non-empty string.")
    return val


def _call_tool(
    client: CodexBridgeClient,
    name: str,
    args: dict[str, Any],
    *,
    received_at: float | None = None,
    can_wait: bool = True,
    progress_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    def wait_budget(requested: float) -> tuple[float, float | None]:
        if not can_wait:
            return 0.0, None
        deadline = received_at + min(requested, MAX_SAFE_WAIT_SEC) if received_at is not None else None
        return requested, deadline

    if name in {"codex_list_models", "codex_app_models"}:
        return client.list_models()
    if name in {"codex_discover_threads", "codex_app_discover_threads"}:
        return client.discover_codex_threads(limit=int(args.get("limit", 20)))
    if name in {"codex_manage_sessions", "codex_app_sessions"}:
        return client.manage_sessions(
            action=_req_str(args, "action"),
            session_name=args.get("session_name"),
            thread_id=args.get("thread_id"),
            role=args.get("role", ""),
            cwd=args.get("cwd"),
        )
    if name == "codex_ask":
        req = _validate_wait(args["sync_wait_sec"], "sync_wait_sec") if "sync_wait_sec" in args else _resolve_sync_wait(None)
        sw, dl = wait_budget(req)
        return client.ask(
            prompt=_req_str(args, "prompt"),
            model=args.get("model"),
            reasoning_effort=args.get("reasoning_effort"),
            thread_id=args.get("thread_id"),
            session_name=args.get("session_name"),
            cwd=args.get("cwd"),
            timeout_sec=args.get("timeout_sec"),
            sync_wait_sec=sw,
            deadline=dl,
            progress_hook=progress_hook,
        )
    if name == "codex_run_task":
        req = _validate_wait(args["sync_wait_sec"], "sync_wait_sec") if "sync_wait_sec" in args else _resolve_sync_wait(None)
        sw, dl = wait_budget(req)
        return client.run_task(
            prompt=_req_str(args, "prompt"),
            cwd=_req_str(args, "cwd"),
            model=args.get("model"),
            reasoning_effort=args.get("reasoning_effort"),
            sandbox=args.get("sandbox", "workspace-write"),
            thread_id=args.get("thread_id"),
            session_name=args.get("session_name"),
            timeout_sec=args.get("timeout_sec"),
            sync_wait_sec=sw,
            deadline=dl,
            progress_hook=progress_hook,
        )
    if name == "codex_start_task":
        return client.start_task(
            prompt=_req_str(args, "prompt"),
            cwd=args.get("cwd"),
            model=args.get("model"),
            reasoning_effort=args.get("reasoning_effort"),
            sandbox=args.get("sandbox", "workspace-write"),
            thread_id=args.get("thread_id"),
            session_name=args.get("session_name"),
            timeout_sec=args.get("timeout_sec"),
        )
    if name == "codex_task_status":
        ws, dl = wait_budget(_validate_wait(args.get("wait_sec", 0.0), "wait_sec"))
        return client.task_status(job_id=_req_str(args, "job_id"), wait_sec=ws, deadline=dl, progress_hook=progress_hook)
    if name == "codex_cancel_task":
        return client.cancel_task(job_id=_req_str(args, "job_id"))
    if name in {"codex_manage_threads", "codex_app_threads"}:
        return client.manage_threads(action=_req_str(args, "action"), thread_id=args.get("thread_id"))
    if name in {"codex_open_monitor", "codex_open_status", "codex_get_telemetry"}:
        return client.get_telemetry(limit=int(args.get("limit", 60)))
    if name == "codex_clear_telemetry":
        return client.clear_telemetry()
    if name == "codex_app_quota":
        return client.get_rate_limits(force=bool(args.get("force", False)))
    if name == "codex_app_health":
        return client.run_doctor()
    raise LookupError(f"Unknown tool: {name}")


def handle_message(
    client: CodexBridgeClient,
    message: dict[str, Any],
    *,
    received_at: float | None = None,
    can_wait: bool = True,
    progress_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    method = message.get("method")
    params = message.get("params") or {}

    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2025-03-26"),
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": SERVER_INFO,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "resources/list":
        return {"resources": RESOURCES}
    if method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise ValueError("Invalid resources/read uri.")
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": MIME_MCP_APP,
                    "text": _read_ui_resource(uri),
                    "_meta": {"ui": {"prefersBorder": False}},
                }
            ]
        }
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(args, dict):
            raise ValueError("Invalid tools/call parameters.")
        try:
            data = _call_tool(client, name, args, received_at=received_at, can_wait=can_wait, progress_hook=progress_hook)
            return {
                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                "structuredContent": _bound_structured(data),
            }
        except (RuntimeError, ValueError, FileNotFoundError) as exc:
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    raise LookupError(f"Unknown MCP method: {method}")


def _dispatch_request(
    client: CodexBridgeClient,
    message: dict[str, Any],
    *,
    received_at: float | None = None,
    can_wait: bool = True,
    wait_slot: threading.BoundedSemaphore | None = None,
) -> None:
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    progress_lock = threading.Lock()
    stopped = False
    last_sent = float("-inf")
    progress = 0

    def notify(note: str) -> None:
        nonlocal last_sent, progress
        with progress_lock:
            now = time.monotonic()
            if stopped or now - last_sent < PROGRESS_INTERVAL_SEC:
                return
            last_sent = now
            progress += 1
            _write_stdout(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {"progressToken": token, "progress": progress, "message": note},
                }
            )

    try:
        hook = notify if isinstance(token, (int, str)) and not isinstance(token, bool) else None
        reply["result"] = handle_message(client, message, received_at=received_at, can_wait=can_wait, progress_hook=hook)
    except LookupError as exc:
        reply["error"] = {"code": -32601, "message": str(exc)}
    except ValueError as exc:
        reply["error"] = {"code": -32602, "message": str(exc)}
    except Exception as exc:
        reply["error"] = {"code": -32603, "message": f"LocalCodexBridge internal error: {exc}"}
    finally:
        with progress_lock:
            stopped = True
        try:
            _write_stdout(reply)
        finally:
            if wait_slot is not None:
                wait_slot.release()


def main(argv: list[str] | None = None) -> int:
    client = CodexBridgeClient()
    if "--doctor" in (sys.argv[1:] if argv is None else argv):
        report = client.run_doctor()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    wait_slots = threading.BoundedSemaphore(MAX_CONCURRENT_WAITS)
    with (
        ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-ctrl") as control_pool,
        ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-wait") as wait_pool,
    ):
        for raw_line in sys.stdin.buffer:
            line = raw_line.strip()
            if not line:
                continue
            try:
                message = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                _write_stdout({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON."}})
                continue
            if not isinstance(message, dict) or "id" not in message:
                continue
            if message.get("method") == "tools/call":
                received_at = time.monotonic()
                params = message.get("params") or {}
                name = params.get("name")
                args = params.get("arguments") or {}
                requested = 0.0
                if name in {"codex_ask", "codex_run_task"}:
                    requested = args.get("sync_wait_sec", DEFAULT_SYNC_WAIT_SEC)
                elif name == "codex_task_status":
                    requested = args.get("wait_sec", 0.0)
                can_block = type(requested) in (int, float) and 0 < requested <= MAX_SAFE_WAIT_SEC
                if can_block and wait_slots.acquire(blocking=False):
                    try:
                        wait_pool.submit(_dispatch_request, client, message, received_at=received_at, wait_slot=wait_slots)
                    except Exception:
                        wait_slots.release()
                        raise
                else:
                    control_pool.submit(_dispatch_request, client, message, received_at=received_at, can_wait=False)
            else:
                _dispatch_request(client, message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
