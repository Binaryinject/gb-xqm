"""Bridge to ProjectXQM's native AI environment: .mcp.json servers, .agents/skills, SetupAiEnv, and openspec."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

from .common import _win_creationflags, build_env, find_rg, find_svn, find_system_python, find_unity, hidden_startupinfo, resolve_inside, run_process, truncate_text

# Strict read-only allowlists for proxied project MCP servers.
CODEBASE_MEMORY_READ_TOOLS = frozenset({
    "list_projects",
    "index_status",
    "get_architecture",
    "search_graph",
    "search_code",
    "trace_path",
    "get_code_snippet",
    "get_file_outline",
    "get_graph_schema",
    "check_index_coverage",
    "query_graph",
    "detect_changes",
    "compare_graphs",
})

LUBAN_READ_TOOLS = frozenset({
    "list_tables",
    "describe",
    "get_schema",
    "search_docs",
    "validate",
})

LUBAN_EXEC_TOOLS = frozenset({"generate"})


def _resolve_command(cmd: str) -> str:
    found = shutil.which(cmd)
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = {
        "codebase-memory-mcp": [
            Path.home() / ".local" / "bin" / "codebase-memory-mcp.exe",
            Path(local_app) / "Programs" / "codebase-memory-mcp" / "codebase-memory-mcp.exe" if local_app else None,
        ],
        "node": [Path(r"C:\Program Files\nodejs\node.exe")],
        "openspec": [
            Path(os.environ.get("APPDATA", "")) / "npm" / "openspec.cmd",
            Path(os.environ.get("APPDATA", "")) / "npm" / "openspec.ps1",
        ],
    }
    for cand in candidates.get(cmd, ()):
        if cand and cand.is_file():
            return str(cand)
    return cmd


class _StdioMcpSession:
    """Lightweight persistent stdio JSON-RPC client for a project .mcp.json server."""

    def __init__(self, key: str, command: str, args: list[str], cwd: Path, env_extra: dict[str, str] | None = None):
        self.key = key
        self.command = command
        self.args = args
        self.cwd = cwd
        self.env_extra = env_extra or {}
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.next_id = 1
        self.tools_cache: list[dict[str, Any]] | None = None
        self._stderr_buf = bytearray()
        self._stderr_lock = threading.Lock()

    def _drain_stderr(self, pipe) -> None:
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                with self._stderr_lock:
                    self._stderr_buf.extend(chunk)
                    if len(self._stderr_buf) > 4096:
                        del self._stderr_buf[:-4096]
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def stderr_tail(self) -> str:
        with self._stderr_lock:
            return self._stderr_buf.decode("utf-8", errors="replace").strip()

    def _start(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        with self._stderr_lock:
            self._stderr_buf.clear()
        env = build_env()
        env.update(self.env_extra)
        resolved = _resolve_command(self.command)
        self.proc = subprocess.Popen(
            [resolved, *self.args],
            cwd=str(self.cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            startupinfo=hidden_startupinfo(),
            creationflags=_win_creationflags(),
        )
        if self.proc.stderr is not None:
            threading.Thread(
                target=self._drain_stderr, args=(self.proc.stderr,),
                name=f"GbXqmMcpErr-{self.key}", daemon=True,
            ).start()
        self.next_id = 1
        self.tools_cache = None
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "gb-xqm", "version": "0.1.0"},
            },
            timeout=20.0,
        )
        self._notify("notifications/initialized", {})

    def _send(self, payload: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(raw)
        self.proc.stdin.flush()

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _read_message(self, expected_id: int, timeout: float) -> dict[str, Any]:
        assert self.proc is not None and self.proc.stdout is not None
        result_box: list[dict[str, Any]] = []
        err_box: list[BaseException] = []

        def reader() -> None:
            try:
                assert self.proc is not None and self.proc.stdout is not None
                while True:
                    line = self.proc.stdout.readline()
                    if not line:
                        raise EOFError(f"MCP server {self.key!r} closed stdout.")
                    text = line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    # Support Content-Length framed servers just in case.
                    if text.lower().startswith("content-length:"):
                        length = int(text.split(":", 1)[1].strip())
                        while True:
                            hdr = self.proc.stdout.readline()
                            if not hdr or hdr.strip() == b"":
                                break
                        body = self.proc.stdout.read(length)
                        msg = json.loads(body.decode("utf-8", errors="replace"))
                    else:
                        msg = json.loads(text)
                    if msg.get("id") == expected_id:
                        result_box.append(msg)
                        return
            except BaseException as exc:
                err_box.append(exc)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            tail = self.stderr_tail()
            self.close()
            suffix = f" stderr={tail!r}" if tail else ""
            raise TimeoutError(f"MCP server {self.key!r} timed out after {timeout}s.{suffix}")
        if err_box:
            tail = self.stderr_tail()
            self.close()
            suffix = f" stderr={tail!r}" if tail else ""
            raise RuntimeError(f"MCP server {self.key!r} failed: {err_box[0]}{suffix}")
        return result_box[0]

    def _rpc(self, method: str, params: dict[str, Any], timeout: float = 30.0) -> Any:
        req_id = self.next_id
        self.next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        reply = self._read_message(req_id, timeout)
        if "error" in reply:
            raise ValueError(f"MCP error from {self.key!r}: {reply['error']}")
        return reply.get("result")

    def list_tools(self) -> list[dict[str, Any]]:
        with self.lock:
            self._start()
            if self.tools_cache is None:
                res = self._rpc("tools/list", {}, timeout=20.0) or {}
                self.tools_cache = res.get("tools") or []
            return self.tools_cache

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 45.0) -> Any:
        from gb_core.mcp_client import is_transport_error

        with self.lock:
            for attempt in range(2):
                self._start()
                try:
                    return self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
                except Exception as exc:
                    if attempt == 0 and is_transport_error(exc):
                        self.close()
                        continue
                    raise

    def close(self) -> None:
        proc = self.proc
        self.proc = None
        self.tools_cache = None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


class ProjectMcpHub:
    """Manages persistent stdio MCP sessions declared in checkout `.mcp.json`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[tuple[str, str], _StdioMcpSession] = {}
        atexit.register(self.close_all)

    def _load_config(self, checkout: Path) -> dict[str, dict[str, Any]]:
        cfg_path = checkout / ".mcp.json"
        if not cfg_path.is_file():
            return {}
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        servers = data.get("mcpServers") or {}
        return servers if isinstance(servers, dict) else {}

    def _get_session(self, checkout: Path, server_name: str) -> _StdioMcpSession:
        servers = self._load_config(checkout)
        spec = servers.get(server_name)
        if not spec:
            raise ValueError(f"MCP server {server_name!r} is not configured in {checkout / '.mcp.json'}. Available: {sorted(servers)}")
        cmd = str(spec.get("command") or "").strip()
        if not cmd:
            raise ValueError(f"MCP server {server_name!r} has empty command in .mcp.json.")
        args = [str(a) for a in (spec.get("args") or [])]
        env_extra = {str(k): str(v) for k, v in (spec.get("env") or {}).items()}
        key = (str(checkout.resolve()), server_name)
        with self._lock:
            sess = self._sessions.get(key)
            if sess is None:
                sess = _StdioMcpSession(f"{checkout.name}:{server_name}", cmd, args, checkout, env_extra)
                self._sessions[key] = sess
            return sess

    def call(self, checkout: Path, server_name: str, tool_name: str, arguments: dict[str, Any], timeout: float = 45.0) -> Any:
        sess = self._get_session(checkout, server_name)
        return sess.call_tool(tool_name, arguments, timeout=timeout)

    def list_tools(self, checkout: Path, server_name: str) -> list[dict[str, Any]]:
        sess = self._get_session(checkout, server_name)
        return sess.list_tools()

    def configured_servers(self, checkout: Path) -> list[str]:
        return sorted(self._load_config(checkout).keys())

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in sessions:
            s.close()

    def prewarm(self, checkout: Path, server_names: list[str] | None = None, *, delay_seconds: float = 3.0) -> None:
        """Lazily initialize .mcp.json stdio servers in a background daemon thread."""
        if os.environ.get("GB_XQM_DISABLE_PREWARM", "").strip() in ("1", "true", "yes"):
            return
        targets = server_names if server_names is not None else self.configured_servers(checkout)
        if not targets:
            return

        def _worker() -> None:
            if delay_seconds > 0:
                import time
                time.sleep(delay_seconds)
            for name in targets:
                try:
                    self.list_tools(checkout, name)
                except Exception:
                    pass

        threading.Thread(target=_worker, name="GbXqmMcpPrewarm", daemon=True).start()


