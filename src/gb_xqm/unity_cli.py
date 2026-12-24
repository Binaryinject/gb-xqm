"""Unity CLI wrappers returning compact structured results (no Computer Use)."""

from __future__ import annotations

import json
import time
from pathlib import Path

from .common import detect_unity_assets_root, find_unity, run_process, truncate_text


def find_unity_project_dir(checkout: Path) -> Path:
    assets = detect_unity_assets_root(checkout)
    if assets.name.lower() == "assets":
        return assets.parent
    return checkout


def _parse_json_or_text(raw: str) -> dict | str:
    s = (raw or "").strip()
    if not s:
        return {}
    try:
        return json.loads(s)
    except ValueError:
        text, _ = truncate_text(s, 8_000)
        return text


def _is_compile_finished(s_rc: int, parsed: dict | str) -> bool:
    """Return True when Unity CLI reports script compilation has finished."""
    if s_rc != 0:
        return False
    if isinstance(parsed, dict):
        for key in ("compiling", "isCompiling", "is_compiling"):
            if key in parsed:
                return not bool(parsed[key])
        status_val = str(parsed.get("status") or parsed.get("state") or "").strip().lower()
        if status_val in {"idle", "completed", "complete", "succeeded", "failed", "error", "done"}:
            return True
        if status_val in {"compiling", "running", "in_progress", "in progress", "pending"}:
            return False
    low = (json.dumps(parsed, ensure_ascii=False) if isinstance(parsed, dict) else str(parsed)).lower()
    if "\"compiling\": true" in low or "in progress" in low or "compiling..." in low:
        return False
    return any(tok in low for tok in ("\"compiling\": false", "completed", "succeeded", "idle"))


def unity_compile_impl(
    projects,
    *,
    wait_seconds: int = 90,
    poll_interval: float = 2.0,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    unity_bin = find_unity()
    if not unity_bin:
        raise FileNotFoundError("Unity CLI not found. Install Unity CLI or set GB_XQM_UNITY_BIN.")
    _, _, checkout = projects.select(project, worktree)
    proj_dir = find_unity_project_dir(checkout)

    rc, out, err, timed_out = run_process(
        [unity_bin, "command", "script", "recompile"],
        cwd=proj_dir, timeout=30.0,
    )
    if timed_out:
        raise TimeoutError("`unity command script recompile` timed out.")

    start = time.monotonic()
    deadline = start + max(5, min(int(wait_seconds), 180))
    last_status = _parse_json_or_text(out)
    max_interval = max(0.8, min(poll_interval, 5.0))
    delay = 0.8
    while time.monotonic() < deadline:
        s_rc, s_out, s_err, s_to = run_process(
            [unity_bin, "command", "script", "recompile_status"],
            cwd=proj_dir, timeout=15.0,
        )
        if not s_to:
            parsed = _parse_json_or_text(s_out or s_err)
            last_status = parsed
            if _is_compile_finished(s_rc, parsed):
                break
        time.sleep(delay)
        delay = min(max_interval, round(delay * 1.25, 2))

    return {
        "unity_project": str(proj_dir),
        "trigger_exit_code": rc,
        "trigger_stderr": err.strip()[:1000],
        "elapsed_seconds": round(time.monotonic() - start, 2),
        "status": last_status,
    }


def unity_test_impl(
    projects,
    *,
    mode: str = "EditMode",
    filter_name: str = "EBGame.Core.Tests",
    filter_type: str = "assembly",
    timeout_seconds: float = 180.0,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    if mode not in {"EditMode", "PlayMode"}:
        raise ValueError("`mode` must be 'EditMode' or 'PlayMode'.")
    if filter_type not in {"assembly", "class", "method", "category"}:
        raise ValueError("`filter_type` must be 'assembly', 'class', 'method', or 'category'.")
    unity_bin = find_unity()
    if not unity_bin:
        raise FileNotFoundError("Unity CLI not found. Install Unity CLI or set GB_XQM_UNITY_BIN.")
    _, _, checkout = projects.select(project, worktree)
    proj_dir = find_unity_project_dir(checkout)

    argv = [unity_bin, "command", "test", "run", "--mode", mode]
    if filter_name:
        argv.extend(["--filter", filter_name, "--filter-type", filter_type])

    start = time.monotonic()
    rc, out, err, timed_out = run_process(argv, cwd=proj_dir, timeout=max(15.0, min(timeout_seconds, 300.0)))
    if timed_out:
        return {
            "unity_project": str(proj_dir),
            "mode": mode,
            "filter": filter_name,
            "timed_out": True,
            "elapsed_seconds": round(time.monotonic() - start, 2),
            "stdout_tail": out[-4000:],
            "stderr_tail": err[-2000:],
        }
    parsed = _parse_json_or_text(out)
    return {
        "unity_project": str(proj_dir),
        "mode": mode,
        "filter": filter_name,
        "filter_type": filter_type,
        "exit_code": rc,
        "elapsed_seconds": round(time.monotonic() - start, 2),
        "result": parsed,
        "stderr": err.strip()[:1500],
    }
