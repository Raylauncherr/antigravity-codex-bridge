"""Local zero-dependency Antigravity <-> Official OpenAI Codex MCP Bridge."""

from bridge.__version__ import __version__
from bridge.client import CodexBridgeClient
from bridge.discovery import find_codex_exe, read_codex_defaults
from bridge.git_audit import compute_git_delta, get_git_status_map
from bridge.sessions import SessionRegistry
from bridge.telemetry import TelemetryStore

__all__ = [
    "__version__",
    "CodexBridgeClient",
    "SessionRegistry",
    "TelemetryStore",
    "find_codex_exe",
    "read_codex_defaults",
    "get_git_status_map",
    "compute_git_delta",
]