MCP_HUB = ProjectMcpHub()
_SKILL_LIST_CACHE: dict[tuple[str, float], dict[str, Any]] = {}
_SKILL_FILE_CACHE: dict[tuple[str, float], tuple[str, bool]] = {}


def _simplify_mcp_result(result: Any, max_chars: int = 24_000) -> dict[str, Any]:
    if not isinstance(result, dict):
        text, cut = truncate_text(str(result), max_chars)
        return {"text": text, "truncated": cut}
    if result.get("structuredContent") is not None:
        return {
            "is_error": bool(result.get("isError")),
            "structured": result["structuredContent"],
        }
    parts: list[str] = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
    joined = "\n".join(parts)
    text, cut = truncate_text(joined, max_chars)
    return {"is_error": bool(result.get("isError")), "text": text, "truncated": cut}


def _find_luban_conf(checkout: Path) -> str | None:
    env_root = os.environ.get("XQM_DATASHEET")
    candidates = [
        Path(env_root) / "luban.conf" if env_root else None,
        checkout.parent / "chess" / "doc" / "datasheet" / "luban.conf",
        checkout.parent / "doc" / "datasheet" / "luban.conf",
        checkout.parent / "datasheet" / "luban.conf",
        checkout / "doc" / "datasheet" / "luban.conf",
    ]
    for cand in candidates:
        if cand and cand.is_file():
            return str(cand.resolve())
    return None


