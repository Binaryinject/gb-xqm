"""Shared helpers for CLI discovery, safe path handling, ignore rules, and subprocess execution."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Iterable

MAX_SEARCH_FILE_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_CHARS = 24_000
MAX_REGEX_LINE_CHARS = 32_768
REGEX_TIMEOUT_SECONDS = 8.0

# Always skipped even with include_ignored=True (VCS internals).
VCS_DIR_NAMES = frozenset({".git", ".svn", ".hg"})

# Default ignore globs for Unity + SVN + ProjectXQM-like workspaces.
DEFAULT_IGNORE_GLOBS: tuple[str, ...] = (
    "!.git", "!.git/**",
    "!.svn", "!.svn/**",
    "!.hg", "!.hg/**",
    "!tmp", "!tmp/**",
    "!**/tmp/**",
    "!output", "!output/**",
    "!Library", "!Library/**",
    "!**/Library/**",
    "!Temp", "!Temp/**",
    "!**/Temp/**",
    "!obj", "!obj/**",
    "!**/obj/**",
    "!Logs", "!Logs/**",
    "!**/Logs/**",
    "!UserSettings", "!UserSettings/**",
    "!**/UserSettings/**",
    "!Bundles", "!Bundles/**",
    "!**/Bundles/**",
    "!HotUpdateBaselines", "!HotUpdateBaselines/**",
    "!**/HotUpdateBaselines/**",
    "!RuntimeLightbakerCache", "!RuntimeLightbakerCache/**",
    "!**/RuntimeLightbakerCache/**",
    "!node_modules", "!node_modules/**",
    "!**/node_modules/**",
    "!.idea", "!.idea/**",
    "!.workbuddy", "!.workbuddy/**",
    "!.vs", "!.vs/**",
)

BINARY_EXTS: tuple[str, ...] = (
    "png", "jpg", "jpeg", "gif", "webp", "bmp", "ico", "dds", "tga", "psd", "exr", "hdr",
    "mp3", "wav", "ogg", "flac", "bank", "fsb", "mp4", "mov", "avi", "mkv",
    "zip", "7z", "tar", "gz", "bz2", "xz", "rar", "unitypackage", "assetbundle",
    "exe", "dll", "pdb", "so", "dylib", "lib", "a", "o", "pyc", "pyo", "whl",
    "ttf", "otf", "woff", "woff2", "pdf", "fbx", "blend",
    "sqlite", "sqlite3", "db", "bin", "wasm", "bytes",
)


def _win_creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def hidden_startupinfo() -> subprocess.STARTUPINFO | None:
    """Return STARTUPINFO with STARTF_USESHOWWINDOW + SW_HIDE on Windows."""
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
    si.wShowWindow = 0  # SW_HIDE
    return si


def build_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return env


def _first_existing(candidates: Iterable[str | Path | None]) -> str | None:
    for item in candidates:
        if not item:
            continue
        p = Path(item)
        if p.is_file():
            return str(p)
        found = shutil.which(str(item))
        if found:
            return found
    return None


def find_rg() -> str | None:
    local_app = os.environ.get("LOCALAPPDATA", "")
    winget_hits: list[Path] = []
    if local_app:
        pkg_dir = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if pkg_dir.is_dir():
            winget_hits = sorted(pkg_dir.glob("BurntSushi.ripgrep*/**/rg.exe"), reverse=True)
    return _first_existing([
        os.environ.get("GB_XQM_RG_BIN"),
        os.environ.get("GEMINI_RG_BIN"),
        shutil.which("rg"),
        *winget_hits,
    ])


def find_svn() -> str | None:
    return _first_existing([
        os.environ.get("GB_XQM_SVN_BIN"),
        shutil.which("svn"),
        r"C:\Program Files\TortoiseSVN\bin\svn.exe",
        r"C:\Program Files\SlikSvn\bin\svn.exe",
    ])


def find_unity() -> str | None:
    local_app = os.environ.get("LOCALAPPDATA", "")
    default_win = Path(local_app) / "Unity" / "bin" / "unity.exe" if local_app else None
    default_mac = Path.home() / ".unity" / "bin" / "unity"
    return _first_existing([
        os.environ.get("GB_XQM_UNITY_BIN"),
        shutil.which("unity"),
        default_win,
        default_mac,
    ])


def find_system_python() -> str | None:
    return _first_existing([
        os.environ.get("GB_XQM_PYTHON_BIN"),
        shutil.which("python"),
        shutil.which("python3"),
        r"C:\Program Files\Python314\python.exe",
        r"C:\Program Files\Python313\python.exe",
        r"C:\Program Files\Python312\python.exe",
    ])


def has_vcs_segment(parts: Iterable[str]) -> bool:
    return any(p.casefold() in VCS_DIR_NAMES for p in parts)


def validate_safe_rel(value: str) -> str:
    if not value or "\x00" in value:
        raise ValueError("Path must be non-empty and free of NUL characters.")
    if os.name == "nt":
        from gemini_bridge.platform_files import validate_windows_path
        validate_windows_path(value)
    return value


def resolve_inside(projects, checkout: Path, value: str) -> Path:
    validate_safe_rel(value)
    raw = Path(value)
    candidate = raw if raw.is_absolute() else (checkout / raw)
    if ".." in candidate.parts:
        raise PermissionError("Path traversal ('..') is not allowed.")
    canonical = projects.path(checkout, str(candidate))
    if not canonical.is_relative_to(checkout):
        raise PermissionError("Path must stay inside the selected checkout.")
    rel_parts = canonical.relative_to(checkout).parts
    if has_vcs_segment(rel_parts):
        raise PermissionError("VCS metadata directories (.git/.svn/.hg) are not accessible.")
    # Reject symlinks / reparse points at the leaf if it exists.
    try:
        info = canonical.lstat()
    except FileNotFoundError:
        return canonical
    if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
        raise PermissionError("Symlinks and reparse points are not allowed.")
    return canonical


def truncate_text(text: str, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n...(truncated {len(text) - limit} chars)...", True


def run_process(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float = 30.0,
    encoding: str = "utf-8",
    errors: str = "replace",
) -> tuple[int | None, str, str, bool]:
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            timeout=timeout,
            env=build_env(),
            startupinfo=hidden_startupinfo(),
            creationflags=_win_creationflags(),
        )
        return (
            proc.returncode,
            proc.stdout.decode(encoding, errors=errors),
            proc.stderr.decode(encoding, errors=errors),
            False,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode(encoding, errors=errors) if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode(encoding, errors=errors) if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return None, out, err, True


_EXT_GLOB_RE = re.compile(r"^\*\.([A-Za-z0-9_+-]+)$")
_BRACE_EXT_GLOB_RE = re.compile(r"^\*\.\{([A-Za-z0-9_+,\-\s]+)\}$")


def parse_extension_glob(glob_expr: str) -> list[str] | None:
    """Extract pure extension list from patterns like '*.cs' or '*.{cs,shader}'."""
    g = (glob_expr or "").strip()
    if not g or g == "*":
        return None
    m = _EXT_GLOB_RE.match(g)
    if m:
        return [m.group(1).lower()]
    m = _BRACE_EXT_GLOB_RE.match(g)
    if m:
        exts = [part.strip().lower() for part in m.group(1).split(",") if part.strip()]
        return exts or None
    return None


def is_excluded_by_bridge(path: Path) -> bool:
    try:
        from gemini_bridge.files import excluded
        return bool(excluded(path))
    except Exception:
        return False


def bridge_excluded_globs(checkout: Path) -> list[str]:
    globs: list[str] = []
    try:
        from gemini_bridge.files import excluded_roots
        roots = excluded_roots.get()
    except Exception:
        roots = ()
    for root in roots:
        if root.is_relative_to(checkout):
            rel = root.relative_to(checkout).as_posix()
            if rel and rel != ".":
                globs.extend([f"--glob=!{rel}", f"--glob=!{rel}/**"])
    return globs


def detect_unity_assets_root(checkout: Path) -> Path:
    """Return nested <checkout>/ProjectXQM/Assets or <checkout>/Assets when present."""
    direct = checkout / "Assets"
    if direct.is_dir():
        return direct
    for child in sorted(checkout.iterdir()):
        if child.is_dir() and not child.name.startswith(".") and (child / "Assets").is_dir():
            return child / "Assets"
    return checkout
