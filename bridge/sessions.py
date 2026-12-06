"""Persistent local named-session router for multi-session Codex orchestration.

Maps human-friendly session names (e.g. "工程推进", "排障", "前端改造") to
official Codex `thread_id` values so Antigravity can route tasks to dedicated
long-lived Codex sessions or bind existing Codex CLI/App conversations.
All state is stored strictly locally in `data/sessions.json`.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import threading
from typing import Any


class SessionRegistry:
    """Thread-safe JSON-backed registry of named Codex sessions."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._load_locked()

    def _now_iso(self) -> str:
        return datetime.now().astimezone().isoformat(timespec="seconds")

    def _load_locked(self) -> None:
        if not self.path.is_file():
            self._sessions = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._sessions = {
                    str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)
                }
        except (OSError, ValueError):
            self._sessions = {}

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._sessions, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(v) for v in self._sessions.values()]
        items.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
        return items

    def get(self, name: str) -> dict[str, Any] | None:
        key = name.strip()
        if not key:
            return None
        with self._lock:
            entry = self._sessions.get(key)
            return dict(entry) if entry is not None else None

    def resolve_thread_id(self, name: str) -> str | None:
        entry = self.get(name)
        return entry.get("thread_id") if entry else None

    def bind(
        self,
        name: str,
        thread_id: str,
        *,
        cwd: str | None = None,
        role: str = "",
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        key = name.strip()
        if not key:
            raise ValueError("session_name must be non-empty.")
        if not thread_id or not thread_id.strip():
            raise ValueError("thread_id must be non-empty.")
        now = self._now_iso()
        with self._lock:
            existing = self._sessions.get(key) or {}
            entry = {
                "name": key,
                "thread_id": thread_id.strip(),
                "role": role or existing.get("role") or "",
                "cwd": cwd or existing.get("cwd") or "",
                "model": model or existing.get("model"),
                "reasoning_effort": reasoning_effort or existing.get("reasoning_effort"),
                "created_at": existing.get("created_at") or now,
                "updated_at": now,
                "turn_count": int(existing.get("turn_count") or 0),
            }
            self._sessions[key] = entry
            self._save_locked()
            return dict(entry)

    def record_turn(
        self,
        name: str,
        thread_id: str,
        *,
        cwd: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        key = name.strip()
        now = self._now_iso()
        with self._lock:
            existing = self._sessions.get(key) or {}
            entry = {
                "name": key,
                "thread_id": thread_id,
                "role": existing.get("role") or "",
                "cwd": cwd or existing.get("cwd") or "",
                "model": model or existing.get("model"),
                "reasoning_effort": reasoning_effort or existing.get("reasoning_effort"),
                "created_at": existing.get("created_at") or now,
                "updated_at": now,
                "turn_count": int(existing.get("turn_count") or 0) + 1,
            }
            self._sessions[key] = entry
            self._save_locked()
            return dict(entry)

    def remove(self, name: str) -> bool:
        key = name.strip()
        with self._lock:
            removed = self._sessions.pop(key, None) is not None
            if removed:
                self._save_locked()
            return removed
