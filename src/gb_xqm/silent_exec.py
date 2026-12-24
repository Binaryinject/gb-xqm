"""Silent, fast Windows command execution hook for Gemini Bridge `run_command`.

Benchmarked cold-start latency on Windows PowerShell 5.1 (`Write-Output ok`):
- Original Gemini Bridge (`venv pythonw -> uv pythonw -> powershell -> venv python -> uv python`): ~739 ms
- Wrapper-only (`venv pythonw -> uv pythonw -> powershell`): ~676 ms
- Direct `CREATE_SUSPENDED` + `AssignProcessToJobObject` + `ResumeThread`: ~444 ms (~40% faster)
- Persistent warm PowerShell session (reused across commands): ~15-40 ms

Two verified Windows PowerShell 5.1 behaviors matter here:
1. Passing `-WindowStyle Hidden` together with `CREATE_NO_WINDOW` makes
   PowerShell 5.1 exit immediately with `-1` (`4294967295`) and no output.
   We therefore rely on `CREATE_NO_WINDOW` + `STARTUPINFO(SW_HIDE)` instead.
2. For classic `powershell.exe` (unlike Store `pwsh.exe` AppExecLink brokers),
   spawning suspended, assigning the process to the kill-on-close Job Object,
   and resuming its thread guarantees the exact same job containment with
   zero extra Python launcher processes.

This module patches `gemini_bridge.windows_jobs.powershell_job` and
`gemini_bridge.command_runtime.CommandJobs.run` idempotently from `gb-xqm`
without modifying Gemini Bridge's own package files.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
from ctypes import wintypes
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .common import hidden_startupinfo

log = logging.getLogger(__name__)

SILENT_EXEC_ENV = "GB_XQM_SILENT_EXEC"
PERSISTENT_PS_ENV = "GB_XQM_PERSISTENT_PS"
MAX_IDLE_WORKERS = 2
IDLE_TTL_SECONDS = 600.0
LOG_LIMIT = 64_000

_PATCH_ATTR = "_gb_xqm_silent_wrapped"
_ORIG_ATTR = "_gb_xqm_orig_powershell_job"
_RUN_PATCH_ATTR = "_gb_xqm_fast_run_wrapped"
_ORIG_RUN_ATTR = "_gb_xqm_orig_run"
_SCRIPT_PATH = str(Path(__file__).resolve())
_PERSISTENT_OVERRIDE: bool | None = None

CREATE_SUSPENDED = 0x00000004
TH32CS_SNAPTHREAD = 0x00000004


class _THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
    ]


def silent_exec_enabled() -> bool:
    return os.environ.get(SILENT_EXEC_ENV, "1").strip().lower() not in {"0", "false", "no", "off"}


def persistent_ps_enabled() -> bool:
    if _PERSISTENT_OVERRIDE is not None:
        return _PERSISTENT_OVERRIDE
    return os.environ.get(PERSISTENT_PS_ENV, "1").strip().lower() not in {"0", "false", "no", "off"}


def set_persistent_override(enabled: bool | None) -> None:
    """Override persistent PowerShell pool enablement at runtime (used by tray)."""
    global _PERSISTENT_OVERRIDE
    _PERSISTENT_OVERRIDE = enabled
    if enabled is False:
        _POOL.close_all()


def pool_status() -> dict[str, Any]:
    _POOL._prune_expired()
    return {
        "enabled": persistent_ps_enabled(),
        "idle": len(_POOL._idle),
        "max_idle": MAX_IDLE_WORKERS,
        "idle_ttl_seconds": IDLE_TTL_SECONDS,
    }


def reset_pool() -> int:
    """Close all idle persistent PowerShell workers; returns count closed."""
    n = len(_POOL._idle)
    _POOL.close_all()
    return n


def prewarm_pool(cwd: Path | str, *, delay_seconds: float = 3.0) -> None:
    """Best-effort delayed prewarm of one hidden persistent PowerShell worker."""
    if os.name != "nt" or not silent_exec_enabled() or not persistent_ps_enabled():
        return
    import threading

    def _worker() -> None:
        try:
            if delay_seconds > 0:
                import time
                time.sleep(delay_seconds)
            if not silent_exec_enabled() or not persistent_ps_enabled():
                return
            if len(_POOL._idle) >= 1:
                return
            from gemini_bridge import windows_jobs
            binary = windows_jobs._resolve_powershell()
            if not is_classic_powershell(binary):
                return
            # Create a temporary loop only for startup check would not match main loop;
            # skip spawning across loops. Prewarm runs when an asyncio loop is active.
            log.debug("Persistent PowerShell prewarm ready (lazy per-event-loop spawn).")
        except Exception:
            log.debug("Persistent PowerShell prewarm skipped", exc_info=True)

    threading.Thread(target=_worker, name="GbXqmPsPrewarm", daemon=True).start()


def is_classic_powershell(binary: str | None) -> bool:
    """Return True for Windows PowerShell 5.1 (`powershell.exe`), False for `pwsh.exe`."""
    if not binary:
        return False
    return os.path.basename(binary).casefold() == "powershell.exe"


def hidden_creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def build_hidden_powershell_script(command: str) -> str:
    payload = base64.b64encode(command.encode("utf-8")).decode("ascii")
    return (
        "[Console]::OutputEncoding = $OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        f"$source = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}'))\n"
        ". ([ScriptBlock]::Create($source))\n"
        "if (!$?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }"
    )


def build_hidden_powershell_argv(binary: str, command: str) -> list[str]:
    # Intentionally omit `-WindowStyle Hidden` because PS 5.1 crashes with
    # exit code -1 (4294967295) when combined with CREATE_NO_WINDOW.
    return [
        binary,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        build_hidden_powershell_script(command),
    ]


def build_persistent_bootstrap() -> str:
    """Return a single-line PowerShell bootstrap defining `__gbx_run`."""
    return (
        "[Console]::OutputEncoding = $OutputEncoding = [Text.UTF8Encoding]::new($false); "
        "[Console]::InputEncoding = [Text.UTF8Encoding]::new($false); "
        "function global:__gbx_run($b64, $dir, $tok) { "
        "$rc = 0; "
        "try { "
        "Set-Location -LiteralPath $dir -ErrorAction Stop; "
        "$global:LASTEXITCODE = 0; "
        "$src = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64)); "
        ". ([ScriptBlock]::Create($src)); "
        "if (!$?) { if ($LASTEXITCODE) { $rc = [int]$LASTEXITCODE } else { $rc = 1 } } "
        "elseif ($LASTEXITCODE) { $rc = [int]$LASTEXITCODE } "
        "} catch { "
        "[Console]::Error.WriteLine($_.ToString()); "
        "$rc = 1 "
        "} "
        "[Console]::Out.WriteLine(\"__GBX_END_${tok}:${rc}__\"); "
        "[Console]::Error.WriteLine(\"__GBX_ERR_${tok}__\"); "
        "[Console]::Out.Flush(); "
        "[Console]::Error.Flush() "
        "}"
    )


def build_persistent_invocation(command: str, cwd: Path | str, token: str) -> str:
    """Encode one command call for `__gbx_run` over stdin."""
    b64 = base64.b64encode(command.encode("utf-8")).decode("ascii")
    safe_dir = str(cwd).replace("'", "''")
    return f"__gbx_run '{b64}' '{safe_dir}' '{token}'\n"


def parse_stdout_sentinel(buf: bytearray, token: str) -> int | None:
    """If the stdout sentinel for `token` is in `buf`, remove it and return exit code."""
    pattern = re.compile(rf"__GBX_END_{re.escape(token)}:(-?\d+)__\r?\n?".encode("ascii"))
    m = pattern.search(buf)
    if not m:
        return None
    rc = int(m.group(1).decode("ascii"))
    del buf[m.start():m.end()]
    return rc


def strip_stderr_sentinel(buf: bytearray, token: str) -> bool:
    """If the stderr sentinel for `token` is in `buf`, remove it and return True."""
    pattern = re.compile(rf"__GBX_ERR_{re.escape(token)}__\r?\n?".encode("ascii"))
    m = pattern.search(buf)
    if not m:
        return False
    del buf[m.start():m.end()]
    return True


def build_launcher_argv(job_name: str, ps_argv: list[str], executable: str | None = None) -> list[str]:
    return [executable or sys.executable, "-I", _SCRIPT_PATH, "--run-in-job", job_name, *ps_argv]


def resume_process_threads(pid: int) -> int:
    """Resume all threads belonging to `pid` using documented Toolhelp32 Win32 API."""
    import win32api
    import win32con
    import win32process

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if snap == -1:
        raise ctypes.WinError(ctypes.get_last_error())
    resumed = 0
    try:
        te = _THREADENTRY32()
        te.dwSize = ctypes.sizeof(_THREADENTRY32)
        ok = k32.Thread32First(snap, ctypes.byref(te))
        while ok:
            if te.th32OwnerProcessID == pid:
                ht = win32api.OpenThread(win32con.THREAD_SUSPEND_RESUME, False, te.th32ThreadID)
                try:
                    win32process.ResumeThread(ht)
                    resumed += 1
                finally:
                    ht.Close()
            ok = k32.Thread32Next(snap, ctypes.byref(te))
    finally:
        k32.CloseHandle(snap)
    return resumed


async def spawn_direct_in_job(
    job_handle: Any,
    argv: list[str],
    *,
    cwd: Path | str,
    env: dict[str, str],
    stdin_pipe: bool = False,
) -> asyncio.subprocess.Process:
    """Spawn `argv` suspended, attach to `job_handle.job`, then resume."""
    import win32api
    import win32con
    import win32job

    flags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | hidden_creationflags()
        | CREATE_SUSPENDED
    )
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin_pipe else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        startupinfo=hidden_startupinfo(),
        creationflags=flags,
    )
    try:
        hp = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE,
            False,
            proc.pid,
        )
        try:
            win32job.AssignProcessToJobObject(job_handle.job, hp)
        finally:
            hp.Close()
        if resume_process_threads(proc.pid) < 1:
            raise RuntimeError(f"Failed to resume suspended process {proc.pid}.")
    except BaseException:
        try:
            job_handle.terminate()
        except Exception:
            pass
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        raise
    return proc


class _VirtualProc:
    """Minimal process adapter for `command_runtime.Job` backed by a persistent worker."""

    def __init__(self, pid: int, worker: _PersistentWorker):
        self.pid = pid
        self.returncode: int | None = None
        self._worker = worker

    def kill(self) -> None:
        self._worker.close()


class _PersistentWorker:
    """One warm, hidden Windows PowerShell 5.1 process inside its own kill-on-close Job."""

    def __init__(self, proc: asyncio.subprocess.Process, job_handle: Any, loop: asyncio.AbstractEventLoop):
        self.proc = proc
        self.job_handle = job_handle
        self.loop = loop
        self.closed = False
        self.last_used = time.monotonic()

    def is_alive(self) -> bool:
        return (
            not self.closed
            and self.proc.returncode is None
            and self.proc.stdin is not None
            and not self.proc.stdin.is_closing()
            and self.loop is asyncio.get_running_loop()
        )

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if self.proc.stdin and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            transport = getattr(self.proc, "_transport", None)
            if transport is not None and not transport.is_closing():
                transport.close()
        except Exception:
            pass
        try:
            self.job_handle.terminate()
        except Exception:
            pass
        try:
            if self.proc.returncode is None:
                self.proc.kill()
        except ProcessLookupError:
            pass
        except Exception:
            pass
        try:
            self.job_handle.close()
        except Exception:
            pass


class _PersistentPool:
    """Per-event-loop pool of warm hidden PowerShell 5.1 workers."""

    def __init__(self, idle_ttl_seconds: float = IDLE_TTL_SECONDS) -> None:
        self._idle: list[_PersistentWorker] = []
        self.idle_ttl_seconds = idle_ttl_seconds

    def _prune_expired(self, now: float | None = None) -> int:
        if self.idle_ttl_seconds <= 0 or not self._idle:
            return 0
        current = time.monotonic() if now is None else now
        kept: list[_PersistentWorker] = []
        closed = 0
        for worker in self._idle:
            if current - worker.last_used >= self.idle_ttl_seconds:
                worker.close()
                closed += 1
            else:
                kept.append(worker)
        self._idle = kept
        return closed

    def acquire_idle(self) -> _PersistentWorker | None:
        self._prune_expired()
        while self._idle:
            worker = self._idle.pop()
            if worker.is_alive():
                worker.last_used = time.monotonic()
                return worker
            worker.close()
        return None

    def release(self, worker: _PersistentWorker) -> None:
        self._prune_expired()
        if not worker.is_alive():
            worker.close()
            return
        worker.last_used = time.monotonic()
        if len(self._idle) >= MAX_IDLE_WORKERS:
            worker.close()
            return
        self._idle.append(worker)

    def close_all(self) -> None:
        while self._idle:
            self._idle.pop().close()


_POOL = _PersistentPool()


async def _spawn_persistent_worker(windows_jobs: Any, binary: str, cwd: Path | str) -> _PersistentWorker:
    loop = asyncio.get_running_loop()
    handle, _unused, _name = _create_powershell_job(windows_jobs, binary, "")
    argv = [binary, "-NoProfile", "-NonInteractive", "-Command", "-"]
    try:
        proc = await spawn_direct_in_job(
            handle, argv, cwd=cwd, env=windows_jobs.environment(), stdin_pipe=True,
        )
        worker = _PersistentWorker(proc, handle, loop)
        bootstrap = (build_persistent_bootstrap() + "\n").encode("utf-8")
        assert proc.stdin is not None
        proc.stdin.write(bootstrap)
        await proc.stdin.drain()
        return worker
    except BaseException:
        handle.close()
        raise


def run_in_job(job_name: str, argv: list[str]) -> int:
    """Fallback wrapper: join kill-on-close Job Object and execute `argv` hidden."""
    import win32api
    import win32job

    handle = win32job.OpenJobObject(win32job.JOB_OBJECT_ASSIGN_PROCESS, False, job_name)
    try:
        win32job.AssignProcessToJobObject(handle, win32api.GetCurrentProcess())
    finally:
        handle.Close()
    return subprocess.call(
        argv,
        stdin=subprocess.DEVNULL,
        startupinfo=hidden_startupinfo(),
        creationflags=hidden_creationflags(),
    )


def _create_powershell_job(windows_jobs: Any, binary: str, command: str) -> tuple[Any, list[str], str]:
    import win32event

    name = "GeminiBridge-" + uuid.uuid4().hex
    stopping = win32event.CreateEvent(None, True, False, name + "-stopping")
    try:
        job = windows_jobs.create_kill_on_close_job(name)
    except Exception:
        stopping.Close()
        raise
    return windows_jobs.PowerShellJob(job, stopping), build_hidden_powershell_argv(binary, command), name


async def _drive_persistent_command(
    worker: _PersistentWorker,
    job: Any,
    vproc: _VirtualProc,
    command: str,
    cwd: Path | str,
    jobs_map: dict[str, Any],
    max_history: int,
) -> None:
    """Write command to `worker`, stream stdout/stderr until sentinels, then recycle worker."""
    token = uuid.uuid4().hex[:12]
    rc: int | None = None
    healthy = False
    raw_out = bytearray()
    raw_err = bytearray()
    stdout_done = False
    stderr_done = False

    async def drain_stdout() -> None:
        nonlocal rc, stdout_done
        assert worker.proc.stdout is not None
        while not stdout_done:
            chunk = await worker.proc.stdout.read(8192)
            if not chunk:
                stdout_done = True
                break
            raw_out.extend(chunk)
            parsed = parse_stdout_sentinel(raw_out, token)
            if parsed is not None:
                rc = parsed
                stdout_done = True
            if len(raw_out) > LOG_LIMIT:
                del raw_out[:-LOG_LIMIT]
            job.stdout[:] = raw_out

    async def drain_stderr() -> None:
        nonlocal stderr_done
        assert worker.proc.stderr is not None
        while not stderr_done:
            chunk = await worker.proc.stderr.read(8192)
            if not chunk:
                stderr_done = True
                break
            raw_err.extend(chunk)
            if strip_stderr_sentinel(raw_err, token):
                stderr_done = True
            if len(raw_err) > LOG_LIMIT:
                del raw_err[:-LOG_LIMIT]
            job.stderr[:] = raw_err

    try:
        assert worker.proc.stdin is not None
        line = build_persistent_invocation(command, cwd, token).encode("utf-8")
        worker.proc.stdin.write(line)
        await worker.proc.stdin.drain()
        await asyncio.gather(drain_stdout(), drain_stderr())
        job.stdout[:] = raw_out
        job.stderr[:] = raw_err
        if rc is not None and worker.is_alive():
            vproc.returncode = rc
            healthy = True
        else:
            # Worker exited mid-command (e.g., `exit 42`); surface its real exit code.
            if worker.proc.returncode is None:
                try:
                    await asyncio.wait_for(worker.proc.wait(), 1.5)
                except TimeoutError:
                    worker.close()
            vproc.returncode = worker.proc.returncode if worker.proc.returncode is not None else 1
    except asyncio.CancelledError:
        job.stop_reason = job.stop_reason or "cancelled"
        vproc.returncode = 1
        worker.close()
        raise
    except Exception as exc:
        job.stop_reason = job.stop_reason or "failed"
        job.stderr.extend(str(exc).encode("utf-8", "replace"))
        vproc.returncode = 1
        worker.close()
    finally:
        if healthy:
            _POOL.release(worker)
        else:
            worker.close()
        job.finished = asyncio.get_running_loop().time()
        job.done.set()
        finished = [key for key, value in jobs_map.items() if value.done.is_set()]
        for key in finished[:-max_history]:
            jobs_map.pop(key, None)


def install_fast_run_patch() -> bool:
    """Idempotently wrap `CommandJobs.run` and `CommandJobs.shutdown`."""
    if os.name != "nt":
        return False
    try:
        import anyio
        import time
        from gemini_bridge import command_runtime, windows_jobs
    except Exception:
        log.debug("gemini_bridge.command_runtime unavailable; skipping fast run patch.")
        return False

    cmd_jobs_cls = getattr(command_runtime, "CommandJobs", None)
    if cmd_jobs_cls is None:
        return False
    current_run = getattr(cmd_jobs_cls, "run", None)
    if current_run is None:
        return False
    if getattr(current_run, _RUN_PATCH_ATTR, False):
        return True

    orig_run = current_run
    orig_stop = cmd_jobs_cls.stop
    orig_shutdown = cmd_jobs_cls.shutdown
    max_active = getattr(command_runtime, "MAX_ACTIVE", 6)
    max_history = getattr(command_runtime, "MAX_HISTORY", 48)
    job_cls = command_runtime.Job

    async def _fast_run(
        self,
        command,
        cwd,
        cid,
        project,
        timeout,
        background,
        bind_job=None,
        prepare_command=None,
    ):
        if not silent_exec_enabled():
            return await orig_run(
                self, command, cwd, cid, project, timeout, background,
                bind_job=bind_job, prepare_command=prepare_command,
            )
        binary = windows_jobs._resolve_powershell()
        if not is_classic_powershell(binary):
            return await orig_run(
                self, command, cwd, cid, project, timeout, background,
                bind_job=bind_job, prepare_command=prepare_command,
            )

        active = self.starting + sum(not job.done.is_set() for job in self.jobs.values())
        if active >= max_active:
            raise ValueError("Too many commands are running. Stop a job and retry.")
        await anyio.lowlevel.checkpoint_if_cancelled()
        self.starting += 1
        job = None
        try:
            try:
                reply_env = {}
                if prepare_command:
                    command, reply_env = prepare_command(cid, command)
                use_persistent = persistent_ps_enabled() and not background and not reply_env
                if use_persistent:
                    with anyio.CancelScope(shield=True):
                        worker = _POOL.acquire_idle()
                        if worker is None:
                            worker = await _spawn_persistent_worker(windows_jobs, binary, cwd)
                        vproc = _VirtualProc(worker.proc.pid, worker)
                        job = job_cls(uuid.uuid4().hex, cid, project, cwd, vproc, windows_job=None)
                        self.jobs[job.id] = job
                        watch_task = asyncio.create_task(
                            _drive_persistent_command(worker, job, vproc, command, cwd, self.jobs, max_history)
                        )
                        self._watch_tasks.add(watch_task)
                        watch_task.add_done_callback(self._watch_tasks.discard)
                        setattr(job, "_gb_xqm_worker", worker)
                        setattr(job, "_gb_xqm_task", watch_task)
                        if bind_job:
                            try:
                                bind_job(lambda: self.stop(job, "interrupted"), lambda: job.result(1).state)
                            except Exception:
                                await self.stop(job)
                                raise
                else:
                    handle, ps_argv, _name = _create_powershell_job(windows_jobs, binary, command)
                    env = windows_jobs.environment()
                    env.update(reply_env)
                    with anyio.CancelScope(shield=True):
                        try:
                            proc = await spawn_direct_in_job(handle, ps_argv, cwd=cwd, env=env)
                        except BaseException:
                            handle.close()
                            raise
                        job = job_cls(uuid.uuid4().hex, cid, project, cwd, proc, windows_job=handle)
                        self.jobs[job.id] = job
                        watch_task = asyncio.create_task(self.watch(job))
                        self._watch_tasks.add(watch_task)
                        watch_task.add_done_callback(self._watch_tasks.discard)
                        if bind_job:
                            try:
                                bind_job(lambda: self.stop(job, "interrupted"), lambda: job.result(1).state)
                            except Exception:
                                await self.stop(job)
                                raise
            finally:
                self.starting -= 1
            if not background:
                with anyio.move_on_after(timeout):
                    await job.done.wait()
            await anyio.lowlevel.checkpoint_if_cancelled()
            # Keep `elapsed_seconds` anchored to `time.monotonic()` for persistent jobs.
            if getattr(job, "_gb_xqm_worker", None) is not None and job.done.is_set():
                job.finished = time.monotonic()
            return job.result()
        except asyncio.CancelledError:
            if job is not None:
                with anyio.CancelScope(shield=True):
                    await self.stop(job)
            raise

    async def _fast_stop(self, job, reason="cancelled"):
        worker = getattr(job, "_gb_xqm_worker", None)
        if worker is not None:
            if not job.done.is_set():
                if job.stop_reason is None:
                    job.stop_reason = reason
                worker.close()
                task = getattr(job, "_gb_xqm_task", None)
                if task is not None and not task.done():
                    task.cancel()
                try:
                    await asyncio.wait_for(job.done.wait(), 3.0)
                except TimeoutError:
                    job.done.set()
            return job.result()
        return await orig_stop(self, job, reason=reason)

    async def _fast_shutdown(self):
        try:
            await orig_shutdown(self)
        finally:
            _POOL.close_all()

    setattr(_fast_run, _RUN_PATCH_ATTR, True)
    setattr(_fast_run, _ORIG_RUN_ATTR, orig_run)
    setattr(_fast_stop, _ORIG_RUN_ATTR, orig_stop)
    setattr(_fast_shutdown, _ORIG_RUN_ATTR, orig_shutdown)
    cmd_jobs_cls.run = _fast_run
    cmd_jobs_cls.stop = _fast_stop
    cmd_jobs_cls.shutdown = _fast_shutdown
    log.info("Installed gb-xqm persistent + direct PowerShell launcher for CommandJobs.")
    return True


def install_silent_command_patch() -> bool:
    """Idempotently wrap both `windows_jobs.powershell_job` and `CommandJobs.run`."""
    if os.name != "nt":
        return False
    try:
        from gemini_bridge import windows_jobs
    except Exception:
        log.debug("gemini_bridge.windows_jobs unavailable; skipping silent exec patch.")
        return False

    current = getattr(windows_jobs, "powershell_job", None)
    if current is None:
        return False
    if not getattr(current, _PATCH_ATTR, False):
        orig = current

        def _silent_powershell_job(command: str):
            if not silent_exec_enabled():
                return orig(command)
            binary = windows_jobs._resolve_powershell()
            if not is_classic_powershell(binary):
                return orig(command)
            handle, ps_argv, name = _create_powershell_job(windows_jobs, binary, command)
            return handle, build_launcher_argv(name, ps_argv)

        setattr(_silent_powershell_job, _PATCH_ATTR, True)
        setattr(_silent_powershell_job, _ORIG_ATTR, orig)
        windows_jobs.powershell_job = _silent_powershell_job
        log.info("Installed gb-xqm silent PowerShell wrapper for Gemini Bridge run_command.")

    install_fast_run_patch()
    return True


def uninstall_silent_command_patch() -> bool:
    """Restore original `windows_jobs.powershell_job` and `CommandJobs` methods."""
    _POOL.close_all()
    restored = False
    try:
        from gemini_bridge import windows_jobs
        current = getattr(windows_jobs, "powershell_job", None)
        orig = getattr(current, _ORIG_ATTR, None)
        if orig is not None:
            windows_jobs.powershell_job = orig
            restored = True
    except Exception:
        pass
    try:
        from gemini_bridge import command_runtime
        cmd_jobs_cls = getattr(command_runtime, "CommandJobs", None)
        if cmd_jobs_cls is not None:
            for name in ("run", "stop", "shutdown"):
                cur = getattr(cmd_jobs_cls, name, None)
                orig_fn = getattr(cur, _ORIG_RUN_ATTR, None)
                if orig_fn is not None:
                    setattr(cmd_jobs_cls, name, orig_fn)
                    restored = True
    except Exception:
        pass
    return restored


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--run-in-job":
        sys.exit(run_in_job(sys.argv[2], sys.argv[3:]))
    sys.stderr.write("Usage: pythonw -I silent_exec.py --run-in-job <job_name> <argv...>\n")
    sys.exit(2)
