"""Bidirectional Unity GUID <-> asset path and reference lookup powered by ripgrep."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .common import (
    DEFAULT_IGNORE_GLOBS,
    _win_creationflags,
    bridge_excluded_globs,
    build_env,
    detect_unity_assets_root,
    find_rg,
    has_vcs_segment,
    hidden_startupinfo,
    resolve_inside,
)

_GUID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_META_GUID_RE = re.compile(r"^\s*guid:\s*([0-9a-fA-F]{32})\s*$", re.MULTILINE)
_REF_TYPES = (
    "*.prefab", "*.unity", "*.mat", "*.asset", "*.controller",
    "*.overrideController", "*.anim", "*.playable", "*.preset",
    "*.renderTexture", "*.spriteatlasv2", "*.mask", "*.shadervariants",
    "*.flare", "*.fontsettings", "*.guiskin", "*.mixer",
)


def _read_guid_from_meta(meta_path: Path) -> str | None:
    try:
        text = meta_path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return None
    m = _META_GUID_RE.search(text)
    return m.group(1).lower() if m else None


def _run_rg_json(rg_bin: str, checkout: Path, target_rel: str, needle: str, type_globs: tuple[str, ...], limit: int) -> list[dict]:
    args = [
        rg_bin, "--no-config", "--no-follow", "--color=never",
        "--hidden", "--no-require-git", "--json", "--fixed-strings",
        "--ignore-case", "--max-filesize=16777216",
    ]
    for g in DEFAULT_IGNORE_GLOBS:
        args.append(f"--glob={g}")
    args.extend(bridge_excluded_globs(checkout))
    for tg in type_globs:
        args.extend(["--type-add", f"gbref:{tg}"])
    args.extend(["--type", "gbref", "--", needle, target_rel])

    proc = subprocess.Popen(
        args, cwd=str(checkout), env=build_env(),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        startupinfo=hidden_startupinfo(),
        creationflags=_win_creationflags(),
    )
    results: list[dict] = []
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if not raw_line:
                continue
            try:
                msg = json.loads(raw_line)
            except ValueError:
                continue
            if msg.get("type") != "match":
                continue
            data = msg["data"]
            rel = (data.get("path") or {}).get("text", "").replace("\\", "/")
            if rel.startswith("./"):
                rel = rel[2:]
            if not rel or has_vcs_segment(rel.split("/")):
                continue
            line_text = ((data.get("lines") or {}).get("text") or "").rstrip("\r\n")
            results.append({
                "path": rel,
                "line": int(data.get("line_number", 1)),
                "excerpt": line_text.strip()[:220],
            })
            if len(results) >= limit:
                proc.terminate()
                break
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
    return results


def unity_guid_lookup_impl(
    projects,
    *,
    guid: str | None = None,
    asset_path: str | None = None,
    under: str | None = None,
    find_references: bool = True,
    limit: int = 80,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    rg_bin = find_rg()
    if not rg_bin:
        raise FileNotFoundError("ripgrep (rg) not found. Install rg or set GB_XQM_RG_BIN.")
    _, _, checkout = projects.select(project, worktree)

    if bool(guid) == bool(asset_path):
        raise ValueError("Provide exactly one of `guid` or `asset_path`.")

    resolved_asset: str | None = None
    target_guid: str | None = None

    if asset_path:
        ap = resolve_inside(projects, checkout, asset_path)
        meta_path = ap if ap.suffix.lower() == ".meta" else Path(str(ap) + ".meta")
        if not meta_path.is_file():
            raise FileNotFoundError(f"Meta file not found: {meta_path}")
        target_guid = _read_guid_from_meta(meta_path)
        if not target_guid:
            raise ValueError(f"No valid GUID found in {meta_path}")
        asset_no_meta = meta_path.with_suffix("") if meta_path.suffix.lower() == ".meta" else ap
        resolved_asset = asset_no_meta.relative_to(checkout).as_posix()
    else:
        g = (guid or "").strip().lower()
        if not _GUID_RE.match(g):
            raise ValueError("`guid` must be a 32-character hexadecimal Unity GUID.")
        target_guid = g

    if under:
        scope_dir = resolve_inside(projects, checkout, under)
    else:
        scope_dir = detect_unity_assets_root(checkout)
    target_rel = scope_dir.relative_to(checkout).as_posix() or "."

    # 1. Resolve GUID -> asset path via .meta files when not given asset_path.
    meta_hits: list[dict] = []
    if not resolved_asset:
        meta_hits = _run_rg_json(rg_bin, checkout, target_rel, target_guid, ("*.meta",), 10)
        for h in meta_hits:
            if h["excerpt"].lower().startswith("guid:"):
                resolved_asset = h["path"][:-5] if h["path"].lower().endswith(".meta") else h["path"]
                break

    # 2. Find references across Unity serialized asset files.
    refs: list[dict] = []
    if find_references:
        all_hits = _run_rg_json(rg_bin, checkout, target_rel, target_guid, _REF_TYPES, limit + 10)
        own_meta = (resolved_asset + ".meta").lower() if resolved_asset else None
        for h in all_hits:
            if own_meta and h["path"].lower() == own_meta:
                continue
            refs.append(h)
            if len(refs) >= limit:
                break

    return {
        "checkout": str(checkout),
        "scope": target_rel,
        "guid": target_guid,
        "asset_path": resolved_asset,
        "meta_matches": meta_hits,
        "reference_count": len(refs),
        "references_truncated": len(refs) >= limit,
        "references": refs,
    }
