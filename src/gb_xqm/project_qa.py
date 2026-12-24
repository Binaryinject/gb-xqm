"""Project knowledge index wrapper and Unity/ProjectXQM preflight linter."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .common import find_system_python, resolve_inside, run_process, truncate_text

_LINQ_IMPORT_RE = re.compile(r"^\s*using\s+System\.Linq\s*;", re.MULTILINE)
_LINQ_CALL_RE = re.compile(r"\bEnumerable\.")
_TARGET_TEX_RE = re.compile(r"\.targetTexture\s*=\s*(?!null\b)[^;]+;")
_ASSET_SKIP_EXTS = frozenset({".meta", ".tmp", ".bak", ".log"})
_INDEX_CACHE: dict[tuple, dict] = {}


def project_index_impl(
    projects,
    *,
    query: str,
    paths: list[str] | None = None,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    _, _, checkout = projects.select(project, worktree)
    script = resolve_inside(projects, checkout, ".agents/workflows/index.py")
    if not script.is_file():
        raise FileNotFoundError(f"Index script not found: {script}")
    norm_paths = tuple(sorted(resolve_inside(projects, checkout, p).relative_to(checkout).as_posix() for p in (paths or [])[:20]))
    routes = checkout / ".agents" / "workflows" / "routes.json"
    stamp = (
        str(checkout.resolve()),
        query.strip(),
        norm_paths,
        script.stat().st_mtime,
        routes.stat().st_mtime if routes.is_file() else 0.0,
    )
    cached = _INDEX_CACHE.get(stamp)
    if cached is not None:
        return {**cached, "cached": True}

    py_bin = find_system_python()
    if not py_bin:
        raise FileNotFoundError("Python executable not found for project_index. Set GB_XQM_PYTHON_BIN.")
    argv = [py_bin, str(script), query]
    for p in norm_paths:
        argv.extend(["--path", p])
    argv.append("--json")
    rc, out, err, timed_out = run_process(argv, cwd=checkout, timeout=20.0)
    if timed_out:
        raise TimeoutError("project_index timed out after 20s.")
    if rc != 0:
        raise ValueError(f"index.py failed (exit {rc}): {(err or out)[:500]}")
    try:
        data = json.loads(out)
        res = {"checkout": str(checkout), "result": data}
    except ValueError:
        text, cut = truncate_text(out, 16_000)
        res = {"checkout": str(checkout), "raw": text, "truncated": cut}
    if len(_INDEX_CACHE) > 64:
        _INDEX_CACHE.clear()
    _INDEX_CACHE[stamp] = res
    return {**res, "cached": False}


def _check_file(checkout: Path, target: Path) -> list[dict]:
    issues: list[dict] = []
    rel = target.relative_to(checkout).as_posix()
    in_assets = "/assets/" in ("/" + rel.lower())
    ext = target.suffix.lower()

    if ext == ".meta":
        owner = Path(str(target)[:-5])
        if in_assets and not owner.exists():
            issues.append({"path": rel, "rule": "orphan-meta", "severity": "error", "message": "Meta file has no matching asset/folder."})
        return issues

    if in_assets and ext not in _ASSET_SKIP_EXTS:
        meta = Path(str(target) + ".meta")
        if not meta.exists():
            issues.append({"path": rel, "rule": "missing-meta", "severity": "error", "message": "Unity asset/script is missing its .meta file."})

    if not target.is_file() or ext not in {".cs", ".md", ".json", ".asmdef", ".shader", ".hlsl", ".txt"}:
        return issues

    try:
        raw = target.read_bytes()
    except OSError as exc:
        issues.append({"path": rel, "rule": "read-error", "severity": "error", "message": str(exc)})
        return issues

    if len(raw) > 4 * 1024 * 1024:
        return issues

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        issues.append({"path": rel, "rule": "invalid-utf8", "severity": "error", "message": f"Invalid UTF-8 byte sequence: {exc}"})
        return issues

    if ext == ".cs":
        is_test = "/tests/" in ("/" + rel.lower())
        is_editor = "/editor/" in ("/" + rel.lower())
        if not is_test and not is_editor:
            m = _LINQ_IMPORT_RE.search(text)
            if m:
                ln = text.count("\n", 0, m.start()) + 1
                issues.append({
                    "path": rel, "line": ln, "rule": "prefer-zlinq", "severity": "warning",
                    "message": "Found `using System.Linq;`. ProjectXQM runtime code should prefer ZLinq (`AsValueEnumerable()`).",
                })
            m2 = _LINQ_CALL_RE.search(text)
            if m2:
                ln = text.count("\n", 0, m2.start()) + 1
                issues.append({
                    "path": rel, "line": ln, "rule": "avoid-enumerable", "severity": "warning",
                    "message": "Found `Enumerable.` call. Prefer ZLinq in runtime code.",
                })
        for m3 in _TARGET_TEX_RE.finditer(text):
            ln = text.count("\n", 0, m3.start()) + 1
            issues.append({
                "path": rel, "line": ln, "rule": "check-target-texture", "severity": "warning",
                "message": "Non-null `targetTexture` assignment detected. Ensure chess performance cameras stay direct-to-screen.",
            })
    return issues


def project_lint_impl(
    projects,
    *,
    paths: list[str] | None = None,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    _, _, checkout = projects.select(project, worktree)
    targets: list[Path] = []
    source = "explicit"
    if paths:
        for p in paths[:200]:
            targets.append(resolve_inside(projects, checkout, p))
    else:
        # Auto-inspect modified/added files from `svn status`.
        from .svn_tools import svn_read_impl
        source = "svn-status"
        st = svn_read_impl(projects, action="status", project=project, worktree=worktree)
        for item in (st.get("entries") or [])[:200]:
            p_str = item.get("path")
            if not p_str:
                continue
            try:
                targets.append(resolve_inside(projects, checkout, p_str))
            except (PermissionError, ValueError):
                continue

    issues: list[dict] = []
    for t in targets:
        issues.extend(_check_file(checkout, t))

    errors = sum(1 for i in issues if i["severity"] == "error")
    warnings = sum(1 for i in issues if i["severity"] == "warning")
    return {
        "checkout": str(checkout),
        "source": source,
        "checked_count": len(targets),
        "error_count": errors,
        "warning_count": warnings,
        "issues": issues[:200],
    }


def batch_verify_impl(
    projects,
    *,
    paths: list[str] | None = None,
    include_openspec: bool = False,
    output_mode: str = "compact",
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    """Compact read-only preflight check: svn status + project_lint (+ optional openspec validate)."""
    from .svn_tools import svn_read_impl
    t0 = time.perf_counter()
    _, _, checkout = projects.select(project, worktree)
    checks: list[dict] = []
    compact = (output_mode != "full")

    # 1. SVN status
    changed_paths: list[str] = []
    try:
        st = svn_read_impl(projects, action="status", paths=paths, project=project, worktree=worktree)
        entries = st.get("entries") or []
        changed_paths = [e["path"] for e in entries if e.get("path")]
        item = {"check": "svn_status", "ok": True, "summary": f"PASS ({len(entries)} changed/untracked)"}
        if not compact or entries:
            item["entries"] = entries[:40]
        checks.append(item)
    except Exception as exc:
        checks.append({"check": "svn_status", "ok": False, "summary": f"FAIL: {str(exc)[:200]}"})

    # 2. Project lint on explicit paths or changed paths
    lint_targets = paths if paths else (changed_paths or None)
    if lint_targets:
        try:
            lint = project_lint_impl(projects, paths=lint_targets, project=project, worktree=worktree)
            errs, warns = lint["error_count"], lint["warning_count"]
            ok = errs == 0
            item = {
                "check": "project_lint",
                "ok": ok,
                "summary": f"{'PASS' if ok else 'FAIL'} ({lint['checked_count']} files, {errs} errors, {warns} warnings)",
            }
            if not compact or errs or warns:
                item["issues"] = lint["issues"][:40]
            checks.append(item)
        except Exception as exc:
            checks.append({"check": "project_lint", "ok": False, "summary": f"FAIL: {str(exc)[:200]}"})
    else:
        checks.append({"check": "project_lint", "ok": True, "summary": "PASS (no changed files)"})

    # 3. Optional openspec validate
    if include_openspec:
        from .ai_env import xqm_openspec_impl
        try:
            os_res = xqm_openspec_impl(projects, action="validate", project=project, worktree=worktree)
            ok = os_res.get("exit_code") == 0
            item = {"check": "openspec_validate", "ok": ok, "summary": f"{'PASS' if ok else 'FAIL'} (exit {os_res.get('exit_code')})"}
            if not compact or not ok:
                item["stdout"] = (os_res.get("stdout") or "")[:3000]
                item["stderr"] = (os_res.get("stderr") or "")[:1000]
            checks.append(item)
        except Exception as exc:
            checks.append({"check": "openspec_validate", "ok": False, "summary": f"FAIL: {str(exc)[:200]}"})

    return {
        "checkout": str(checkout),
        "all_ok": all(c["ok"] for c in checks),
        "total_ms": round((time.perf_counter() - t0) * 1000, 1),
        "output_mode": output_mode,
        "checks": checks,
    }
