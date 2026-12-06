"""Persistent local client for official `codex app-server --stdio`.

Security guarantees:
- Communicates strictly via local stdin/stdout pipes with the official Codex binary.
- Zero HTTP/socket/network libraries imported or called.
- Strips OPENAI_API_KEY / CODEX_API_KEY by default so official ChatGPT login is used.
- Stores all local state (sessions, telemetry, quota cache, jobs) strictly inside
  `<project_root>/data/`.
"""

from __future__ import annotations

import atexit
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

from bridge.__version__ import __version__
from bridge.discovery import find_codex_exe, read_codex_defaults
from bridge.git_audit import _git_root, compute_git_delta, get_git_status_map
from bridge.sessions import SessionRegistry
from bridge.telemetry import TelemetryStore, _normalize_token_usage


_ITEM_LABELS = {
    "commandExecution": "执行命令",
    "fileChange": "修改文件",
    "reasoning": "思考推理",
    "agentMessage": "回复消息",
    "mcpToolCall": "MCP 工具调用",
    "dynamicToolCall": "动态工具调用",
    "webSearch": "网页搜索",
    "plan": "制定计划",
}

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_SYNC_WAIT_SEC = 120.0
MAX_SAFE_WAIT_SEC = 150.0
MAX_FINISHED_JOBS = 200


