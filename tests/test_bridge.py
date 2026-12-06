"""Unit and security-boundary tests for the local Antigravity-Codex Bridge."""

from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge.sessions import SessionRegistry
from bridge.telemetry import TelemetryStore
import install
import run_server


FORBIDDEN_NET_MODULES = {
    "urllib",
    "urllib3",
    "http",
    "requests",
    "httpx",
    "aiohttp",
    "socket",
    "websocket",
    "websockets",
    "ftplib",
    "smtplib",
}


class TestSecurityBoundaries(unittest.TestCase):
    def test_no_network_imports_in_python_source(self) -> None:
        py_files = [ROOT / "run_server.py", ROOT / "install.py", *(ROOT / "bridge").glob("*.py")]
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, FORBIDDEN_NET_MODULES, f"Forbidden import {top} in {path}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, FORBIDDEN_NET_MODULES, f"Forbidden from-import {top} in {path}")

    def test_no_external_urls_or_network_apis_in_ui(self) -> None:
        for html_file in (ROOT / "ui").glob("*.html"):
            text = html_file.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"https?://", f"Unexpected external URL in {html_file}")
            self.assertNotRegex(text, r"\bfetch\s*\(|XMLHttpRequest|WebSocket|sendBeacon", f"Network API in {html_file}")


class TestSessionRegistryAndTelemetry(unittest.TestCase):
    def test_named_session_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg_path = Path(td) / "sessions.json"
            reg = SessionRegistry(reg_path)
            reg.bind("工程推进", "thr_main_001", cwd=r"D:\Workspace", role="主线迭代")
            reg.record_turn("工程推进", "thr_main_001", model="gpt-5-codex", reasoning_effort="high")

            reloaded = SessionRegistry(reg_path)
            self.assertEqual(reloaded.resolve_thread_id("工程推进"), "thr_main_001")
            entry = reloaded.get("工程推进")
            self.assertIsNotNone(entry)
            assert entry is not None
            self.assertEqual(entry["turn_count"], 1)
            self.assertTrue(reloaded.remove("工程推进"))
            self.assertIsNone(reloaded.resolve_thread_id("工程推进"))

    def test_telemetry_local_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TelemetryStore(Path(td) / "telemetry.jsonl")
            cid = store.start_call(
                tool="codex_run_task",
                model="gpt-5-codex",
                reasoning_effort="medium",
                sandbox="workspace-write",
                cwd=td,
                prompt="测试任务",
                session_name="工程推进",
            )
            store.record_step(cid, "fileChange", "修改文件")
            store.finish_call(cid, status="completed", duration_ms=1200, token_usage={"total_tokens": 500})
            snap = store.get_snapshot()
            self.assertEqual(snap["stats"]["total_calls"], 1)
            self.assertEqual(snap["stats"]["total_tokens"], 500)
            self.assertEqual(snap["history"][0]["session_name"], "工程推进")

    def test_mcp_protocol_lists(self) -> None:
        res_tools = run_server.handle_message(None, {"method": "tools/list"})  # type: ignore[arg-type]
        names = {t["name"] for t in res_tools["tools"]}
        self.assertIn("codex_run_task", names)
        self.assertIn("codex_manage_sessions", names)
        self.assertIn("codex_discover_threads", names)
        self.assertIn("codex_open_monitor", names)
        self.assertIn("codex_open_status", names)

        res_html = run_server.handle_message(None, {"method": "resources/read", "params": {"uri": run_server.DASHBOARD_URI}})  # type: ignore[arg-type]
        self.assertIn("Codex 控制台", res_html["contents"][0]["text"])

    def test_auto_release_flag_defaults_on_and_releases_when_idle(self) -> None:
        from bridge.client import CodexBridgeClient
        with tempfile.TemporaryDirectory() as td:
            c = CodexBridgeClient(data_dir=Path(td))
            self.assertTrue(c.auto_release)
            self.assertFalse(c._release_if_idle())  # no proc running -> False safely


class TestInstaller(unittest.TestCase):
    def test_install_preserves_existing_servers_and_uninstalls_cleanly(self) -> None:
        import json
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config" / "mcp_config.json"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(
                json.dumps({"mcpServers": {"other-tool": {"command": "node", "args": ["a.js"]}}}),
                encoding="utf-8",
            )

            res = install.install_to_config(cfg, log_content=False)
            self.assertTrue(Path(res["backup_path"]).is_file())
            data = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertIn("other-tool", data["mcpServers"])
            self.assertIn("local-codex", data["mcpServers"])
            self.assertEqual(data["mcpServers"]["local-codex"]["env"]["CODEX_BRIDGE_LOG_CONTENT"], "0")

            un = install.uninstall_from_config(cfg)
            self.assertTrue(un["removed"])
            after = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertIn("other-tool", after["mcpServers"])
            self.assertNotIn("local-codex", after["mcpServers"])

    def test_dry_run_does_not_write_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "mcp_config.json"
            res = install.install_to_config(cfg, dry_run=True)
            self.assertTrue(res["dry_run"])
            self.assertFalse(cfg.exists())


if __name__ == "__main__":
    unittest.main()
