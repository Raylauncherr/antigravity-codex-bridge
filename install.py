"""Zero-dependency one-click installer for Antigravity MCP (`~/.gemini/config/mcp_config.json`).

Security guarantees:
- Pure Python 3.11+ standard library, zero network imports.
- Only touches the target `mcp_config.json` (with automatic `.bak` backup).
- Preserves all existing MCP servers and unrelated config keys.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any


SERVER_NAME_DEFAULT = "local-codex"
DEFAULT_CONFIG_PATH = Path.home() / ".gemini" / "config" / "mcp_config.json"
REPO_ROOT = Path(__file__).resolve().parent
SERVER_SCRIPT = REPO_ROOT / "run_server.py"


def build_server_entry(
    *,
    python_exe: str | None = None,
    server_script: Path | None = None,
    log_content: bool = True,
) -> dict[str, Any]:
    return {
        "command": python_exe or sys.executable,
        "args": [str((server_script or SERVER_SCRIPT).resolve())],
        "env": {
            "CODEX_BRIDGE_LOG_CONTENT": "1" if log_content else "0",
        },
    }


def load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {"mcpServers": {}}
    raw = config_path.read_text(encoding="utf-8").strip()
    if not raw:
        return {"mcpServers": {}}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {config_path}")
    return data


def save_config_atomic(config_path: Path, data: dict[str, Any], *, make_backup: bool = True) -> Path | None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    if make_backup and config_path.is_file():
        backup_path = config_path.with_name(config_path.name + ".bak")
        shutil.copy2(config_path, backup_path)
    tmp_path = config_path.with_name(config_path.name + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(config_path)
    return backup_path


def install_to_config(
    config_path: Path,
    *,
    server_name: str = SERVER_NAME_DEFAULT,
    python_exe: str | None = None,
    server_script: Path | None = None,
    log_content: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    data = load_config(config_path)
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    if not isinstance(servers, dict):
        raise ValueError(f"'mcpServers' in {config_path} must be a JSON object.")

    entry = build_server_entry(
        python_exe=python_exe,
        server_script=server_script,
        log_content=log_content,
    )
    servers[server_name] = entry

    backup_path: Path | None = None
    if not dry_run:
        backup_path = save_config_atomic(config_path, data)

    return {
        "action": "install",
        "config_path": str(config_path),
        "backup_path": str(backup_path) if backup_path else None,
        "server_name": server_name,
        "entry": entry,
        "dry_run": dry_run,
    }


def uninstall_from_config(
    config_path: Path,
    *,
    server_name: str = SERVER_NAME_DEFAULT,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not config_path.is_file():
        return {
            "action": "uninstall",
            "config_path": str(config_path),
            "server_name": server_name,
            "removed": False,
            "dry_run": dry_run,
        }
    data = load_config(config_path)
    servers = data.get("mcpServers")
    removed = isinstance(servers, dict) and (servers.pop(server_name, None) is not None)
    backup_path: Path | None = None
    if removed and not dry_run:
        backup_path = save_config_atomic(config_path, data)
    return {
        "action": "uninstall",
        "config_path": str(config_path),
        "backup_path": str(backup_path) if backup_path else None,
        "server_name": server_name,
        "removed": removed,
        "dry_run": dry_run,
    }


def run_doctor(python_exe: str, server_script: Path) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [python_exe, str(server_script), "--doctor"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    output = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode == 0, output


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 11):
        print("[ERROR] 需要 Python 3.11+（当前版本：" + sys.version.split()[0] + "）", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(
        description="一键将 Local Antigravity-Codex MCP Bridge 注册到 Antigravity 全局配置。"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Antigravity mcp_config.json 路径（默认：{DEFAULT_CONFIG_PATH}）",
    )
    parser.add_argument(
        "--name",
        default=SERVER_NAME_DEFAULT,
        help=f"注册到 mcpServers 的名称（默认：{SERVER_NAME_DEFAULT}）",
    )
    parser.add_argument(
        "--no-content-log",
        action="store_true",
        help="设置 CODEX_BRIDGE_LOG_CONTENT=0，禁止本地遥测落盘提示词和回复摘要。",
    )
    parser.add_argument("--uninstall", action="store_true", help="从 Antigravity 配置中移除本桥接服务。")
    parser.add_argument("--dry-run", action="store_true", help="仅预览将写入的配置，不修改文件。")
    parser.add_argument("--skip-doctor", action="store_true", help="跳过安装后的官方 Codex 连通性自检。")
    args = parser.parse_args(argv)

    if args.uninstall:
        result = uninstall_from_config(args.config, server_name=args.name, dry_run=args.dry_run)
        if result["removed"]:
            print(f"[OK] 已从 {result['config_path']} 移除 '{args.name}'。")
            if result["backup_path"]:
                print(f"[INFO] 原配置已备份至：{result['backup_path']}")
            print("请退出并重新打开 Antigravity 使变更生效。")
        else:
            print(f"[INFO] {result['config_path']} 中未找到 '{args.name}'，无需卸载。")
        return 0

    if not SERVER_SCRIPT.is_file():
        print(f"[ERROR] 未找到服务端入口文件：{SERVER_SCRIPT}", file=sys.stderr)
        return 1

    result = install_to_config(
        args.config,
        server_name=args.name,
        python_exe=sys.executable,
        server_script=SERVER_SCRIPT,
        log_content=not args.no_content_log,
        dry_run=args.dry_run,
    )

    if args.dry_run:
        print("[DRY-RUN] 将写入以下配置（未实际修改文件）：")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(f"[OK] 已将 '{args.name}' 写入 Antigravity 全局 MCP 配置：")
    print(f"     配置文件：{result['config_path']}")
    print(f"     Python  ：{result['entry']['command']}")
    print(f"     入口脚本：{result['entry']['args'][0]}")
    if result["backup_path"]:
        print(f"     自动备份：{result['backup_path']}")

    if not args.skip_doctor:
        print("\n[CHECK] 正在检测本机官方 Codex 环境与登录态...")
        ok, output = run_doctor(sys.executable, SERVER_SCRIPT)
        if ok:
            print("[OK] 官方 Codex 自检通过！")
            print("\n🎉 一键安装全部完成！现在只需【退出并重新打开 Antigravity】即可直接使用。")
            return 0
        print("[WARN] MCP 配置已成功写入，但官方 Codex 环境自检未通过：")
        if output:
            print(output)
        print("\n请先确认本机已安装官方 OpenAI Codex 并完成官方登录（codex login），")
        print("完成后【退出并重新打开 Antigravity】即可直接使用。")
        return 0

    print("\n🎉 配置已写入！现在只需【退出并重新打开 Antigravity】即可直接使用。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
