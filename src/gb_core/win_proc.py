"""Windows-safe hidden subprocess helpers (zero dependency on gb_xqm)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Mapping, Sequence


def win_creationflags() -> int:
    """Return CREATE_NO_WINDOW on Windows, else 0."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def hidden_startupinfo() -> subprocess.STARTUPINFO | None:
    """Return STARTUPINFO with STARTF_USESHOWWINDOW + SW_HIDE on Windows."""
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
    si.wShowWindow = 0  # SW_HIDE
    return si


def build_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build a non-interactive child process environment."""
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if extra:
        env.update(extra)
    return env


def run_process(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    timeout: float = 30.0,
    env: Mapping[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a subprocess hidden on Windows with captured stdout/stderr."""
    return subprocess.run(
        list(argv),
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else build_env(),
        input=input_bytes,
        stdin=subprocess.DEVNULL if input_bytes is None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
        startupinfo=hidden_startupinfo(),
        creationflags=win_creationflags(),
    )