def xqm_mcp_call_impl(
    projects,
    *,
    server_name: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    allowlist: frozenset[str],
    timeout: float = 45.0,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    if tool_name not in allowlist:
        raise PermissionError(
            f"Tool {tool_name!r} is not allowed on {server_name!r}. Allowed: {sorted(allowlist)}"
        )
    _, _, checkout = projects.select(project, worktree)
    call_args = dict(arguments or {})
    if server_name == "luban" and tool_name in {"list_tables", "get_schema", "describe", "validate"} and not call_args.get("conf"):
        conf = _find_luban_conf(checkout)
        if conf:
            call_args["conf"] = conf
    res = MCP_HUB.call(checkout, server_name, tool_name, call_args, timeout=timeout)
    return {
        "checkout": str(checkout),
        "server": server_name,
        "tool": tool_name,
        **_simplify_mcp_result(res),
    }


def xqm_skill_impl(
    projects,
    *,
    skill: str | None = None,
    subpath: str = "SKILL.md",
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    _, _, checkout = projects.select(project, worktree)
    skills_dir = checkout / ".agents" / "skills"
    if not skills_dir.is_dir():
        raise FileNotFoundError(f"Skills directory not found: {skills_dir}")

    if not skill:
        try:
            dir_mtime = skills_dir.stat().st_mtime
        except OSError:
            dir_mtime = 0.0
        cache_key = (str(skills_dir.resolve()), dir_mtime)
        cached = _SKILL_LIST_CACHE.get(cache_key)
        if cached is not None:
            return cached
        items: list[dict] = []
        for entry in sorted(skills_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            md = entry / "SKILL.md"
            desc = ""
            if md.is_file():
                head = md.read_text(encoding="utf-8-sig", errors="replace")[:1500]
                for line in head.splitlines():
                    if line.lower().startswith("description:"):
                        desc = line.split(":", 1)[1].strip().strip('"').strip("'")
                        break
            items.append({"name": entry.name, "has_skill_md": md.is_file(), "description": desc[:240]})
        result = {"checkout": str(checkout), "count": len(items), "skills": items}
        _SKILL_LIST_CACHE.clear()
        _SKILL_LIST_CACHE[cache_key] = result
        return result

    if "/" in skill or "\\" in skill or ".." in skill:
        raise ValueError("Invalid skill name.")
    target = resolve_inside(projects, checkout, f".agents/skills/{skill}/{subpath}")
    if not target.is_file():
        raise FileNotFoundError(f"Skill file not found: {target}")
    file_mtime = target.stat().st_mtime
    fkey = (str(target.resolve()), file_mtime)
    fcached = _SKILL_FILE_CACHE.get(fkey)
    if fcached is None:
        fcached = truncate_text(target.read_text(encoding="utf-8-sig", errors="replace"), 28_000)
        if len(_SKILL_FILE_CACHE) > 64:
            _SKILL_FILE_CACHE.clear()
        _SKILL_FILE_CACHE[fkey] = fcached
    text, cut = fcached
    return {
        "checkout": str(checkout),
        "skill": skill,
        "path": target.relative_to(checkout).as_posix(),
        "truncated": cut,
        "content": text,
    }


def xqm_env_status_impl(
    projects,
    *,
    run_setup_probe: bool = False,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    _, _, checkout = projects.select(project, worktree)
    skills_dir = checkout / ".agents" / "skills"
    skill_count = sum(1 for p in skills_dir.iterdir() if p.is_dir() and not p.name.startswith(".")) if skills_dir.is_dir() else 0
    servers = MCP_HUB.configured_servers(checkout)
    openspec_bin = _resolve_command("openspec")
    cbm_bin = _resolve_command("codebase-memory-mcp")
    status: dict[str, Any] = {
        "checkout": str(checkout),
        "vcs": "svn" if (checkout / ".svn").is_dir() else ("git" if (checkout / ".git").exists() else "none"),
        "mcp_json_servers": servers,
        "skills_count": skill_count,
        "has_workflow_index": (checkout / ".agents" / "workflows" / "index.py").is_file(),
        "tools": {
            "rg": find_rg(),
            "svn": find_svn(),
            "unity": find_unity(),
            "python": find_system_python(),
            "codebase_memory_mcp": cbm_bin if Path(cbm_bin).is_file() else None,
            "openspec": openspec_bin if Path(openspec_bin).is_file() else None,
            "node": shutil.which("node"),
        },
        "graph_read_tools": sorted(CODEBASE_MEMORY_READ_TOOLS),
        "luban_read_tools": sorted(LUBAN_READ_TOOLS),
        "luban_exec_tools": sorted(LUBAN_EXEC_TOOLS),
    }
    if run_setup_probe:
        probe_candidates = [
            checkout / "ProjectXQM" / "Tools" / "SetupAiEnv.ps1",
            checkout / "Tools" / "SetupAiEnv.ps1",
        ]
        probe = next((p for p in probe_candidates if p.is_file()), None)
        if probe and os.name == "nt":
            rc, out, err, to = run_process(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(probe), "-Json"],
                cwd=checkout, timeout=30.0,
            )
            if not to and rc == 0:
                try:
                    status["setup_probe"] = json.loads(out)
                except ValueError:
                    status["setup_probe_raw"] = truncate_text(out, 6000)[0]
            else:
                status["setup_probe_error"] = (err or out).strip()[:1000]
    return status


def xqm_openspec_impl(
    projects,
    *,
    action: str = "list",
    target: str | None = None,
    project: str | None = None,
    worktree: str | None = None,
) -> dict:
    if action not in {"list", "show", "status", "validate"}:
        raise ValueError("`action` must be one of: list, show, status, validate.")
    _, _, checkout = projects.select(project, worktree)
    openspec_bin = _resolve_command("openspec")
    if openspec_bin.lower().endswith(".ps1") and os.name == "nt":
        argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", openspec_bin, action]
    else:
        argv = [openspec_bin, action]
    if target:
        if "\x00" in target or target.startswith("-"):
            raise ValueError("Invalid openspec target.")
        argv.append(target)
    rc, out, err, timed_out = run_process(argv, cwd=checkout, timeout=30.0)
    if timed_out:
        raise TimeoutError(f"openspec {action} timed out.")
    text, cut = truncate_text(out, 20_000)
    return {
        "checkout": str(checkout),
        "action": action,
        "exit_code": rc,
        "truncated": cut,
        "stdout": text,
        "stderr": err.strip()[:1000],
    }
