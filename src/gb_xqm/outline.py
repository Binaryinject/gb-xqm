"""Code outline extractor and batch line-range reader to cut MCP round-trips."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from gb_core.outline_langs import SUPPORTED_GENERIC_EXTS, extract_generic_symbols

from .common import MAX_OUTPUT_CHARS, resolve_inside, truncate_text

_CS_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("namespace", re.compile(r"^\s*namespace\s+([A-Za-z_][A-Za-z0-9_.]*)")),
    ("type", re.compile(r"^\s*(?:(?:public|private|protected|internal|static|sealed|abstract|partial|readonly|new)\s+)*(class|struct|interface|enum|record)\s+([A-Za-z_][A-Za-z0-9_<>,\s]*)")),
    ("method", re.compile(r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|sealed|abstract|async|extern|new|partial)\s+)+[A-Za-z_][A-Za-z0-9_<>\[\],\.\?\s]*\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*(?:where\b.*)?(?:=>|\{|$)")),
    ("region", re.compile(r"^\s*#region\s+(.+)$")),
]

_SHADER_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("shader", re.compile(r'^\s*Shader\s+"([^"]+)"')),
    ("block", re.compile(r"^\s*(Properties|SubShader|Pass|HLSLPROGRAM|HLSLINCLUDE|CGPROGRAM|CGINCLUDE)\b")),
    ("pragma", re.compile(r"^\s*#pragma\s+(.+)$")),
    ("func", re.compile(r"^\s*(?:inline\s+)?(?:half|float|fixed|int|uint|void|bool)[1-4x]*\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")),
]

_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_RANGE_RE = re.compile(r"^(.+?):(\d+)(?:-(\d+))?$")


def code_outline_impl(
    projects,
    *,
    path: str,
    max_symbols: int = 160,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    _, _, checkout = projects.select(project, worktree)
    target = resolve_inside(projects, checkout, path)
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {target}")
    text = target.read_text(encoding="utf-8-sig", errors="replace")
    lines = text.splitlines()
    ext = target.suffix.lower()
    symbols: list[dict] = []

    if ext == ".cs":
        for i, line in enumerate(lines, 1):
            if len(line) > 500:
                continue
            for kind, pat in _CS_PATTERNS:
                m = pat.match(line)
                if not m:
                    continue
                if kind == "method" and m.group(1) in {"if", "for", "foreach", "while", "switch", "using", "catch", "lock", "return"}:
                    continue
                sig = line.strip()[:180]
                name = m.group(2).strip() if kind == "type" else m.group(1).strip()
                symbols.append({"line": i, "kind": m.group(1) if kind == "type" else kind, "name": name[:80], "signature": sig})
                break
            if len(symbols) >= max_symbols:
                break
    elif ext in {".shader", ".hlsl", ".cginc", ".compute"}:
        for i, line in enumerate(lines, 1):
            for kind, pat in _SHADER_PATTERNS:
                m = pat.match(line)
                if m:
                    symbols.append({"line": i, "kind": kind, "name": m.group(1).strip()[:80], "signature": line.strip()[:180]})
                    break
            if len(symbols) >= max_symbols:
                break
    elif ext in {".md", ".markdown"}:
        for i, line in enumerate(lines, 1):
            m = _MD_HEADING_RE.match(line)
            if m:
                symbols.append({"line": i, "kind": f"h{len(m.group(1))}", "name": m.group(2)[:120], "signature": line.strip()[:160]})
            if len(symbols) >= max_symbols:
                break
    elif ext in {".json", ".asmdef", ".asmref"}:
        try:
            data = json.loads(text)
        except ValueError as exc:
            return {"path": target.relative_to(checkout).as_posix(), "total_lines": len(lines), "error": str(exc), "symbols": []}
        if isinstance(data, dict):
            for k, v in list(data.items())[:max_symbols]:
                summary = f"list({len(v)})" if isinstance(v, list) else (f"dict({len(v)})" if isinstance(v, dict) else repr(v)[:80])
                # Find approximate line number
                ln = next((idx for idx, raw in enumerate(lines, 1) if f'"{k}"' in raw), 1)
                symbols.append({"line": ln, "kind": "key", "name": k, "signature": f"{k}: {summary}"})
    elif ext in SUPPORTED_GENERIC_EXTS:
        symbols = extract_generic_symbols(ext, lines, max_symbols=max_symbols)
    else:
        supported = ", ".join(sorted({".cs", ".shader", ".hlsl", ".cginc", ".compute", ".md", ".json", ".asmdef", ".asmref", *SUPPORTED_GENERIC_EXTS}))
        raise ValueError(f"Unsupported extension for code_outline: {ext!r}. Supported: {supported}")

    return {
        "checkout": str(checkout),
        "path": target.relative_to(checkout).as_posix(),
        "total_lines": len(lines),
        "symbol_count": len(symbols),
        "truncated": len(symbols) >= max_symbols,
        "symbols": symbols,
    }


def batch_outline_impl(
    projects,
    *,
    paths: list[str],
    max_symbols_per_file: int = 80,
    max_total_chars: int = 20_000,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    if not paths:
        raise ValueError("Provide at least one path.")
    if len(paths) > 30:
        raise ValueError("At most 30 files per batch outline call.")
    _, _, checkout = projects.select(project, worktree)

    def _one(p: str) -> dict:
        try:
            res = code_outline_impl(projects, path=p, max_symbols=max_symbols_per_file, project=project, worktree=worktree)
            return {
                "path": res["path"],
                "ok": True,
                "total_lines": res["total_lines"],
                "truncated": res["truncated"],
                "symbols": res["symbols"],
            }
        except Exception as exc:
            return {"path": p, "ok": False, "error": str(exc)[:200]}

    with ThreadPoolExecutor(max_workers=min(6, len(paths))) as pool:
        items = list(pool.map(_one, paths))

    budget = max(2000, min(int(max_total_chars), 40_000))
    used = 0
    truncated = False
    out: list[dict] = []
    for it in items:
        s = json.dumps(it, ensure_ascii=False)
        if used + len(s) <= budget:
            out.append(it)
            used += len(s)
        else:
            truncated = True
            out.append({"path": it["path"], "ok": it["ok"], "truncated": True, "symbol_count": len(it.get("symbols") or [])})
    return {
        "checkout": str(checkout),
        "file_count": len(paths),
        "truncated": truncated,
        "files": out,
    }


def _parse_range_spec(spec: str) -> tuple[str, int, int]:
    s = spec.strip()
    m = _RANGE_RE.match(s)
    if not m:
        raise ValueError(f"Invalid range spec {spec!r}. Expected 'path:start-end' or 'path:line'.")
    path_part = m.group(1).strip()
    start = int(m.group(2))
    end = int(m.group(3)) if m.group(3) else start
    if start < 1 or end < start:
        raise ValueError(f"Invalid line bounds in {spec!r}.")
    if end - start > 500:
        raise ValueError(f"Slice too large in {spec!r} (max 500 lines per slice).")
    return path_part, start, end


def batch_read_ranges_impl(
    projects,
    *,
    ranges: list[str],
    max_total_chars: int = MAX_OUTPUT_CHARS,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    if not ranges:
        raise ValueError("Provide at least one range spec (e.g. 'Assets/Foo.cs:1-80').")
    if len(ranges) > 20:
        raise ValueError("At most 20 ranges per call.")
    _, _, checkout = projects.select(project, worktree)

    slices: list[dict] = []
    remaining = max(1000, min(max_total_chars, 40_000))
    cache: dict[Path, list[str]] = {}

    for spec in ranges:
        try:
            path_part, start, end = _parse_range_spec(spec)
            target = resolve_inside(projects, checkout, path_part)
            if not target.is_file():
                slices.append({"spec": spec, "ok": False, "error": "File not found."})
                continue
            if target not in cache:
                if target.stat().st_size > 8 * 1024 * 1024:
                    slices.append({"spec": spec, "ok": False, "error": "File exceeds 8 MiB limit."})
                    continue
                cache[target] = target.read_text(encoding="utf-8-sig", errors="replace").splitlines()
            lines = cache[target]
            actual_end = min(end, len(lines))
            numbered = [f"{ln}: {lines[ln - 1]}" for ln in range(start, actual_end + 1)]
            content, cut = truncate_text("\n".join(numbered), remaining)
            remaining -= len(content)
            slices.append({
                "spec": spec,
                "ok": True,
                "path": target.relative_to(checkout).as_posix(),
                "start_line": start,
                "end_line": actual_end,
                "total_lines": len(lines),
                "truncated": cut,
                "content": content,
            })
            if remaining <= 0:
                break
        except (ValueError, PermissionError, OSError) as exc:
            slices.append({"spec": spec, "ok": False, "error": str(exc)})

    return {
        "checkout": str(checkout),
        "slice_count": len(slices),
        "slices": slices,
    }
