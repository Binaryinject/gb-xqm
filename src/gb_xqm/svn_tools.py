"""SVN read-only tools and UTF-8 safe commit tool with XML log read-back verification."""

from __future__ import annotations

import os
import re
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from .common import find_svn, resolve_inside, run_process, truncate_text

_ALLOWED_READ_ACTIONS = frozenset({"status", "diff", "log", "info", "blame"})
_BLOCKED_SVN_FLAGS = (
    "--config-dir",
    "--config-option",
    "--username",
    "--password",
    "--password-from-stdin",
    "--trust-server-cert",
)
_COMMITTED_REV_RE = re.compile(r"Committed revision\s+(\d+)|提交后的版本为\s*(\d+)")


def _require_svn() -> str:
    svn_bin = find_svn()
    if not svn_bin:
        raise FileNotFoundError("SVN CLI (svn.exe) not found. Install TortoiseSVN CLI or set GB_XQM_SVN_BIN.")
    return svn_bin


def _check_extra_args(args: list[str] | None) -> list[str]:
    out: list[str] = []
    for a in (args or []):
        if "\x00" in a:
            raise ValueError("NUL character is not allowed in SVN args.")
        for bad in _BLOCKED_SVN_FLAGS:
            if a == bad or a.startswith(bad + "="):
                raise ValueError(f"Disallowed SVN flag: {a}")
        out.append(a)
    return out


def _parse_status_xml(xml_text: str, checkout: Path) -> list[dict]:
    entries: list[dict] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return entries
    for node in root.findall(".//entry"):
        raw_path = node.attrib.get("path", "")
        wc = node.find("wc-status")
        item = wc.attrib.get("item", "") if wc is not None else ""
        props = wc.attrib.get("props", "") if wc is not None else ""
        try:
            rel = Path(raw_path).resolve().relative_to(checkout.resolve()).as_posix() if Path(raw_path).is_absolute() else raw_path.replace("\\", "/")
        except ValueError:
            rel = raw_path.replace("\\", "/")
        entries.append({"path": rel, "status": item, "props": props})
    return entries


def _parse_log_xml(xml_text: str) -> list[dict]:
    entries: list[dict] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return entries
    for node in root.findall("logentry"):
        rev = node.attrib.get("revision")
        author = (node.findtext("author") or "").strip()
        date = (node.findtext("date") or "").strip()
        msg = node.findtext("msg") or ""
        changed = []
        for p in node.findall("./paths/path"):
            changed.append({
                "action": p.attrib.get("action", ""),
                "path": p.text or "",
            })
        entries.append({
            "revision": int(rev) if rev and rev.isdigit() else rev,
            "author": author,
            "date": date,
            "message": msg,
            "paths": changed[:80],
            "path_count": len(changed),
        })
    return entries


def _parse_info_xml(xml_text: str) -> dict:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {}
    entry = root.find("entry")
    if entry is None:
        return {}
    return {
        "path": entry.attrib.get("path", ""),
        "revision": entry.attrib.get("revision", ""),
        "url": entry.findtext("url") or "",
        "relative_url": entry.findtext("relative-url") or "",
        "repository_root": entry.findtext("./repository/root") or "",
        "last_changed_rev": (entry.find("./commit").attrib.get("revision", "") if entry.find("./commit") is not None else ""),
        "last_changed_author": entry.findtext("./commit/author") or "",
        "last_changed_date": entry.findtext("./commit/date") or "",
    }


