"""Reusable stdio JSON-RPC MCP session with stderr ring buffer and 1x reconnect."""

from __future__ import annotations

import collections
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .win_proc import build_env, hidden_startupinfo, win_creationflags

STDERR_RING_BYTES = 4096


def is_transport_error(exc: BaseException) -> bool:
    """Return True when an exception indicates a dead/broken MCP stdio pipe."""
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, EOFError, OSError)):
        return True
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        return any(k in msg for k in ("closed stdout", "not running", "broken pipe", "eof", "exited"))
    return False


class StdioMcpSession:
    """Persistent line-delimited JSON-RPC 2.0 session over a stdio subprocess."""

    def __init__(
        self,
        key: str,
        command: str,
        args: list[str],
        cwd: Path,
        env_extra: dict[str, str] | None = None,
        *,
        client_name: str = "gb-core",
        client_version: str = "0.1.0",
        stderr_max_bytes: int = STDERR_RING_BYTES,
    ):
        self.key = key
        self.command = command
        self.args = args
        self.cwd = cwd
        self.env_extra = env_extra or {}
        self.client_name = client_name
        self.client_version = client_version
        self.proc: subprocess.Popen[bytes] | None = None
        self.lock = threading.Lock()
        self.next_id = 1
        self.tools_cache: list[dict[str, Any]] | None = None
        self._stderr_max_bytes = stderr_max_bytes
        self._stderr_ring: collections.deque[bytes] = collections.deque()
        self._stderr_bytes = 0
        self._stderr_lock = threading.Lock()
        self._stderr_thread: threading.Thread | None = None

    def _drain_stderr(self, pipe) -> None:
        try:
            while True:
                chunk = pipe.read(512)
                if not chunk:
                    break
                with self._stderr_lock:
                    self._stderr_ring.append(chunk)
                    self._stderr_bytes += len(chunk)
                    while self._stderr_bytes > self._stderr_max_bytes and len(self._stderr_ring) > 1:
                        removed = self._stderr_ring.popleft()
                        self._stderr_bytes -= len(removed)
        except Exception:
            pass

    def stderr_tail(self) -> str:
        with self._stderr_lock:
            raw = b"".join(self._stderr_ring)
        if len(raw) > self._stderr_max_bytes:
            raw = raw[-self._stderr_max_bytes:]
        return raw.decode("utf-8", errors="replace").strip()

    def _format_stderr_suffix(self) -> str:
        tail = self.stderr_tail()
        return f" | stderr: {tail[-600:]}" if tail else ""

    def _start(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        with self._stderr_lock:
            self._stderr_ring.clear()
            self._stderr_bytes = 0
        self.proc = subprocess.Popen(
            [self.command, *self.args],
            cwd=str(self.cwd),
            env=build_env(self.env_extra),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            startupinfo=hidden_startupinfo(),
            creationflags=win_creationflags(),
        )
        if self.proc.stderr is not None:
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr,
                args=(self.proc.stderr,),
                name=f"McpStderr-{self.key[:24]}",
                daemon=True,
            )
            self._stderr_thread.start()
        self.next_id = 1
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": self.client_name, "version": self.client_version},
            },
            timeout=20.0,
        )
        self._notify("notifications/initialized", {})
        self.tools_cache = None

    def _write_json(self, obj: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._write_json({"jsonrpc": "2.0", "method": method, "params": params})

    def _read_message(self, expected_id: int, timeout: float) -> dict[str, Any]:
        assert self.proc is not None and self.proc.stdout is not None
        deadline = time.monotonic() + timeout
        result_holder: dict[str, Any] = {}
        error_holder: dict[str, BaseException] = {}
        done = threading.Event()

        def _reader() -> None:
            try:
                assert self.proc is not None and self.proc.stdout is not None
                while True:
                    raw = self.proc.stdout.readline()
                    if not raw:
                        error_holder["err"] = RuntimeError(
                            f"MCP server {self.key!r} closed stdout unexpectedly.{self._format_stderr_suffix()}"
                        )
                        return
                    text = raw.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        msg = json.loads(text)
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and msg.get("id") == expected_id:
                        result_holder["msg"] = msg
                        return
            except BaseException as exc:
                error_holder["err"] = exc
            finally:
                done.set()

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        if not done.wait(max(0.5, deadline - time.monotonic())):
            raise TimeoutError(f"MCP call to {self.key!r} timed out after {timeout:.0f}s.{self._format_stderr_suffix()}")
        if "err" in error_holder:
            raise error_holder["err"]
        return result_holder["msg"]

    def _rpc(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        req_id = self.next_id
        self.next_id += 1
        self._write_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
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
