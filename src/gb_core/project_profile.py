"""Lightweight project profile detection and default ripgrep ignore globs."""

from __future__ import annotations

from pathlib import Path

BASE_IGNORE_GLOBS: tuple[str, ...] = (
    "!.git", "!.git/**",
    "!.svn", "!.svn/**",
    "!.hg", "!.hg/**",
    "!tmp", "!tmp/**", "!**/tmp/**",
    "!output", "!output/**",
    "!.idea", "!.idea/**",
    "!.vs", "!.vs/**",
    "!.workbuddy", "!.workbuddy/**",
)

PROFILE_IGNORE_GLOBS: dict[str, tuple[str, ...]] = {
    "unity": (
        "!Library", "!Library/**", "!**/Library/**",
        "!Temp", "!Temp/**", "!**/Temp/**",
        "!obj", "!obj/**", "!**/obj/**",
        "!Logs", "!Logs/**", "!**/Logs/**",
        "!UserSettings", "!UserSettings/**", "!**/UserSettings/**",
        "!Bundles", "!Bundles/**", "!**/Bundles/**",
        "!HotUpdateBaselines", "!HotUpdateBaselines/**", "!**/HotUpdateBaselines/**",
        "!RuntimeLightbakerCache", "!RuntimeLightbakerCache/**", "!**/RuntimeLightbakerCache/**",
    ),
    "node": (
        "!node_modules", "!node_modules/**", "!**/node_modules/**",
        "!dist", "!dist/**", "!**/dist/**",
        "!build", "!build/**", "!**/build/**",
        "!.next", "!.next/**", "!**/.next/**",
        "!.turbo", "!.turbo/**", "!**/.turbo/**",
        "!coverage", "!coverage/**", "!**/coverage/**",
    ),
    "python": (
        "!.venv", "!.venv/**", "!**/.venv/**",
        "!venv", "!venv/**", "!**/venv/**",
        "!__pycache__", "!__pycache__/**", "!**/__pycache__/**",
        "!.pytest_cache", "!.pytest_cache/**",
        "!.mypy_cache", "!.mypy_cache/**",
        "!dist", "!dist/**", "!build", "!build/**",
    ),
    "rust": (
        "!target", "!target/**", "!**/target/**",
    ),
    "go": (
        "!vendor", "!vendor/**",
    ),
}


def detect_project_profile(root: str | Path) -> set[str]:
    """Detect VCS and language/engine profiles present at `root`."""
    base = Path(root)
    profiles: set[str] = set()
    if not base.is_dir():
        return profiles

    if (base / ".git").exists():
        profiles.add("git")
    if (base / ".svn").exists():
        profiles.add("svn")

    if (base / "ProjectSettings" / "ProjectVersion.txt").is_file() or (
        (base / "Assets").is_dir() and (base / "ProjectSettings").is_dir()
    ):
        profiles.add("unity")
    if (base / "package.json").is_file():
        profiles.add("node")
    if (base / "pyproject.toml").is_file() or (base / "requirements.txt").is_file() or (base / "setup.py").is_file():
        profiles.add("python")
    if (base / "Cargo.toml").is_file():
        profiles.add("rust")
    if (base / "go.mod").is_file():
        profiles.add("go")
    return profiles


def ignore_globs_for_profile(profiles: set[str] | frozenset[str] | None = None) -> tuple[str, ...]:
    """Return deduplicated ripgrep ignore globs for the given project profiles."""
    seen: dict[str, None] = {}
    for g in BASE_IGNORE_GLOBS:
        seen[g] = None
    active = profiles if profiles is not None else set(PROFILE_IGNORE_GLOBS.keys())
    for name in sorted(active):
        for g in PROFILE_IGNORE_GLOBS.get(name, ()):
            seen[g] = None
    return tuple(seen.keys())