def svn_read_impl(
    projects,
    *,
    action: str = "status",
    paths: list[str] | None = None,
    limit: int = 20,
    revision: str | None = None,
    args: list[str] | None = None,
    timeout_seconds: float = 25.0,
    max_output_chars: int = 20_000,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    if action not in _ALLOWED_READ_ACTIONS:
        raise ValueError(f"Unsupported svn_read action: {action!r}. Choose from {sorted(_ALLOWED_READ_ACTIONS)}.")
    svn_bin = _require_svn()
    _, _, checkout = projects.select(project, worktree)

    target_paths: list[str] = []
    if paths:
        for p in paths[:40]:
            resolved = resolve_inside(projects, checkout, p)
            target_paths.append(resolved.relative_to(checkout).as_posix() or ".")
    else:
        target_paths.append(".")

    extra = _check_extra_args(args)
    if revision:
        if not re.fullmatch(r"[0-9A-Za-z:{}\-]+", revision):
            raise ValueError(f"Invalid revision specifier: {revision!r}")

    if action == "status":
        argv = [svn_bin, "status", "--non-interactive", "--xml", *extra, *target_paths]
        rc, out, err, timed_out = run_process(argv, cwd=checkout, timeout=timeout_seconds, encoding="utf-8")
        if timed_out:
            raise TimeoutError("svn status timed out.")
        if rc != 0:
            raise ValueError(f"svn status failed (exit {rc}): {err.strip()[:500]}")
        items = _parse_status_xml(out, checkout)
        return {
            "checkout": str(checkout),
            "action": "status",
            "count": len(items),
            "truncated": len(items) > 200,
            "entries": items[:200],
        }

    if action == "log":
        lim = max(1, min(int(limit), 100))
        argv = [svn_bin, "log", "--non-interactive", "--xml", "-v", "-l", str(lim)]
        if revision:
            argv.extend(["-r", revision])
        argv.extend([*extra, *target_paths])
        rc, out, err, timed_out = run_process(argv, cwd=checkout, timeout=timeout_seconds, encoding="utf-8")
        if timed_out:
            raise TimeoutError("svn log timed out.")
        if rc != 0:
            raise ValueError(f"svn log failed (exit {rc}): {err.strip()[:500]}")
        items = _parse_log_xml(out)
        return {
            "checkout": str(checkout),
            "action": "log",
            "count": len(items),
            "entries": items,
        }

    if action == "info":
        argv = [svn_bin, "info", "--non-interactive", "--xml"]
        if revision:
            argv.extend(["-r", revision])
        argv.extend([*extra, *target_paths])
        rc, out, err, timed_out = run_process(argv, cwd=checkout, timeout=timeout_seconds, encoding="utf-8")
        if timed_out:
            raise TimeoutError("svn info timed out.")
        if rc != 0:
            raise ValueError(f"svn info failed (exit {rc}): {err.strip()[:500]}")
        return {
            "checkout": str(checkout),
            "action": "info",
            "info": _parse_info_xml(out),
        }

    if action == "diff":
        argv = [svn_bin, "diff", "--non-interactive"]
        if revision:
            argv.extend(["-r", revision])
        argv.extend([*extra, *target_paths])
        rc, out, err, timed_out = run_process(argv, cwd=checkout, timeout=timeout_seconds, encoding="utf-8")
        if timed_out:
            raise TimeoutError("svn diff timed out.")
        text, cut = truncate_text(out, max_output_chars)
        return {
            "checkout": str(checkout),
            "action": "diff",
            "exit_code": rc,
            "truncated": cut,
            "stdout": text,
            "stderr": err.strip()[:1000],
        }

    # blame
    argv = [svn_bin, "blame", "--non-interactive", "--xml"]
    if revision:
        argv.extend(["-r", revision])
    argv.extend([*extra, *target_paths[:1]])
    rc, out, err, timed_out = run_process(argv, cwd=checkout, timeout=timeout_seconds, encoding="utf-8")
    if timed_out:
        raise TimeoutError("svn blame timed out.")
    if rc != 0:
        raise ValueError(f"svn blame failed (exit {rc}): {err.strip()[:500]}")
    text, cut = truncate_text(out, max_output_chars)
    return {
        "checkout": str(checkout),
        "action": "blame",
        "truncated": cut,
        "xml": text,
    }


def svn_commit_safe_impl(
    projects,
    *,
    message: str,
    targets: list[str],
    timeout_seconds: float = 60.0,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    """Commit via UTF-8 message file + --encoding UTF-8 and verify with svn log --xml."""
    clean_msg = message.replace("\r\n", "\n").strip()
    if not clean_msg:
        raise ValueError("Commit message must not be empty.")
    if not targets:
        raise ValueError("Explicit target paths are required for svn_commit_safe.")

    svn_bin = _require_svn()
    _, _, checkout = projects.select(project, worktree)
    resolved_rels: list[str] = []
    for t in targets[:80]:
        p = resolve_inside(projects, checkout, t)
        resolved_rels.append(p.relative_to(checkout).as_posix() or ".")

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile("wb", suffix=".txt", prefix="gbxqm_msg_", delete=False) as tf:
            tf.write(clean_msg.encode("utf-8"))
            tmp_path = Path(tf.name)
        argv = [
            svn_bin, "commit", "--non-interactive",
            "--encoding", "UTF-8",
            "--file", str(tmp_path),
            "--", *resolved_rels,
        ]
        rc, out, err, timed_out = run_process(argv, cwd=checkout, timeout=timeout_seconds, encoding="utf-8")
        if timed_out:
            raise TimeoutError("svn commit timed out.")
        if rc != 0:
            raise ValueError(f"svn commit failed (exit {rc}): {(err or out).strip()[:1000]}")
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    m = _COMMITTED_REV_RE.search(out)
    rev = int(m.group(1) or m.group(2)) if m else None
    verified = False
    readback_msg = None
    if rev is not None:
        v_rc, v_out, _, v_to = run_process(
            [svn_bin, "log", "--non-interactive", "--xml", "-r", str(rev), resolved_rels[0]],
            cwd=checkout, timeout=20.0, encoding="utf-8",
        )
        if not v_to and v_rc == 0:
            logs = _parse_log_xml(v_out)
            if logs:
                readback_msg = (logs[0].get("message") or "").replace("\r\n", "\n").strip()
                verified = (readback_msg == clean_msg)

    return {
        "checkout": str(checkout),
        "revision": rev,
        "targets": resolved_rels,
        "encoding_verified": verified,
        "expected_message": clean_msg,
        "readback_message": readback_msg,
        "stdout": out.strip()[:2000],
    }