def _validate_wait(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= MAX_SAFE_WAIT_SEC:
        raise ValueError(f"Parameter '{name}' must be a number between 0 and {MAX_SAFE_WAIT_SEC:g}.")
    return float(value)


def _resolve_sync_wait(sync_wait_sec: float | None) -> float:
    if sync_wait_sec is None:
        raw = os.environ.get("CODEX_BRIDGE_SYNC_WAIT_SEC", "").strip()
        try:
            sync_wait_sec = float(raw) if raw else DEFAULT_SYNC_WAIT_SEC
        except ValueError:
            raise ValueError("CODEX_BRIDGE_SYNC_WAIT_SEC must be a number between 0 and 150.") from None
    return _validate_wait(sync_wait_sec, "sync_wait_sec")


def _resolve_timeout(explicit: float | None, fallback: float) -> float:
    if explicit is not None:
        return max(10.0, float(explicit))
    return fallback


class _JobCancelledError(Exception):
    pass


class _PendingRequest:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: dict[str, Any] | None = None


class CodexBridgeClient:
    """Thread-safe persistent wrapper around official `codex app-server --stdio`."""

    def __init__(self, codex_exe: str | None = None, data_dir: Path | None = None) -> None:
        self._explicit_exe = codex_exe
        self._resolved_exe: str | None = None
        self.data_dir = data_dir or Path(os.environ.get("CODEX_BRIDGE_DATA_DIR", "").strip() or DEFAULT_DATA_DIR)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self._proc: subprocess.Popen[str] | None = None
        self._lifecycle_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, _PendingRequest] = {}
        self._thread_queues: dict[str, Queue[dict[str, Any] | None]] = {}
        self._threads: dict[str, dict[str, Any]] = {}
        self._thread_locks: dict[str, threading.Lock] = {}
        self._thread_lock_users: dict[str, int] = {}
        self._stderr_tail: deque[str] = deque(maxlen=60)
        self._stderr_thread: threading.Thread | None = None
        self._job_slots = threading.BoundedSemaphore(16)
        self._workspace_locks: dict[str, tuple[threading.Lock, int]] = {}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._job_events: dict[str, threading.Event] = {}
        self._finished_jobs: deque[str] = deque()
        self._job_progress_sinks: dict[str, dict[object, Callable[[str], None]]] = {}
        self._user_agent: str | None = None
        self._account: dict[str, Any] = {}
        self._ask_cwd: str | None = None
        self._quota_cache: tuple[float, dict[str, Any]] | None = None
        self._quota_refreshing = False

        self.sessions = SessionRegistry(self.data_dir / "sessions.json")
        self.telemetry = TelemetryStore(self.data_dir / "telemetry.jsonl")
        self.auto_release = os.environ.get("CODEX_BRIDGE_AUTO_RELEASE", "1").strip().lower() not in {"0", "false", "no"}
        self._quota_cache_path = self.data_dir / "quota_cache.json"
        self._jobs_path = self.data_dir / "jobs.json"
        self._load_quota_disk_cache()
        self._restore_jobs()
        atexit.register(self.shutdown)

    def _restore_jobs(self) -> None:
        try:
            records = json.loads(self._jobs_path.read_text(encoding="utf-8"))
            for job in records[-200:]:
                if job.get("status") in {"queued", "running", "cancelling"}:
                    job["status"] = "interrupted"
                    job["error"] = "Service restarted; inspect workspace before retrying."
                job["started_at"] = time.monotonic()
                job["finished_at"] = job["started_at"]
                job["exception"] = None
                self._jobs[job["job_id"]] = job
                event = self._job_events[job["job_id"]] = threading.Event()
                event.set()
                self._finished_jobs.append(job["job_id"])
        except (OSError, ValueError, TypeError, KeyError):
            self._jobs.clear()
            self._job_events.clear()
            self._finished_jobs.clear()

    def _save_jobs_locked(self) -> None:
        self._jobs_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._jobs_path.with_suffix(".tmp")
        serializable = [{k: v for k, v in job.items() if k != "exception"} for job in self._jobs.values()]
        tmp.write_text(json.dumps(serializable, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._jobs_path)

    @property
    def codex_exe(self) -> str:
        if not self._resolved_exe or not os.path.isfile(self._resolved_exe):
            self._resolved_exe = find_codex_exe(self._explicit_exe)
        return self._resolved_exe

    def _get_ask_cwd(self) -> str:
        with self._state_lock:
            if not self._ask_cwd or not os.path.isdir(self._ask_cwd):
                self._ask_cwd = tempfile.mkdtemp(prefix="codex-bridge-ask-")
            return self._ask_cwd

    def _allow_api_key(self) -> bool:
        return os.environ.get("CODEX_ALLOW_API_KEY", "").strip().lower() in {"1", "true", "yes"}

    def _build_env(self) -> dict[str, str]:
        if self._allow_api_key():
            return dict(os.environ)
        return {k: v for k, v in os.environ.items() if k.upper() not in {"OPENAI_API_KEY", "CODEX_API_KEY"}}

    def _send_json(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=True)
        with self._write_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise self._app_server_error("Codex app-server process is not running.")
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise self._app_server_error("Codex app-server pipe closed while writing.") from exc

    def _app_server_error(self, message: str, stderr_tail: deque[str] | None = None) -> RuntimeError:
        with self._state_lock:
            tail = "\n".join(self._stderr_tail if stderr_tail is None else stderr_tail)
        if tail:
            message += f"\nCodex app-server stderr:\n{tail}"
        return RuntimeError(message)

    def _read_stderr(self, proc: subprocess.Popen[str], tail: deque[str]) -> None:
        assert proc.stderr is not None
        with proc.stderr:
            for line in proc.stderr:
                with self._state_lock:
                    tail.append(line.rstrip())

    def _reader_loop(self, proc: subprocess.Popen[str], stderr_thread: threading.Thread) -> None:
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if self._proc is not proc:
                    break
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    event = json.loads(raw_line)
                except ValueError:
                    continue

                if "method" in event and "id" in event:
                    try:
                        self._send_json(
                            {"id": event["id"], "error": {"code": -32601, "message": "Server requests are disabled."}}
                        )
                    except RuntimeError:
                        break
                    continue

                if "id" in event and "method" not in event:
                    req_id = event["id"]
                    with self._state_lock:
                        pending = self._pending.get(req_id)
                    if pending is not None:
                        pending.response = event
                        pending.event.set()
                    continue

                params = event.get("params") or {}
                thread_id = params.get("threadId")
                if thread_id:
                    with self._state_lock:
                        queue = self._thread_queues.get(thread_id)
                    if queue is not None:
                        queue.put(event)
        finally:
            stderr_thread.join(timeout=0.5)
            with self._state_lock:
                if self._proc is proc:
                    self._notify_disconnected_locked()

    def _notify_disconnected_locked(self) -> None:
        for pending in self._pending.values():
            pending.event.set()
        for queue in self._thread_queues.values():
            queue.put(None)

    def _request(self, method: str, params: dict[str, Any], timeout_sec: float = 30.0) -> dict[str, Any]:
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            pending = _PendingRequest()
            self._pending[req_id] = pending
            stderr_tail = self._stderr_tail

        try:
            self._send_json({"id": req_id, "method": method, "params": params})
            if not pending.event.wait(timeout=timeout_sec):
                raise RuntimeError(f"Codex {method} timed out after {timeout_sec:.0f}s.")
            if pending.response is None:
                raise self._app_server_error(f"Codex app-server closed while waiting for {method}.", stderr_tail)
            if "error" in pending.response:
                err = pending.response["error"]
                raise RuntimeError(f"Codex {method} failed: {err.get('message', err)}")
            return pending.response.get("result") or {}
        finally:
            with self._state_lock:
                self._pending.pop(req_id, None)

    def ensure_started(self) -> None:
        with self._lifecycle_lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._start_locked()

    def _start_locked(self) -> None:
        self._terminate_proc_locked()
        with self._state_lock:
            self._clear_threads_locked()
            self._thread_queues.clear()
            self._stderr_tail = deque(maxlen=60)
        self._user_agent = None
        self._account = {}
        exe = self.codex_exe
        env = self._build_env()
        try:
            proc = subprocess.Popen(
                [exe, "app-server", "--stdio"],
                cwd=str(Path.home()),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            raise self._app_server_error(f"Could not start Codex app-server: {exc}") from exc
        self._proc = proc
        stderr_thread = threading.Thread(target=self._read_stderr, args=(proc, self._stderr_tail), daemon=True)
        self._stderr_thread = stderr_thread
        stderr_thread.start()
        threading.Thread(target=self._reader_loop, args=(proc, stderr_thread), daemon=True).start()

        try:
            init_res = self._request(
                "initialize",
                {"clientInfo": {"name": "local_codex_bridge", "version": __version__}},
                timeout_sec=20.0,
            )
            self._user_agent = init_res.get("userAgent")
            self._send_json({"method": "initialized"})

            acct_res = self._request("account/read", {"refreshToken": False}, timeout_sec=15.0)
            account = acct_res.get("account") or {}
            if not self._allow_api_key() and account.get("type") != "chatgpt":
                raise RuntimeError("Codex did not report an active official ChatGPT login. Run `codex login` first.")
            self._account = account
        except Exception as exc:
            self._terminate_proc_locked()
            message = str(exc).partition("\nCodex app-server stderr:\n")[0]
            raise self._app_server_error(message) from exc

    def _terminate_proc_locked(self) -> None:
        with self._state_lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
        finally:
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=0.5)
                self._stderr_thread = None
            with self._state_lock:
                self._notify_disconnected_locked()
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            self._terminate_proc_locked()
            with self._state_lock:
                self._clear_threads_locked()
        if self._ask_cwd and os.path.isdir(self._ask_cwd):
            shutil.rmtree(self._ask_cwd, ignore_errors=True)
            self._ask_cwd = None

    def list_models(self) -> dict[str, Any]:
        self.ensure_started()
        defaults = read_codex_defaults()
        live = self._request("model/list", {}, timeout_sec=15.0)
        cached = defaults.get("cached_models") or {}

        models: list[dict[str, Any]] = []
        for entry in live.get("data") or []:
            model_id = entry.get("id") or entry.get("model")
            if not model_id:
                continue
            cache_meta = cached.get(model_id) or {}
            supported = cache_meta.get("supported_reasoning_levels") or [
                lvl.get("effort")
                for lvl in (entry.get("supportedReasoningEfforts") or [])
                if lvl.get("effort")
            ]
            models.append(
                {
                    "id": model_id,
                    "display_name": entry.get("displayName") or cache_meta.get("display_name") or model_id,
                    "default_reasoning_effort": entry.get("defaultReasoningEffort") or cache_meta.get("default_reasoning_level"),
                    "supported_reasoning_efforts": supported,
                    "is_configured_default": model_id == defaults.get("default_model"),
                }
            )

        return {
            "codex_exe": self.codex_exe,
            "user_agent": self._user_agent,
            "account": {"type": self._account.get("type"), "plan_type": self._account.get("planType")},
            "configured_default_model": defaults.get("default_model"),
            "configured_default_reasoning_effort": defaults.get("default_reasoning_effort"),
            "models": models,
        }

    def discover_codex_threads(self, limit: int = 20) -> dict[str, Any]:
        """List recent local Codex CLI/App conversations via official `thread/list` RPC."""
        self.ensure_started()
        clamped = max(1, min(int(limit), 100))
        res = self._request("thread/list", {"limit": clamped}, timeout_sec=15.0)
        bound_by_tid = {s["thread_id"]: s["name"] for s in self.sessions.list_sessions() if s.get("thread_id")}
        threads: list[dict[str, Any]] = []
        for item in res.get("data") or []:
            tid = item.get("id")
            if not tid:
                continue
            threads.append(
                {
                    "thread_id": tid,
                    "name": item.get("name") or "",
                    "preview": (item.get("preview") or "")[:160],
                    "cwd": item.get("cwd") or "",
                    "model": item.get("model"),
                    "reasoning_effort": item.get("reasoningEffort"),
                    "updated_at": item.get("updatedAt"),
                    "bound_session_name": bound_by_tid.get(tid, ""),
                }
            )
        return {"count": len(threads), "threads": threads}

    def manage_sessions(
        self,
        action: str,
        *,
        session_name: str | None = None,
        thread_id: str | None = None,
        role: str = "",
        cwd: str | None = None,
    ) -> dict[str, Any]:
        if action == "list":
            return {"action": "list", "sessions": self.sessions.list_sessions()}
        if action == "bind":
            if not session_name or not thread_id:
                raise ValueError("session_name and thread_id are required when action is 'bind'.")
            entry = self.sessions.bind(session_name, thread_id, cwd=cwd, role=role)
            return {"action": "bind", "session": entry}
        if action == "unbind":
            if not session_name:
                raise ValueError("session_name is required when action is 'unbind'.")
            return {"action": "unbind", "session_name": session_name, "removed": self.sessions.remove(session_name)}
        raise ValueError("action must be one of: 'list', 'bind', 'unbind'.")

    def run_doctor(self) -> dict[str, Any]:
        defaults = read_codex_defaults()
        allow_api_key = self._allow_api_key()
        report: dict[str, Any] = {
            "ok": False,
            "server_version": __version__,
            "python_version": sys.version.split()[0],
            "protocol": "codex app-server --stdio (local pipe only)",
            "external_proxy": False,
            "network_modules": False,
            "data_dir": str(self.data_dir),
            "auth_mode": "api_key" if allow_api_key else "chatgpt_official",
            "codex_exe": None,
            "account": {},
            "configured_default_model": defaults.get("default_model"),
            "configured_default_reasoning_effort": defaults.get("default_reasoning_effort"),
            "model_count": 0,
            "named_sessions_count": len(self.sessions.list_sessions()),
            "ui_files": {},
        }
        errors: list[str] = []
        if sys.version_info < (3, 11):
            errors.append("Python 3.11+ is required.")

        for name in ("sidebar", "dashboard"):
            path = PROJECT_ROOT / "ui" / f"{name}.html"
            exists = path.is_file()
            size = path.stat().st_size if exists else 0
            report["ui_files"][name] = {"path": str(path), "exists": exists, "size_bytes": size}
            if not size:
                errors.append(f"UI file missing or empty: {path}")

        try:
            report["codex_exe"] = self.codex_exe
            self.ensure_started()
            models = self.list_models()
            report["account"] = models["account"]
            report["model_count"] = len(models["models"])
        except (OSError, RuntimeError) as exc:
            errors.append(str(exc))

        report["ok"] = not errors
        if errors:
            report["errors"] = errors
        return report

    @contextmanager
    def _thread_turn_lock(self, thread_id: str | None) -> Iterator[None]:
        if not thread_id:
            yield
            return
        with self._state_lock:
            lock = self._thread_locks.get(thread_id)
            if lock is None:
                lock = self._thread_locks[thread_id] = threading.Lock()
            self._thread_lock_users[thread_id] = self._thread_lock_users.get(thread_id, 0) + 1
        try:
            with lock:
                yield
        finally:
            with self._state_lock:
                self._thread_lock_users[thread_id] -= 1
                if not self._thread_lock_users[thread_id]:
                    del self._thread_lock_users[thread_id]
                    if thread_id not in self._threads:
                        self._thread_locks.pop(thread_id, None)

    def _clear_threads_locked(self) -> None:
        self._threads.clear()
        for tid in self._thread_locks.keys() - self._thread_lock_users.keys():
            del self._thread_locks[tid]

    @contextmanager
    def _workspace_lock(self, cwd: str, enabled: bool) -> Iterator[None]:
        if not enabled:
            yield
            return
        key = os.path.normcase(os.path.realpath(_git_root(cwd) or cwd))
        with self._state_lock:
            lock, users = self._workspace_locks.get(key, (threading.Lock(), 0))
            self._workspace_locks[key] = (lock, users + 1)
        try:
            with lock:
                yield
        finally:
            with self._state_lock:
                _, users = self._workspace_locks[key]
                if users == 1:
                    del self._workspace_locks[key]
                else:
                    self._workspace_locks[key] = (lock, users - 1)

    def _start_or_resume_thread(
        self,
        *,
        cwd: str,
        sandbox: str,
        model: str | None,
        reasoning_effort: str | None,
        thread_id: str | None,
    ) -> tuple[str, dict[str, Any]]:
        if thread_id:
            with self._state_lock:
                tracked = self._threads.get(thread_id)
            if tracked is not None:
                return thread_id, dict(tracked)
            try:
                resumed = self._request("thread/resume", {"threadId": thread_id}, timeout_sec=15.0)
                meta = {
                    "thread_id": thread_id,
                    "model": resumed.get("model"),
                    "reasoning_effort": resumed.get("reasoningEffort"),
                    "sandbox": (resumed.get("sandbox") or {}).get("type"),
                    "cwd": resumed.get("cwd") or cwd,
                    "created_at": time.time(),
                    "last_used": time.time(),
                    "turn_count": 0,
                }
                with self._state_lock:
                    self._threads[thread_id] = meta
                return thread_id, dict(meta)
            except RuntimeError as exc:
                raise RuntimeError(f"Thread '{thread_id}' could not be resumed: {exc}") from exc

        params: dict[str, Any] = {
            "cwd": cwd,
            "sandbox": sandbox,
            "approvalPolicy": "never",
            "ephemeral": False,
        }
        if model:
            params["model"] = model
        if reasoning_effort:
            params["config"] = {"model_reasoning_effort": reasoning_effort}

        started = self._request("thread/start", params, timeout_sec=20.0)
        new_tid = (started.get("thread") or {}).get("id")
        if not new_tid:
            raise RuntimeError("Codex thread/start did not return a thread id.")

        meta = {
            "thread_id": new_tid,
            "model": started.get("model"),
            "reasoning_effort": started.get("reasoningEffort"),
            "sandbox": (started.get("sandbox") or {}).get("type") or sandbox,
            "cwd": started.get("cwd") or cwd,
            "created_at": time.time(),
            "last_used": time.time(),
            "turn_count": 0,
        }
        with self._state_lock:
            self._threads[new_tid] = meta
        return new_tid, dict(meta)

    def _execute_turn(
        self,
        *,
        prompt: str,
        cwd: str,
        sandbox: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        thread_id: str | None = None,
        session_name: str | None = None,
        timeout_sec: float = 180.0,
        progress_cb: Any = None,
        milestone_cb: Any = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if not os.path.isdir(cwd):
            raise ValueError(f"Working directory does not exist: {cwd}")
        if cancel_check is not None and cancel_check():
            raise _JobCancelledError
        self.ensure_started()
        t0 = time.monotonic()
        tid, meta = self._start_or_resume_thread(
            cwd=cwd,
            sandbox=sandbox,
            model=model,
            reasoning_effort=reasoning_effort,
            thread_id=thread_id,
        )
        if session_name:
            self.sessions.bind(
                session_name,
                tid,
                cwd=cwd,
                model=model or meta.get("model"),
                reasoning_effort=reasoning_effort or meta.get("reasoning_effort"),
            )

        with self._thread_turn_lock(tid if not thread_id else None):
            res = self._run_turn(
                tid, meta, prompt, cwd, sandbox, model, reasoning_effort, timeout_sec, t0, progress_cb, milestone_cb,
                thread_id=thread_id, cancel_check=cancel_check,
            )
            if session_name:
                self.sessions.record_turn(
                    session_name,
                    tid,
                    cwd=cwd,
                    model=res.get("model"),
                    reasoning_effort=res.get("reasoning_effort"),
                )
                res["session_name"] = session_name
            return res

    def _run_turn(
        self,
        tid: str,
        meta: dict[str, Any],
        prompt: str,
        cwd: str,
        sandbox: str,
        model: str | None,
        reasoning_effort: str | None,
        timeout_sec: float,
        t0: float,
        progress_cb: Any,
        milestone_cb: Any,
        *,
        thread_id: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        effective_model = model or meta.get("model")
        effective_effort = reasoning_effort or meta.get("reasoning_effort")
        effective_sandbox = meta.get("sandbox")
        sandbox_type = {"read-only": "readOnly", "workspace-write": "workspaceWrite"}[sandbox]

        event_queue: Queue[dict[str, Any] | None] = Queue()
        with self._state_lock:
            self._thread_queues[tid] = event_queue
            stderr_tail = self._stderr_tail

        turn_id: str | None = None
        token_usage: dict[str, int] | None = None
        try:
            if progress_cb:
                progress_cb(tid, None, effective_model, effective_effort, "inProgress", "会话就绪")
            turn_params: dict[str, Any] = {"threadId": tid, "input": [{"type": "text", "text": prompt}]}
            if thread_id or cwd != meta.get("cwd") or effective_sandbox not in {sandbox, sandbox_type}:
                policy: dict[str, Any] = {"type": sandbox_type, "networkAccess": False}
                if sandbox_type == "workspaceWrite":
                    policy.update(writableRoots=[], excludeTmpdirEnvVar=False, excludeSlashTmp=False)
                turn_params.update(sandboxPolicy=policy, cwd=cwd, approvalPolicy="never")
            if model:
                turn_params["model"] = model
            if reasoning_effort:
                turn_params["effort"] = reasoning_effort

            if cancel_check is not None and cancel_check():
                raise _JobCancelledError
            turn_res = self._request("turn/start", turn_params, timeout_sec=20.0)
            turn_id = (turn_res.get("turn") or {}).get("id")
            if "sandboxPolicy" in turn_params:
                effective_sandbox = sandbox_type
                with self._state_lock:
                    if tid in self._threads:
                        self._threads[tid].update(sandbox=effective_sandbox, cwd=cwd)
            if progress_cb:
                progress_cb(tid, turn_id, effective_model, effective_effort, "inProgress", "执行中")

            final_messages: list[str] = []
            all_messages: list[str] = []
            idle_timeout = max(10.0, float(timeout_sec))
            hard_cap = max(idle_timeout * 3.0, 3600.0)
            turn_started = time.monotonic()
            last_activity = turn_started
            last_step = "running"

            while True:
                now = time.monotonic()
                remaining = min((last_activity + idle_timeout) - now, (turn_started + hard_cap) - now)
                if remaining <= 0:
                    self._try_interrupt(tid, turn_id)
                    raise RuntimeError(f"Codex turn timed out (thread_id={tid}, last_step={last_step}).")
                try:
                    event = event_queue.get(timeout=remaining)
                except Empty:
                    self._try_interrupt(tid, turn_id)
                    raise RuntimeError(f"Codex turn timed out (thread_id={tid}, last_step={last_step}).") from None

                if event is None:
                    raise self._app_server_error("Codex app-server closed during turn.", stderr_tail)

                method = event.get("method")
                params = event.get("params") or {}
                if turn_id and params.get("turnId", turn_id) != turn_id:
                    continue
                item = params.get("item") or {}

                if method == "thread/tokenUsage/updated":
                    last_activity = time.monotonic()
                    tu = params.get("tokenUsage") or {}
                    normalized = _normalize_token_usage(tu.get("last") or tu.get("total"))
                    if normalized is not None:
                        token_usage = normalized
                elif method in {"item/started", "item/completed"}:
                    last_activity = time.monotonic()
                    kind = item.get("type")
                    if not kind:
                        continue
                    completed = method == "item/completed"
                    item_label = _ITEM_LABELS.get(kind, kind)
                    label = f"{'完成' if completed else '开始'} {item_label}"
                    if completed and kind == "agentMessage":
                        text = item.get("text") or ""
                        if text:
                            all_messages.append(text)
                            if item.get("phase") == "final_answer":
                                final_messages.append(text)
                            label = text[:160]
                    last_step = label[:120]
                    if progress_cb:
                        progress_cb(tid, turn_id, effective_model, effective_effort, "inProgress", label)
                    if milestone_cb:
                        milestone_cb(kind, label)
                elif method == "turn/completed":
                    turn = params.get("turn") or {}
                    if turn_id and turn.get("id") and turn.get("id") != turn_id:
                        continue
                    status = turn.get("status")
                    if status == "interrupted":
                        raise _JobCancelledError("Codex turn was interrupted.")
                    if status != "completed":
                        raise RuntimeError(f"Codex turn did not complete cleanly: {turn.get('error') or status}")

                    output_text = "\n\n".join(final_messages or all_messages).strip()
                    if not output_text:
                        raise RuntimeError("Codex completed the turn without returning text.")

                    with self._state_lock:
                        if tid in self._threads:
                            self._threads[tid]["model"] = effective_model
                            self._threads[tid]["reasoning_effort"] = effective_effort
                            self._threads[tid]["last_used"] = time.time()
                            self._threads[tid]["turn_count"] = self._threads[tid].get("turn_count", 0) + 1

                    return {
                        "status": "completed",
                        "thread_id": tid,
                        "turn_id": turn.get("id") or turn_id,
                        "model": effective_model,
                        "reasoning_effort": effective_effort,
                        "sandbox": effective_sandbox or sandbox,
                        "cwd": cwd,
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                        "token_usage": token_usage,
                        "text": output_text,
                    }
        finally:
            with self._state_lock:
                if self._thread_queues.get(tid) is event_queue:
                    self._thread_queues.pop(tid)

    def _try_interrupt(self, thread_id: str, turn_id: str | None) -> str | None:
        if not turn_id:
            return None
        try:
            self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout_sec=5.0)
        except RuntimeError as exc:
            return f"Cancellation not confirmed: {exc}"
        return None

    def _resolve_session_target(self, session_name: str | None, thread_id: str | None) -> tuple[str | None, str | None]:
        clean_name = session_name.strip() if isinstance(session_name, str) and session_name.strip() else None
        if thread_id:
            return clean_name, thread_id
        if clean_name:
            return clean_name, self.sessions.resolve_thread_id(clean_name)
        return None, None

    def ask(
        self,
        *,
        prompt: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        thread_id: str | None = None,
        session_name: str | None = None,
        cwd: str | None = None,
        timeout_sec: float | None = None,
        sync_wait_sec: float | None = None,
        progress_hook: Callable[[str], None] | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        wait_sec = _resolve_sync_wait(sync_wait_sec)
        if deadline is None:
            deadline = time.monotonic() + wait_sec
        resolved_name, resolved_tid = self._resolve_session_target(session_name, thread_id)
        job, event, sink = self._launch_job(
            mode="ask",
            tool="codex_ask",
            prompt=prompt,
            cwd=cwd or self._get_ask_cwd(),
            sandbox="read-only",
            model=model,
            reasoning_effort=reasoning_effort,
            thread_id=resolved_tid,
            session_name=resolved_name,
            timeout_sec=_resolve_timeout(timeout_sec, 600.0),
            progress_hook=progress_hook,
        )
        return self._wait_for_job(job, event, sink, wait_sec, deadline, handoff=True)

    def run_task(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox: str = "workspace-write",
        thread_id: str | None = None,
        session_name: str | None = None,
        timeout_sec: float | None = None,
        sync_wait_sec: float | None = None,
        progress_hook: Callable[[str], None] | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        wait_sec = _resolve_sync_wait(sync_wait_sec)
        if deadline is None:
            deadline = time.monotonic() + wait_sec
        resolved_name, resolved_tid = self._resolve_session_target(session_name, thread_id)
        job, event, sink = self._launch_job(
            mode="task",
            tool="codex_run_task",
            prompt=prompt,
            cwd=cwd,
            sandbox=sandbox,
            model=model,
            reasoning_effort=reasoning_effort,
            thread_id=resolved_tid,
            session_name=resolved_name,
            timeout_sec=_resolve_timeout(timeout_sec, 900.0),
            progress_hook=progress_hook,
        )
        return self._wait_for_job(job, event, sink, wait_sec, deadline, handoff=True)

    def start_task(
        self,
        *,
        prompt: str,
        cwd: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox: str = "workspace-write",
        thread_id: str | None = None,
        session_name: str | None = None,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        if cwd is None:
            if sandbox == "workspace-write":
                raise ValueError("cwd is required when sandbox is 'workspace-write'.")
            cwd = self._get_ask_cwd()
        resolved_name, resolved_tid = self._resolve_session_target(session_name, thread_id)
        job, _, _ = self._launch_job(
            mode="task",
            tool="codex_start_task",
            prompt=prompt,
            cwd=cwd,
            sandbox=sandbox,
            model=model,
            reasoning_effort=reasoning_effort,
            thread_id=resolved_tid,
            session_name=resolved_name,
            timeout_sec=_resolve_timeout(timeout_sec, 1800.0),
        )
        with self._state_lock:
            return {
                "job_id": job["job_id"],
                "status": "running",
                "cwd": cwd,
                "sandbox": sandbox,
                "model": job["model"],
                "reasoning_effort": job["reasoning_effort"],
                "thread_id": resolved_tid,
                "session_name": resolved_name or "",
                "progress_note": "starting",
                "next_action": self._job_next_action(job["job_id"]),
            }

    def _launch_job(
        self,
        *,
        mode: str,
        tool: str,
        prompt: str,
        cwd: str | None,
        sandbox: str,
        model: str | None,
        reasoning_effort: str | None,
        thread_id: str | None,
        session_name: str | None,
        timeout_sec: float,
        progress_hook: Callable[[str], None] | None = None,
    ) -> tuple[dict[str, Any], threading.Event, object]:
        if sandbox not in {"read-only", "workspace-write"}:
            raise ValueError("sandbox must be 'read-only' or 'workspace-write'.")
        if cwd is None or not os.path.isdir(cwd):
            raise ValueError(f"Working directory does not exist: {cwd}")
        defaults = read_codex_defaults()
        if not self._job_slots.acquire(blocking=False):
            raise RuntimeError("Task capacity reached (16); wait for a task to finish.")

        job_id = uuid.uuid4().hex[:10]
        done_event = threading.Event()
        sink = object()
        job: dict[str, Any] = {
            "job_id": job_id,
            "tool": tool,
            "status": "running",
            "cwd": cwd,
            "sandbox": sandbox,
            "model": model or defaults.get("default_model"),
            "reasoning_effort": reasoning_effort or defaults.get("default_reasoning_effort"),
            "thread_id": thread_id,
            "session_name": session_name or "",
            "turn_id": None,
            "started_at": time.monotonic(),
            "progress_note": "starting",
            "steps": [],
            "result": None,
            "error": None,
        }
        call_id = job["call_id"] = self.telemetry.start_call(
            tool=tool,
            model=job["model"],
            reasoning_effort=job["reasoning_effort"],
            sandbox=sandbox,
            cwd=cwd,
            prompt=prompt,
            thread_id=thread_id,
            session_name=session_name,
            job_id=job_id,
        )
        with self._state_lock:
            self._jobs[job_id] = job
            self._job_events[job_id] = done_event
            self._save_jobs_locked()
            if progress_hook is not None:
                self._job_progress_sinks[job_id] = {sink: progress_hook}

        def on_progress(tid: str, turn_id: str | None, m: str | None, e: str | None, st: str, note: str | None) -> None:
            with self._state_lock:
                first_turn_id = bool(turn_id and not job["turn_id"])
                if turn_id:
                    job["turn_id"] = turn_id
                cancelled = job["status"] in {"cancelling", "cancelled"}
                job["thread_id"] = tid
                if not cancelled:
                    if m:
                        job["model"] = m
                    if e:
                        job["reasoning_effort"] = e
                    if note:
                        job["progress_note"] = note
                    hooks = tuple(self._job_progress_sinks.get(job_id, {}).values())
            if cancelled:
                if first_turn_id:
                    self._try_interrupt(tid, turn_id)
                return
            self.telemetry.update_call(call_id, thread_id=tid, model=m, reasoning_effort=e, progress_note=note)
            if note:
                for hook in hooks:
                    try:
                        hook(note)
                    except Exception:
                        continue

        def on_milestone(kind: str, label: str) -> None:
            with self._state_lock:
                if job["status"] != "running":
                    return
                steps = job["steps"]
                steps.append({"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "kind": kind, "label": label})
                del steps[:-12]
            self.telemetry.record_step(call_id, kind, label)

        def is_cancelled() -> bool:
            with self._state_lock:
                return job["status"] in {"cancelling", "cancelled"}

        def worker() -> None:
            try:
                with self._workspace_lock(cwd, mode == "task" and sandbox == "workspace-write"), self._thread_turn_lock(thread_id):
                    if is_cancelled():
                        raise _JobCancelledError
                    before_map = get_git_status_map(cwd) if mode == "task" else None
                    result = self._execute_turn(
                        prompt=prompt,
                        cwd=cwd,
                        sandbox=sandbox,
                        model=model,
                        reasoning_effort=reasoning_effort,
                        thread_id=thread_id,
                        session_name=session_name,
                        timeout_sec=timeout_sec,
                        progress_cb=on_progress,
                        milestone_cb=on_milestone,
                        cancel_check=is_cancelled,
                    )
                    if mode == "task":
                        result.update(compute_git_delta(cwd, before_map))
                    with self._state_lock:
                        payload = self._finish_job_locked(job, "completed", result=result)
            except _JobCancelledError as exc:
                with self._state_lock:
                    payload = self._finish_job_locked(job, "cancelled", exception=exc)
            except Exception as exc:
                with self._state_lock:
                    payload = self._finish_job_locked(job, "failed", exception=exc)
            finally:
                self._job_slots.release()
            if payload is not None:
                try:
                    self.telemetry.finish_call(**payload)
                except Exception:
                    pass
            self._release_if_idle()

        threading.Thread(target=worker, daemon=True).start()
        return job, done_event, sink

    def _release_if_idle(self) -> bool:
        """Release the underlying app-server process when idle so Codex Desktop can use the thread."""
        if not self.auto_release:
            return False
        with self._lifecycle_lock:
            with self._state_lock:
                has_active = any(j.get("status") in {"running", "cancelling"} for j in self._jobs.values())
                has_pending = bool(self._pending)
                if has_active or has_pending or self._proc is None:
                    return False
            self._terminate_proc_locked()
            with self._state_lock:
                self._clear_threads_locked()
            return True

    def _finish_job_locked(
        self,
        job: dict[str, Any],
        status: str,
        *,
        result: dict[str, Any] | None = None,
        exception: Exception | None = None,
    ) -> dict[str, Any] | None:
        if job["status"] not in {"running", "cancelling"}:
            return None
        job_id = job["job_id"]
        job["finished_at"] = time.monotonic()
        job.update(status=status, result=result, error=str(exception) if exception is not None else None, exception=exception)
        fields = result or {}
        for key in ("model", "reasoning_effort", "thread_id", "turn_id"):
            if key in fields:
                job[key] = fields[key]
        self._job_progress_sinks.pop(job_id, None)
        self._finished_jobs.append(job_id)
        if len(self._finished_jobs) > MAX_FINISHED_JOBS:
            oldest = self._finished_jobs.popleft()
            del self._jobs[oldest]
            del self._job_events[oldest]
        self._job_events[job_id].set()
        try:
            self._save_jobs_locked()
        except OSError:
            pass
        return {
            "call_id": job["call_id"],
            "status": status,
            "model": fields.get("model"),
            "reasoning_effort": fields.get("reasoning_effort"),
            "sandbox": fields.get("sandbox"),
            "cwd": fields.get("cwd"),
            "thread_id": fields.get("thread_id"),
            "session_name": job.get("session_name"),
            "duration_ms": fields.get("duration_ms", 0) if result is not None else self._job_elapsed_ms(job),
            "token_usage": fields.get("token_usage"),
            "summary_preview": fields.get("text", ""),
            "changed_files": fields.get("changed_files"),
            "diff_stat": fields.get("diff_stat", ""),
            "error": job["error"],
        }

    @staticmethod
    def _job_elapsed_ms(job: dict[str, Any]) -> int:
        return int((job.get("finished_at", time.monotonic()) - job["started_at"]) * 1000)

    @staticmethod
    def _job_next_action(job_id: str) -> str:
        return f"Task still running. Call codex_task_status(job_id='{job_id}', wait_sec=120) to wait."

    def _job_snapshot_locked(self, job: dict[str, Any]) -> dict[str, Any]:
        keys = ("job_id", "status", "model", "reasoning_effort", "sandbox", "thread_id", "session_name", "turn_id", "cwd", "progress_note", "result", "error")
        snap = {k: job[k] for k in keys}
        snap["elapsed_ms"] = self._job_elapsed_ms(job)
        snap["steps"] = [dict(step) for step in job["steps"]]
        if job["status"] in {"running", "cancelling"}:
            snap["next_action"] = self._job_next_action(job["job_id"])
        return snap

    def _wait_for_job(
        self,
        job: dict[str, Any],
        event: threading.Event,
        sink: object,
        wait_sec: float,
        deadline: float,
        *,
        handoff: bool = False,
    ) -> dict[str, Any]:
        try:
            event.wait(timeout=max(0.0, min(wait_sec, deadline - time.monotonic())))
            with self._state_lock:
                if not handoff:
                    return self._job_snapshot_locked(job)
                if job["status"] == "completed":
                    return job["result"]
                if job["status"] in {"failed", "interrupted"}:
                    raise job.get("exception") or RuntimeError(job["error"] or "Task interrupted.")
                if job["status"] == "cancelled":
                    raise RuntimeError("Task was cancelled.")
                snap = self._job_snapshot_locked(job)
                for k in ("result", "error", "turn_id"):
                    snap.pop(k, None)
                return {**snap, "handoff": True, "tool": job["tool"]}
        finally:
            with self._state_lock:
                sinks = self._job_progress_sinks.get(job["job_id"])
                if sinks is not None:
                    sinks.pop(sink, None)
                    if not sinks:
                        del self._job_progress_sinks[job["job_id"]]

    def task_status(
        self,
        job_id: str,
        *,
        wait_sec: float = 0.0,
        progress_hook: Callable[[str], None] | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        wait_sec = _validate_wait(wait_sec, "wait_sec")
        if deadline is None:
            deadline = time.monotonic() + wait_sec
        sink = object()
        with self._state_lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ValueError(f"Unknown job_id: {job_id}")
            if wait_sec == 0 or job["status"] not in {"running", "cancelling"}:
                return self._job_snapshot_locked(job)
            event = self._job_events[job_id]
            if progress_hook is not None:
                self._job_progress_sinks.setdefault(job_id, {})[sink] = progress_hook
        return self._wait_for_job(job, event, sink, wait_sec, deadline)

    def cancel_task(self, job_id: str) -> dict[str, Any]:
        with self._state_lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ValueError(f"Unknown job_id: {job_id}")
            if job["status"] != "running":
                return self._job_snapshot_locked(job)
            tid, turn_id = job["thread_id"], job["turn_id"]
            job["status"] = "cancelling"
        if tid and turn_id:
            err = self._try_interrupt(tid, turn_id)
            if err:
                with self._state_lock:
                    job["error"] = err
        return self.task_status(job_id)

    def manage_threads(self, action: str, thread_id: str | None = None) -> dict[str, Any]:
        if action == "list":
            with self._state_lock:
                threads = [dict(v) for v in self._threads.values()]
            return {"action": "list", "count": len(threads), "threads": threads}
        if action == "close":
            if not thread_id:
                raise ValueError("thread_id is required when action is 'close'.")
            with self._state_lock:
                removed = self._threads.pop(thread_id, None)
                if thread_id not in self._thread_lock_users:
                    self._thread_locks.pop(thread_id, None)
            return {"action": "close", "thread_id": thread_id, "closed": removed is not None}
        if action == "reset":
            with self._lifecycle_lock:
                self._terminate_proc_locked()
                with self._state_lock:
                    cleared = len(self._threads)
                    self._clear_threads_locked()
            return {"action": "reset", "cleared_threads": cleared}
        raise ValueError("action must be one of: 'list', 'close', 'reset'.")

    def get_telemetry(self, limit: int = 50) -> dict[str, Any]:
        defaults = read_codex_defaults()
        try:
            exe_path: str | None = self.codex_exe
        except FileNotFoundError:
            exe_path = None
        snap = self.telemetry.get_snapshot(
            limit=limit,
            defaults={
                "default_model": defaults.get("default_model"),
                "default_reasoning_effort": defaults.get("default_reasoning_effort"),
                "codex_exe": exe_path,
            },
        )
        snap["sessions"] = self.sessions.list_sessions()
        cached_quota = self.get_cached_rate_limits()
        if cached_quota is not None:
            snap["quota"] = cached_quota
        return snap

    def clear_telemetry(self) -> dict[str, Any]:
        return self.telemetry.clear()

    def _load_quota_disk_cache(self) -> None:
        try:
            if not self._quota_cache_path.is_file():
                return
            data = json.loads(self._quota_cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("available"):
                age = max(0.0, time.time() - float(data.get("fetched_at") or 0))
                self._quota_cache = (time.monotonic() - age, data)
        except (OSError, ValueError):
            pass

    def _save_quota_disk_cache(self, payload: dict[str, Any]) -> None:
        if not payload.get("available"):
            return
        try:
            self._quota_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._quota_cache_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def get_cached_rate_limits(self) -> dict[str, Any] | None:
        if self._allow_api_key():
            return {"available": False, "mode": "api_key", "primary": None, "secondary": None}
        with self._state_lock:
            cached = self._quota_cache
        return dict(cached[1]) if cached is not None else None

    def _fetch_rate_limits_live(self) -> dict[str, Any]:
        now = time.monotonic()
        try:
            self.ensure_started()
            raw = self._request("account/rateLimits/read", {}, timeout_sec=15.0)
            rl = raw.get("rateLimits") or {}

            def _fmt(win: dict[str, Any] | None) -> dict[str, Any] | None:
                if not isinstance(win, dict):
                    return None
                used = int(win.get("usedPercent") or 0)
                return {
                    "used_percent": max(0, min(100, used)),
                    "remaining_percent": max(0, min(100, 100 - used)),
                    "window_minutes": int(win.get("windowDurationMins") or 0),
                    "resets_at": win.get("resetsAt"),
                }

            primary = _fmt(rl.get("primary"))
            secondary = _fmt(rl.get("secondary"))
            payload: dict[str, Any] = {
                "available": bool(primary or secondary),
                "mode": "chatgpt_official",
                "plan_type": rl.get("planType") or self._account.get("planType"),
                "primary": primary,
                "secondary": secondary,
                "fetched_at": int(time.time()),
            }
        except (OSError, RuntimeError) as exc:
            payload = {
                "available": False,
                "mode": "unavailable",
                "reason": str(exc),
                "primary": None,
                "secondary": None,
                "plan_type": self._account.get("planType"),
            }
        with self._state_lock:
            if payload.get("available") or self._quota_cache is None:
                self._quota_cache = (now, payload)
        self._save_quota_disk_cache(payload)
        return dict(payload)

    def get_rate_limits(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if self._allow_api_key():
            return self.get_cached_rate_limits() or {}
        with self._state_lock:
            cached = self._quota_cache
            refreshing = self._quota_refreshing
        if not force and cached is not None:
            if now - cached[0] < 60.0:
                return dict(cached[1])
            if not refreshing:
                with self._state_lock:
                    self._quota_refreshing = True

                def _bg() -> None:
                    try:
                        self._fetch_rate_limits_live()
                    finally:
                        with self._state_lock:
                            self._quota_refreshing = False

                threading.Thread(target=_bg, daemon=True).start()
            return dict(cached[1])
        return self._fetch_rate_limits_live()
