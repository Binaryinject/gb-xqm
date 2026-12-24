"""Fast multi-threaded ripgrep search tailored for Unity + SVN workspaces."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .common import (
    BINARY_EXTS,
    DEFAULT_IGNORE_GLOBS,
    MAX_REGEX_LINE_CHARS,
    MAX_SEARCH_FILE_BYTES,
    REGEX_TIMEOUT_SECONDS,
    bridge_excluded_globs,
    build_env,
    find_rg,
    has_vcs_segment,
    is_excluded_by_bridge,
    parse_extension_glob,
    resolve_inside,
    _win_creationflags,
    hidden_startupinfo,
)

# Simple ReDoS guard (rejects obvious nested quantifiers / adjacent dot loops).
_BAD_REDOS_RE = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)\s*[+*{]|\.\*\.\*|\.\+\.\+")


def _validate_regex(query: str, regex: bool) -> None:
    if not regex:
        return
    if _BAD_REDOS_RE.search(query):
        raise ValueError("Rejected potentially catastrophic regex pattern.")
    try:
        re.compile(query)
    except re.error as exc:
        raise ValueError(f"Invalid regular expression: {exc}") from exc


def _matches_glob(rel: str, filt: str, case_sensitive: bool) -> bool:
    if not filt or filt == "*":
        return True
    name = rel if case_sensitive else rel.casefold()
    base = name.rsplit("/", 1)[-1]
    return fnmatch.fnmatchcase(name, filt) or fnmatch.fnmatchcase(base, filt)


def _base_rg_args(
    rg_bin: str,
    checkout: Path,
    glob: str,
    case_sensitive: bool,
    include_ignored: bool,
    include_meta: bool,
    exclude_binary: bool,
) -> tuple[list[str], bool]:
    """Return (args, glob_pushed_to_rg). Type filters never override ignore globs."""
    args = [
        rg_bin, "--no-config", "--no-follow", "--color=never",
        "--hidden", "--no-require-git",
    ]
    if include_ignored:
        args.append("--no-ignore")
        args.extend(["--glob=!.git", "--glob=!.git/**", "--glob=!.svn", "--glob=!.svn/**", "--glob=!.hg", "--glob=!.hg/**"])
    else:
        for g in DEFAULT_IGNORE_GLOBS:
            args.append(f"--glob={g}")
    args.extend(bridge_excluded_globs(checkout))

    explicit_meta = ".meta" in (glob or "").lower()
    if not include_meta and not explicit_meta:
        args.append("--glob=!*.meta")
    if exclude_binary:
        exts = parse_extension_glob(glob)
        if not exts:
            for ext in BINARY_EXTS:
                args.append(f"--glob=!*.{ext}")

    glob_pushed = False
    exts = parse_extension_glob(glob)
    if exts:
        # Use --type-add / --type so rg keeps all negative ignore globs intact.
        for ext in exts:
            args.extend(["--type-add", f"gbxqm:*.{ext}"])
        args.extend(["--type", "gbxqm"])
        glob_pushed = True
    return args, glob_pushed


def _normalize_rel(raw: str) -> str:
    rel = raw.replace("\\", "/")
    if rel.startswith("./"):
        rel = rel[2:]
    return rel


def _terminate_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)


def _search_names_rg(
    rg_bin: str,
    checkout: Path,
    target_rel: str,
    query: str,
    glob: str,
    case_sensitive: bool,
    include_ignored: bool,
    include_meta: bool,
    offset: int,
    limit: int,
    regex: bool,
) -> dict:
    base_args, _ = _base_rg_args(
        rg_bin, checkout, glob, case_sensitive, include_ignored, include_meta, exclude_binary=False
    )
    args = [*base_args, "--files", "--", target_rel]
    proc = subprocess.Popen(
        args, cwd=str(checkout), env=build_env(),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        startupinfo=hidden_startupinfo(),
        creationflags=_win_creationflags(),
    )
    flags = 0 if case_sensitive else re.IGNORECASE
    pat = re.compile(query if regex else re.escape(query), flags)
    needle = query if case_sensitive else query.casefold()
    filt = glob if case_sensitive else glob.casefold()
    has_wild = any(ch in query for ch in ("*", "?", "["))
    matches: list[dict] = []
    seen = 0
    needed = offset + limit + 1
    deadline = time.monotonic() + (REGEX_TIMEOUT_SECONDS if regex else 15.0)
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if time.monotonic() > deadline:
                raise ValueError("File search timed out; narrow `under` or `glob`.")
            rel = _normalize_rel(raw_line.decode("utf-8", errors="replace").strip())
            if not rel:
                continue
            parts = rel.split("/")
            if has_vcs_segment(parts):
                continue
            if not _matches_glob(rel, filt, case_sensitive):
                continue
            if regex:
                if not pat.search(rel):
                    continue
            else:
                cmp = rel if case_sensitive else rel.casefold()
                base = cmp.rsplit("/", 1)[-1]
                if not (needle in cmp or (has_wild and (fnmatch.fnmatchcase(cmp, needle) or fnmatch.fnmatchcase(base, needle)))):
                    continue
            if is_excluded_by_bridge(checkout / rel):
                continue
            if seen >= offset:
                matches.append({"path": rel})
                if len(matches) >= needed - offset:
                    break
            seen += 1
        _terminate_proc(proc)
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.poll() is None:
            _terminate_proc(proc)

    return {
        "engine": "rg-files",
        "checkout": str(checkout),
        "mode": "name",
        "query": query,
        "regex": regex,
        "include_meta": include_meta,
        "include_ignored": include_ignored,
        "matches": matches[:limit],
        "next_offset": offset + limit if len(matches) > limit else None,
    }


def _search_text_rg(
    rg_bin: str,
    checkout: Path,
    target_rel: str,
    query: str,
    glob: str,
    case_sensitive: bool,
    include_ignored: bool,
    include_meta: bool,
    offset: int,
    limit: int,
    regex: bool,
    group_by_file: bool,
    max_file_bytes: int,
) -> dict:
    base_args, _ = _base_rg_args(
        rg_bin, checkout, glob, case_sensitive, include_ignored, include_meta, exclude_binary=True
    )
    args = [
        *base_args,
        "--json",
        f"--max-filesize={max_file_bytes}",
        "--case-sensitive" if case_sensitive else "--ignore-case",
    ]
    if not regex:
        args.append("--fixed-strings")
    args.extend(["--", query, target_rel])

    proc = subprocess.Popen(
        args, cwd=str(checkout), env=build_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        startupinfo=hidden_startupinfo(),
        creationflags=_win_creationflags(),
    )
    filt = glob if case_sensitive else glob.casefold()
    matches: list[dict] = []
    groups: dict[str, dict] = {}
    skipped_long = 0
    seen = 0
    needed = offset + limit + 1
    deadline = time.monotonic() + (REGEX_TIMEOUT_SECONDS if regex else 20.0)
    early_stop = False
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if time.monotonic() > deadline:
                raise ValueError("Search timed out; narrow `under`, `glob`, or `query`.")
            if not raw_line:
                continue
            try:
                msg = json.loads(raw_line)
            except ValueError:
                continue
            if msg.get("type") != "match":
                continue
            data = msg["data"]
            rel_raw = (data.get("path") or {}).get("text")
            if not rel_raw:
                continue
            rel = _normalize_rel(rel_raw)
            if has_vcs_segment(rel.split("/")):
                continue
            if not _matches_glob(rel, filt, case_sensitive):
                continue
            if is_excluded_by_bridge(checkout / rel):
                continue
            line_text = (data.get("lines") or {}).get("text")
            if line_text is None:
                continue
            line_text = line_text.rstrip("\r\n")
            if regex and len(line_text) > MAX_REGEX_LINE_CHARS:
                skipped_long += 1
                continue
            line_no = int(data.get("line_number", 1))
            submatches = data.get("submatches") or []
            byte_start = submatches[0].get("start", 0) if submatches else 0
            try:
                col_start = len(line_text.encode("utf-8")[:byte_start].decode("utf-8"))
            except UnicodeDecodeError:
                col_start = byte_start
            left = max(0, col_start - 70)
            excerpt = line_text[left:left + 220]
            if group_by_file:
                entry = groups.get(rel)
                if entry is None:
                    groups[rel] = {
                        "path": rel,
                        "match_count": 1,
                        "first_line": line_no,
                        "first_column": col_start + 1,
                        "excerpt": excerpt,
                    }
                    # Cap total tracked files generously to prevent unbounded memory on huge queries.
                    if len(groups) >= max(needed + 200, 400):
                        early_stop = True
                        break
                else:
                    entry["match_count"] += 1
            else:
                if seen >= offset:
                    matches.append({
                        "path": rel,
                        "line": line_no,
                        "column": col_start + 1,
                        "excerpt": excerpt,
                    })
                    if len(matches) >= needed - offset:
                        early_stop = True
                        break
                seen += 1
        if early_stop:
            _terminate_proc(proc)
        else:
            proc.wait(timeout=5)
            stderr = (proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else "")
            if proc.returncode not in (0, 1):
                raise ValueError(f"ripgrep failed (exit {proc.returncode}): {stderr[:400]}")
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        if proc.poll() is None:
            _terminate_proc(proc)

    if group_by_file:
        ordered = sorted(groups.values(), key=lambda x: (-x["match_count"], x["path"]))
        page = ordered[offset:offset + limit + 1]
        return {
            "engine": "rg-json",
            "checkout": str(checkout),
            "mode": "text",
            "query": query,
            "regex": regex,
            "group_by_file": True,
            "include_meta": include_meta,
            "include_ignored": include_ignored,
            "skipped_long_lines": skipped_long,
            "truncated_groups": early_stop,
            "matches": page[:limit],
            "next_offset": offset + limit if len(page) > limit else None,
        }

    return {
        "engine": "rg-json",
        "checkout": str(checkout),
        "mode": "text",
        "query": query,
        "regex": regex,
        "group_by_file": False,
        "include_meta": include_meta,
        "include_ignored": include_ignored,
        "skipped_long_lines": skipped_long,
        "matches": matches[:limit],
        "next_offset": offset + limit if len(matches) > limit else None,
    }


def _search_files_or_count_rg(
    rg_bin: str,
    checkout: Path,
    target_rel: str,
    query: str,
    glob: str,
    case_sensitive: bool,
    include_ignored: bool,
    include_meta: bool,
    offset: int,
    limit: int,
    regex: bool,
    output_mode: str,
    max_file_bytes: int,
) -> dict:
    """Fast `rg -l` / `rg -c` path avoiding JSON serialization overhead."""
    base_args, _ = _base_rg_args(
        rg_bin, checkout, glob, case_sensitive, include_ignored, include_meta, exclude_binary=True
    )
    flag = "--files-with-matches" if output_mode == "files" else "--count-matches"
    args = [
        *base_args,
        flag,
        f"--max-filesize={max_file_bytes}",
        "--case-sensitive" if case_sensitive else "--ignore-case",
    ]
    if not regex:
        args.append("--fixed-strings")
    args.extend(["--", query, target_rel])

    proc = subprocess.Popen(
        args, cwd=str(checkout), env=build_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        startupinfo=hidden_startupinfo(),
        creationflags=_win_creationflags(),
    )
    filt = glob if case_sensitive else glob.casefold()
    items: list[dict] = []
    seen = 0
    needed = offset + limit + 1
    deadline = time.monotonic() + (REGEX_TIMEOUT_SECONDS if regex else 20.0)
    early_stop = False
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if time.monotonic() > deadline:
                raise ValueError("Search timed out; narrow `under`, `glob`, or `query`.")
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            count_val = None
            if output_mode == "count":
                idx = line.rfind(":")
                if idx <= 0:
                    continue
                rel_raw = line[:idx]
                try:
                    count_val = int(line[idx + 1:])
                except ValueError:
                    continue
            else:
                rel_raw = line
            rel = _normalize_rel(rel_raw)
            if has_vcs_segment(rel.split("/")):
                continue
            if not _matches_glob(rel, filt, case_sensitive):
                continue
            if is_excluded_by_bridge(checkout / rel):
                continue
            if seen >= offset:
                if output_mode == "count":
                    items.append({"path": rel, "count": count_val})
                else:
                    items.append({"path": rel})
                if len(items) >= needed - offset:
                    early_stop = True
                    break
            seen += 1
        if early_stop:
            _terminate_proc(proc)
        else:
            proc.wait(timeout=5)
            stderr = (proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else "")
            if proc.returncode not in (0, 1):
                raise ValueError(f"ripgrep failed (exit {proc.returncode}): {stderr[:400]}")
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        if proc.poll() is None:
            _terminate_proc(proc)

    return {
        "engine": "rg-files-match" if output_mode == "files" else "rg-count",
        "checkout": str(checkout),
        "mode": "text",
        "output_mode": output_mode,
        "query": query,
        "regex": regex,
        "include_meta": include_meta,
        "include_ignored": include_ignored,
        "matches": items[:limit],
        "next_offset": offset + limit if len(items) > limit else None,
    }


def unity_search_impl(
    projects,
    *,
    query: str,
    mode: str = "text",
    output_mode: str = "content",
    under: str = ".",
    glob: str = "*",
    case_sensitive: bool = False,
    include_ignored: bool = False,
    include_meta: bool = False,
    offset: int = 0,
    limit: int = 40,
    regex: bool = False,
    group_by_file: bool = False,
    project: str | None = None,
    worktree: str | None = None,
    max_file_bytes: int = MAX_SEARCH_FILE_BYTES,
) -> dict:
    rg_bin = find_rg()
    if not rg_bin:
        raise FileNotFoundError("ripgrep (rg) not found. Install rg or set GB_XQM_RG_BIN.")
    _, _, checkout = projects.select(project, worktree)
    folder = resolve_inside(projects, checkout, under)
    if not folder.exists():
        raise FileNotFoundError(f"Search scope does not exist: {folder}")
    _validate_regex(query, regex)
    target_rel = folder.relative_to(checkout).as_posix() or "."
    if mode == "name":
        return _search_names_rg(
            rg_bin, checkout, target_rel, query, glob,
            case_sensitive, include_ignored, include_meta, offset, limit, regex,
        )
    if output_mode in ("files", "count"):
        return _search_files_or_count_rg(
            rg_bin, checkout, target_rel, query, glob,
            case_sensitive, include_ignored, include_meta, offset, limit,
            regex, output_mode, max_file_bytes,
        )
    return _search_text_rg(
        rg_bin, checkout, target_rel, query, glob,
        case_sensitive, include_ignored, include_meta, offset, limit,
        regex, group_by_file, max_file_bytes,
    )


def _run_one_batch_query(projects, spec: dict[str, Any], project: str | None, worktree: str | None) -> dict[str, Any]:
    qtype = str(spec.get("type") or "text").lower()
    query = str(spec.get("query") or spec.get("pattern") or "")
    label = str(spec.get("label") or f"{qtype}:{query[:32]}")
    t0 = time.perf_counter()
    try:
        if qtype == "svn_status":
            from .svn_tools import svn_read_impl
            res = svn_read_impl(projects, action="status", paths=spec.get("paths"), project=project, worktree=worktree)
            return {"label": label, "ok": True, "ms": round((time.perf_counter() - t0) * 1000, 1), "count": res["count"], "entries": res["entries"][:40]}
        if qtype == "guid":
            from .unity_refs import unity_guid_lookup_impl
            is_hex = bool(re.fullmatch(r"[0-9a-fA-F]{32}", query.strip()))
            res = unity_guid_lookup_impl(
                projects,
                guid=query.strip() if is_hex else None,
                asset_path=None if is_hex else query.strip(),
                under=spec.get("under"),
                find_references=bool(spec.get("find_references", True)),
                limit=max(1, min(int(spec.get("limit", 25)), 100)),
                project=project, worktree=worktree,
            )
            return {"label": label, "ok": True, "ms": round((time.perf_counter() - t0) * 1000, 1), "guid": res["guid"], "asset_path": res["asset_path"], "references": res["references"]}
        if not query:
            raise ValueError("Missing `query` for batch query.")
        mode = "name" if qtype == "name" else "text"
        regex = (qtype == "regex") or bool(spec.get("regex", False))
        output_mode = str(spec.get("output_mode") or "content")
        res = unity_search_impl(
            projects,
            query=query,
            mode=mode,
            output_mode=output_mode,
            under=str(spec.get("under") or "."),
            glob=str(spec.get("glob") or "*"),
            case_sensitive=bool(spec.get("case_sensitive", False)),
            include_ignored=bool(spec.get("include_ignored", False)),
            include_meta=bool(spec.get("include_meta", False)),
            regex=regex,
            group_by_file=bool(spec.get("group_by_file", False)),
            limit=max(1, min(int(spec.get("limit", 25)), 100)),
            project=project, worktree=worktree,
        )
        return {
            "label": label,
            "ok": True,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "engine": res.get("engine"),
            "matches": res.get("matches", []),
            "next_offset": res.get("next_offset"),
        }
    except Exception as exc:
        return {"label": label, "ok": False, "ms": round((time.perf_counter() - t0) * 1000, 1), "error": str(exc)[:300]}


def batch_search_impl(
    projects,
    *,
    queries: list[dict[str, Any]],
    max_total_chars: int = 20_000,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    """Execute 1-12 search/guid/svn_status queries in parallel with a shared output budget."""
    if not queries:
        raise ValueError("Provide at least 1 query in `queries`.")
    if len(queries) > 12:
        raise ValueError("At most 12 queries per batch_search call.")
    _, _, checkout = projects.select(project, worktree)
    t0 = time.perf_counter()
    workers = min(6, len(queries))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda q: _run_one_batch_query(projects, q, project, worktree), queries))

    # Enforce shared character budget to keep Gemini context fast.
    budget = max(2000, min(int(max_total_chars), 40_000))
    used = 0
    truncated = False
    packed: list[dict[str, Any]] = []
    for item in results:
        serialized = json.dumps(item, ensure_ascii=False)
        if used + len(serialized) <= budget:
            packed.append(item)
            used += len(serialized)
            continue
        truncated = True
        if "matches" in item and isinstance(item["matches"], list):
            slim = dict(item, matches=[], truncated=True)
            for m in item["matches"]:
                m_len = len(json.dumps(m, ensure_ascii=False))
                if used + m_len + 120 > budget:
                    break
                slim["matches"].append(m)
                used += m_len
            slim["omitted_count"] = len(item["matches"]) - len(slim["matches"])
            packed.append(slim)
        else:
            packed.append({"label": item.get("label"), "ok": item.get("ok"), "truncated": True, "note": "Omitted due to max_total_chars budget."})

    return {
        "checkout": str(checkout),
        "query_count": len(queries),
        "total_ms": round((time.perf_counter() - t0) * 1000, 1),
        "truncated": truncated,
        "results": packed,
    }
