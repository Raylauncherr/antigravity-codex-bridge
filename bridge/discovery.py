"""Local official OpenAI Codex binary discovery and non-sensitive defaults reader.

Security guarantees:
- Only reads `~/.codex/config.toml` (model/reasoning defaults & WindowsApps path)
  and `~/.codex/models_cache.json` (model metadata).
- Never reads `auth.json`, cookies, OAuth tokens, keychains, or credentials.
- Zero network modules or external HTTP calls.
"""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib
from typing import Any


_WINDOWS_APPX_RE = re.compile(
    r"([A-Za-z]:[\\/]+Program Files[\\/]+WindowsApps[\\/]+OpenAI\.Codex_[^\\/\"']+)",
    re.IGNORECASE,
)
_VERSION_RE = re.compile(r"(\d+(?:\.\d+)+)")


def _parse_version_tuple(text: str) -> tuple[int, ...]:
    match = _VERSION_RE.search(text)
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def _query_appx_install_location() -> str | None:
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-AppxPackage OpenAI.Codex).InstallLocation",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    location = proc.stdout.strip()
    return location or None


def _extract_windowsapps_root_from_config(config_path: Path) -> str | None:
    if not config_path.is_file():
        return None
    try:
        raw = config_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = _WINDOWS_APPX_RE.search(raw)
    if not match:
        return None
    return os.path.normpath(match.group(1))


def find_codex_exe(
    explicit_path: str | None = None,
    *,
    config_path: Path | None = None,
    appx_location_fn: Any = _query_appx_install_location,
) -> str:
    """Resolve the local official OpenAI Codex binary path."""
    candidates: list[str] = []

    if explicit_path:
        candidates.append(explicit_path)

    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)

    if sys.platform == "win32":
        cfg_file = config_path or (Path.home() / ".codex" / "config.toml")
        cfg_root = _extract_windowsapps_root_from_config(cfg_file)
        if cfg_root:
            candidates.append(str(Path(cfg_root) / "app" / "resources" / "codex.exe"))

        appx_root = appx_location_fn()
        if appx_root:
            candidates.append(str(Path(appx_root) / "app" / "resources" / "codex.exe"))

        glob_hits = glob.glob(r"C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe")
        candidates.extend(sorted(glob_hits, key=_parse_version_tuple, reverse=True))
        candidates.append(str(Path.home() / ".codex" / ".sandbox-bin" / "codex.exe"))

    which_bin = shutil.which("codex")
    if which_bin:
        candidates.append(which_bin)

    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return os.path.normpath(candidate)

    raise FileNotFoundError(
        "Unable to locate official Codex binary. Install OpenAI Codex or set CODEX_BIN."
    )


def read_codex_defaults(codex_home: Path | None = None) -> dict[str, Any]:
    """Read default model, reasoning effort, and cached model metadata from ~/.codex."""
    base = codex_home or (Path.home() / ".codex")
    config_path = base / "config.toml"
    cache_path = base / "models_cache.json"

    defaults: dict[str, Any] = {
        "default_model": None,
        "default_reasoning_effort": None,
        "service_tier": None,
        "cached_models": {},
    }

    if config_path.is_file():
        try:
            parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
            defaults["default_model"] = parsed.get("model")
            defaults["default_reasoning_effort"] = parsed.get("model_reasoning_effort")
            defaults["service_tier"] = parsed.get("service_tier")
        except (OSError, tomllib.TOMLDecodeError):
            pass

    if cache_path.is_file():
        try:
            cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
            for item in cache_data.get("models", []):
                slug = item.get("slug")
                if not slug:
                    continue
                defaults["cached_models"][slug] = {
                    "slug": slug,
                    "display_name": item.get("display_name") or slug,
                    "description": item.get("description") or "",
                    "default_reasoning_level": item.get("default_reasoning_level"),
                    "supported_reasoning_levels": [
                        lvl.get("effort")
                        for lvl in (item.get("supported_reasoning_levels") or [])
                        if lvl.get("effort")
                    ],
                }
        except (OSError, ValueError):
            pass

    return defaults
