"""Read-only local Git workspace delta auditor."""

from __future__ import annotations

import hashlib
from pathlib import Path
import stat
import subprocess
from typing import Any


_MAX_HASH_BYTES = 2 * 1024 * 1024
_FileFingerprint = tuple[int, int, str | None]
_GitStatusMap = dict[str, tuple[str, _FileFingerprint | None]]


def _run_git(cwd: str, args: list[str], timeout_sec: float = 10.0) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", cwd, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _file_fingerprint(path: Path) -> _FileFingerprint | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISDIR(info.st_mode):
        return None

    digest = None
    if stat.S_ISREG(info.st_mode) and info.st_size <= _MAX_HASH_BYTES:
        try:
            with path.open("rb") as stream:
                content = stream.read(_MAX_HASH_BYTES + 1)
            if len(content) <= _MAX_HASH_BYTES:
                digest = hashlib.sha1(content, usedforsecurity=False).hexdigest()
        except OSError:
            pass
    return info.st_mtime_ns, info.st_size, digest


def _git_root(cwd: str) -> str | None:
    probe = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    return probe.stdout.rstrip("\n") if probe and probe.returncode == 0 else None


class GitSnapshot(dict):
    head: str | None = None


def get_git_status_map(cwd: str) -> _GitStatusMap | None:
    """Snapshot repo-relative dirty paths before a Codex turn."""
    root = _git_root(cwd)
    if root is None:
        return None
    status_proc = _run_git(root, ["status", "--porcelain", "-uall", "-z"])
    if status_proc is None or status_proc.returncode != 0:
        return None

    result = GitSnapshot()
    head = _run_git(root, ["rev-parse", "--verify", "HEAD"])
    result.head = head.stdout.strip() if head and head.returncode == 0 else None
    entries = iter(status_proc.stdout.split("\0"))
    for line in entries:
        if len(line) < 4:
            continue
        code = line[:2]
        path = line[3:]
        if "R" in code or "C" in code:
            next(entries, None)
        result[path] = (code, _file_fingerprint(Path(root) / path))
    return result


def compute_git_delta(
    cwd: str,
    before_map: _GitStatusMap | dict[str, str] | None,
) -> dict[str, Any]:
    """Compare git status before and after a Codex turn."""
    if before_map is None:
        return {"is_git_repo": False, "changed_files": [], "diff_stat": ""}

    after_map = get_git_status_map(cwd)
    if after_map is None:
        return {"is_git_repo": False, "changed_files": [], "diff_stat": ""}

    changed_files: list[dict[str, str]] = []
    for path, after_status in sorted(after_map.items()):
        after_code, _ = after_status
        previous = before_map.get(path)
        if previous != (after_code if isinstance(previous, str) else after_status):
            changed_files.append({"path": path, "status": after_code.strip() or after_code})

    for path in sorted(before_map):
        if path not in after_map:
            changed_files.append({"path": path, "status": "reverted_or_committed"})

    head_before = getattr(before_map, "head", None)
    head_after = getattr(after_map, "head", None)
    known_paths = {item["path"] for item in changed_files}
    if head_before and head_after and head_before != head_after:
        committed = _run_git(cwd, ["diff", "--name-only", "-z", head_before, head_after])
        if committed and committed.returncode == 0:
            for path in committed.stdout.split("\0"):
                if path and path not in known_paths:
                    changed_files.append({"path": path, "status": "committed"})

    changed_paths = [item["path"] for item in changed_files if item["status"] != "??"]
    root = _git_root(cwd) if changed_paths else None
    diff_proc = (
        _run_git(
            root,
            ["--literal-pathspecs", "diff", "--stat", *([head_before] if head_before else ["--cached"]), "--", *changed_paths],
        )
        if root
        else None
    )
    diff_stat = diff_proc.stdout.strip() if diff_proc and diff_proc.returncode == 0 else ""

    return {
        "is_git_repo": True,
        "changed_files": changed_files,
        "diff_stat": diff_stat,
    }
