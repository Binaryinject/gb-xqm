"""Lightweight zero-dependency symbol extractors for generic source languages."""

from __future__ import annotations

import re

SUPPORTED_GENERIC_EXTS: frozenset[str] = frozenset({
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".go",
    ".rs",
})

_PY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\b")),
    ("def", re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")),
)

_JS_TS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)\b")),
    ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][A-Za-z0-9_$]*)\b")),
    ("type", re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=")),
    ("enum", re.compile(r"^\s*(?:export\s+)?enum\s+([A-Za-z_$][A-Za-z0-9_$]*)\b")),
    ("function", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*[<(]")),
    ("const_fn", re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>")),
)

_GO_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("package", re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_]*)\b")),
    ("type", re.compile(r"^\s*type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:struct|interface)\b")),
    ("method", re.compile(r"^\s*func\s+\([^)]+\)\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(")),
    ("func", re.compile(r"^\s*func\s+([A-Za-z_][A-Za-z0-9_]*)\s*[(\[]")),
)

_RS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("mod", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\b")),
    ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+([A-Za-z_][A-Za-z0-9_]*)\b")),
    ("enum", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+([A-Za-z_][A-Za-z0-9_]*)\b")),
    ("trait", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?trait\s+([A-Za-z_][A-Za-z0-9_]*)\b")),
    ("impl", re.compile(r"^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+([A-Za-z_][A-Za-z0-9_:<>\s]*?)(?:\s+for\s+([A-Za-z_][A-Za-z0-9_<>]*))?\s*\{")),
    ("fn", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern\s+\"[^\"]*\"\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*[<(]")),
)

_EXT_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    ".py": _PY_PATTERNS,
    ".js": _JS_TS_PATTERNS,
    ".jsx": _JS_TS_PATTERNS,
    ".ts": _JS_TS_PATTERNS,
    ".tsx": _JS_TS_PATTERNS,
    ".go": _GO_PATTERNS,
    ".rs": _RS_PATTERNS,
}


def extract_generic_symbols(ext: str, lines: list[str], *, max_symbols: int = 160) -> list[dict]:
    """Extract top-level/class/function symbols for supported generic languages."""
    patterns = _EXT_PATTERNS.get(ext.lower())
    if not patterns:
        return []
    symbols: list[dict] = []
    for i, line in enumerate(lines, 1):
        if len(line) > 500:
            continue
        stripped = line.lstrip()
        if not stripped or stripped.startswith(("//", "#", "/*", "*")):
            continue
        for kind, pat in patterns:
            m = pat.match(line)
            if not m:
                continue
            if kind == "impl" and m.lastindex and m.lastindex >= 2 and m.group(2):
                name = f"{m.group(1).strip()} for {m.group(2).strip()}"
            else:
                name = m.group(1).strip()
            out_kind = "function" if kind == "const_fn" else kind
            symbols.append({
                "line": i,
                "kind": out_kind,
                "name": name[:80],
                "signature": line.strip()[:180],
            })
            break
        if len(symbols) >= max_symbols:
            break
    return symbols
