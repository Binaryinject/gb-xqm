"""Zero-patch pystray system tray icon for Gemini Bridge + gb-xqm controls.

Restores a classic Windows notification-area tray icon on shells/desktops where
Gemini Bridge 0.3.0's Windows 11 custom taskbar button is unavailable or skipped.
Uses Gemini Bridge's built-in `desktop_wakeup` file protocol and `runtime.json`,
so it requires zero edits to upstream source code.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from gb_tunnel import (
    WINDOW_WATCH_MUTEX,
    format_check_outcome as _format_check_outcome,
    format_watcher_status_label,
    is_window_watcher_running,
    watcher_script_path,
)

log = logging.getLogger(__name__)


def build_restart_helper_argv(state_dir: Path, pid: int | None = None) -> list[str]:
    """Build a hidden detached pythonw command that waits for `pid` to exit and restarts Bridge."""
    pyw = state_dir / "install" / "venv" / "Scripts" / "pythonw.exe"
    exe = str(pyw if pyw.is_file() else Path(sys.executable))
    target_pid = os.getpid() if pid is None else int(pid)
    script = (
        "import ctypes, subprocess, time; "
        f"pid={target_pid}; "
        "k=getattr(ctypes, 'windll', None); "
        "h=(k.kernel32.OpenProcess(0x00100000, False, pid) if k else 0); "
        "(k.kernel32.WaitForSingleObject(h, 10000) if h else time.sleep(1.5)); "
        "(k.kernel32.CloseHandle(h) if h else None); "
        "time.sleep(0.3); "
        "subprocess.Popen("
        f"[{exe!r}, '-I', '-m', 'gemini_bridge.cli', 'app', '--start-hidden'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=0x08000000 | 0x00000008)"
    )
    return [exe, "-I", "-c", script]


def _load_tray_icon():
    from PIL import Image, ImageDraw

    try:
        import gemini_bridge
        pkg_dir = Path(gemini_bridge.__file__).resolve().parent
        for name in ("icon-128.png", "icon-48.png", "icon-32.png"):
            p = pkg_dir / "ui_assets" / "icons" / name
            if p.is_file():
                return Image.open(p).convert("RGBA")
    except Exception:
        log.debug("Could not load bundled Gemini Bridge icon", exc_info=True)

    # Fallback crisp capsule icon.
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=16, fill=(18, 22, 32, 255), outline=(73, 74, 77, 255), width=3)
    d.ellipse((18, 18, 46, 46), fill=(111, 216, 160, 255))
    return img


def _copy_text(text: str) -> None:
    if not text:
        return
    try:
        import win32clipboard
        import win32con
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        try:
            subprocess.run(["clip.exe"], input=text.encode("utf-16le"), check=False,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            log.debug("Clipboard copy failed", exc_info=True)


def _open_folder(path: Path) -> None:
    if path.exists():
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
        except Exception:
            log.debug("Could not open folder %s", path, exc_info=True)


def format_quota_tooltip(summary: dict) -> str:
    w5 = summary.get("window5h") or {}
    ww = summary.get("weekly") or {}
    u5 = w5.get("usedPercent")
    uw = ww.get("usedPercent")
    show_rem = bool(summary.get("showRemaining"))
    parts: list[str] = []
    if u5 is not None:
        v = w5.get("remainingPercent", 100.0 - u5) if show_rem else u5
        s = f"{int(round(v))}%" if abs(v - round(v)) < 0.05 else f"{v:.1f}%"
        parts.append(f"5h {'余' if show_rem else ''}{s}")
    if uw is not None:
        v = ww.get("remainingPercent", 100.0 - uw) if show_rem else uw
        s = f"{int(round(v))}%" if abs(v - round(v)) < 0.05 else f"{v:.1f}%"
        parts.append(f"周 {'余' if show_rem else ''}{s}")
    if not parts:
        return "Gemini Bridge"
    return "Gemini Bridge · " + " | ".join(parts)


class BridgeTray:
    def __init__(self, state_dir: Path, hud, on_quit: Callable[[], None] | None = None):
        self.state_dir = state_dir
        self.hud = hud
        self.on_quit = on_quit
        self.icon = None
        self.stopped = threading.Event()
        self.thread: threading.Thread | None = None
        self.title_thread: threading.Thread | None = None
        self._watcher_cache: tuple[float, bool] = (0.0, False)
        self._last_check_label: str | None = None
        self._check_busy = False

    def _wake(self, tab: str = "service") -> None:
        wake_file = self.state_dir / "desktop_wakeup"
        try:
            wake_file.write_text(f"tab:{tab}", encoding="utf-8")
        except OSError:
            log.debug("Failed to write desktop_wakeup", exc_info=True)

    def _mcp_url(self) -> str:
        try:
            rt = json.loads((self.state_dir / "runtime.json").read_text(encoding="utf-8"))
            origin = str(rt.get("origin") or "").rstrip("/")
            mcp_path = str(rt.get("mcpPath") or "/mcp")
            if origin:
                return origin + mcp_path
        except (OSError, ValueError):
            pass
        return ""

    def _default_project_dir(self) -> Path | None:
        try:
            cfg = json.loads((self.state_dir / "projects.json").read_text(encoding="utf-8"))
            name = cfg.get("default")
            spec = (cfg.get("projects") or {}).get(name) or {}
            root = spec.get("root")
            if root:
                p = Path(root)
                if p.exists():
                    return p
        except (OSError, ValueError):
            pass
        return None

    def _quota_status_label(self) -> str:
        from .quota_hud import format_updated_age

        summary = self.hud.get_summary() if self.hud else {}
        base = format_quota_tooltip(summary).replace("Gemini Bridge · ", "额度: ").replace("Gemini Bridge", "额度: 暂无 (打开 Gemini 用量页同步)")
        age = format_updated_age(summary.get("updatedAtMs"))
        if age:
            base += f" ({age})"
        tunnel = getattr(self.hud, "tunnel", None)
        if tunnel is not None:
            st = tunnel.status()
            if st != "missing":
                base += f"  ·  隧道: {tunnel.label_zh()}"
        return base

    def _tunnel_toggle_label(self) -> str:
        tunnel = getattr(self.hud, "tunnel", None)
        if tunnel is None:
            return "Pipi 隧道"
        st = tunnel.status()
        if st == "online":
            return "停止 Pipi 隧道"
        if st == "starting":
            return "Pipi 隧道启动中…"
        if st == "stopping":
            return "Pipi 隧道停止中…"
        return "启动 Pipi 隧道 (QUIC)"

    def _toggle_tunnel(self) -> None:
        tunnel = getattr(self.hud, "tunnel", None)
        if tunnel is not None:
            cb = getattr(self.hud, "_invalidate_render", None)
            tunnel.toggle_async(on_change=lambda: (cb and cb(), self._refresh_title()))

    def _start_tunnel_tcp(self) -> None:
        tunnel = getattr(self.hud, "tunnel", None)
        if tunnel is not None:
            cb = getattr(self.hud, "_invalidate_render", None)
            tunnel.start_async("tcp", on_change=lambda: (cb and cb(), self._refresh_title()))

    def _watcher_script(self) -> Path | None:
        p = watcher_script_path(self.state_dir)
        return p if p.is_file() else None

    def _watcher_running(self, *, force: bool = False) -> bool:
        now = time.monotonic()
        ts, cached = self._watcher_cache
        if not force and ts and (now - ts) < 1.5:
            return cached
        val = is_window_watcher_running()
        self._watcher_cache = (now, val)
        return val

    def _watcher_status_label(self) -> str:
        script = self._watcher_script()
        return format_watcher_status_label(
            installed=script is not None,
            running=self._watcher_running() if script is not None else False,
            last_check=self._last_check_label,
        )

    def _watcher_toggle_label(self) -> str:
        return "停止窗口监听" if self._watcher_running() else "启动窗口监听"

    def _toggle_watcher(self) -> None:
        script = self._watcher_script()
        if script is None:
            return
        if self._watcher_running(force=True):
            def _stop() -> None:
                try:
                    ps = (
                        "Get-CimInstance Win32_Process | "
                        "Where-Object { $_.Name -eq 'pythonw.exe' -and $_.CommandLine -like '*watch_gemini_window.pyw*' } | "
                        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
                    )
                    from .common import hidden_startupinfo
                    subprocess.run(
                        ["powershell.exe", "-NoProfile", "-Command", ps],
                        capture_output=True,
                        timeout=10,
                        startupinfo=hidden_startupinfo(),
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    time.sleep(0.4)
                except Exception:
                    log.debug("Failed stopping window watcher", exc_info=True)
                self._watcher_running(force=True)
                self._refresh_title()

            threading.Thread(target=_stop, name="GbXqmWatchStop", daemon=True).start()
            return

        def _start() -> None:
            try:
                pyw = self.state_dir / "install" / "venv" / "Scripts" / "pythonw.exe"
                exe = str(pyw if pyw.is_file() else Path(sys.executable))
                from .common import hidden_startupinfo
                subprocess.Popen(
                    [exe, "-I", str(script)],
                    cwd=str(script.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    startupinfo=hidden_startupinfo(),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                time.sleep(0.8)
            except Exception:
                log.debug("Failed starting window watcher", exc_info=True)
            self._watcher_running(force=True)
            self._refresh_title()

        threading.Thread(target=_start, name="GbXqmWatchStart", daemon=True).start()

    def _check_pipi_now(self) -> None:
        script = self._watcher_script()
        if script is None or self._check_busy:
            return
        self._check_busy = True
        self._last_check_label = "检测中…"
        self._refresh_title()
        try:
            py = self.state_dir / "install" / "venv" / "Scripts" / "python.exe"
            exe = str(py if py.is_file() else Path(sys.executable))
            from .common import hidden_startupinfo
            res = subprocess.run(
                [exe, "-I", str(script), "--check-once", "--dry-run"],
                cwd=str(script.parent),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                startupinfo=hidden_startupinfo(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            first_line = (res.stdout or res.stderr or "").strip().splitlines()
            msg = first_line[0] if first_line else ""
            self._last_check_label = _format_check_outcome(msg)
            icon = self.icon
            if icon is not None and hasattr(icon, "notify"):
                try:
                    icon.notify(msg or self._last_check_label, "Pipi 链路检测")
                except Exception:
                    pass
        except Exception:
            self._last_check_label = "检测异常"
            log.debug("Pipi check failed", exc_info=True)
        finally:
            self._check_busy = False
            self._refresh_title()

    def _hud_flag(self, key: str, default=False):
        if not self.hud:
            return default
        with self.hud.lock:
            return self.hud.state.get(key, default)

    def _set_hud_flag(self, key: str, value) -> None:
        if not self.hud:
            return
        from .quota_hud import save_quota_state
        with self.hud.lock:
            self.hud.state[key] = value
            save_quota_state(self.hud.path, self.hud.state)
            self.hud.last_render_key = None
            self.hud._probe_key = None  # type: ignore[attr-defined]
        self._refresh_title()

    def _toggle_hud_flag(self, key: str, default=False) -> None:
        cur = bool(self._hud_flag(key, default))
        self._set_hud_flag(key, not cur)

    def _ps_pool_label(self) -> str:
        from .silent_exec import pool_status
        st = pool_status()
        if not st["enabled"]:
            return "常驻 PowerShell：已关闭"
        return f"常驻 PowerShell：空闲 {st['idle']}/{st['max_idle']}"

    def _toggle_ps_pool(self) -> None:
        from .silent_exec import pool_status, set_persistent_override
        set_persistent_override(not pool_status()["enabled"])
        self._refresh_title()

    def _reset_ps_pool(self) -> None:
        from .silent_exec import reset_pool
        n = reset_pool()
        icon = self.icon
        if icon is not None and hasattr(icon, "notify"):
            try:
                icon.notify(f"已释放 {n} 个空闲会话，下次命令将重新创建。", "常驻 PowerShell")
            except Exception:
                pass

    def _autoprefill_enabled(self) -> bool:
        from .autoprefill_ui import autoprefill_enabled
        return autoprefill_enabled()

    def _toggle_autoprefill(self) -> None:
        from .autoprefill_ui import autoprefill_enabled, set_autoprefill_override
        set_autoprefill_override(not autoprefill_enabled())

    def _refresh_quota_now(self) -> None:
        if not self.hud:
            return
        try:
            self.hud.refresh_now(interactive=True)
            self._refresh_title()
        except Exception:
            log.debug("Manual quota refresh failed", exc_info=True)

    def _refresh_title(self) -> None:
        icon = self.icon
        if icon is None or not self.hud:
            return
        try:
            tip = format_quota_tooltip(self.hud.get_summary())
            tunnel = getattr(self.hud, "tunnel", None)
            if tunnel is not None and tunnel.status() != "missing":
                tip += f" · 隧道{tunnel.label_zh()}"
            if self._watcher_script() is not None and self._watcher_running():
                tip += " · 监听运行中"
            icon.title = tip[:127]
        except Exception:
            pass

    def _restart_bridge(self) -> None:
        from .common import hidden_startupinfo
        try:
            argv = build_restart_helper_argv(self.state_dir, os.getpid())
            subprocess.Popen(
                argv,
                cwd=str(self.state_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                startupinfo=hidden_startupinfo(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0),
                close_fds=True,
            )
        except Exception:
            log.warning("Failed spawning Gemini Bridge restart helper", exc_info=True)
            icon = self.icon
            if icon is not None and hasattr(icon, "notify"):
                try:
                    icon.notify("启动重启辅助进程失败，请查看日志。", "重启 Gemini Bridge")
                except Exception:
                    pass
            return
        self._quit_bridge()

    def _quit_bridge(self) -> None:
        self.stop()
        if self.on_quit:
            try:
                self.on_quit()
            except Exception:
                pass
        # Allow pystray menu callback to unwind before exiting process.
        def _exit():
            time.sleep(0.25)
            os._exit(0)
        threading.Thread(target=_exit, daemon=True).start()

    def _title_loop(self) -> None:
        while not self.stopped.wait(5.0):
            self._refresh_title()

    def _build_menu(self):
        import pystray

        def _toggle_layout(_i, _m):
            cur = str(self._hud_flag("layout", "inside"))
            self._set_hud_flag("layout", "left" if cur == "inside" else "inside")

        return pystray.Menu(
            pystray.MenuItem(lambda _i: self._quota_status_label(), None, enabled=False),
            pystray.MenuItem(lambda _i: self._tunnel_toggle_label(), lambda _i, _m: self._toggle_tunnel()),
            pystray.MenuItem(
                "启动 Pipi 隧道 (TCP 备用)",
                lambda _i, _m: self._start_tunnel_tcp(),
                visible=lambda _i: bool(getattr(self.hud, "tunnel", None) and self.hud.tunnel.status() == "offline"),
            ),
            pystray.MenuItem(
                lambda _i: self._watcher_status_label(),
                None,
                enabled=False,
                visible=lambda _i: self._watcher_script() is not None,
            ),
            pystray.MenuItem(
                lambda _i: self._watcher_toggle_label(),
                lambda _i, _m: self._toggle_watcher(),
                visible=lambda _i: self._watcher_script() is not None,
            ),
            pystray.MenuItem(
                "立即检测 Pipi 链路",
                lambda _i, _m: threading.Thread(target=self._check_pipi_now, daemon=True).start(),
                visible=lambda _i: self._watcher_script() is not None,
            ),
            pystray.MenuItem(
                "打开隧道与监听日志目录",
                lambda _i, _m: _open_folder(self.state_dir / "pipi-tunnel"),
                visible=lambda _i: (self.state_dir / "pipi-tunnel").is_dir(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("打开控制台", lambda _i, _m: self._wake("service"), default=True),
            pystray.MenuItem("权限与设置", lambda _i, _m: self._wake("settings")),
            pystray.MenuItem("最近记录", lambda _i, _m: self._wake("activity")),
            pystray.MenuItem("复制 MCP 网址", lambda _i, _m: _copy_text(self._mcp_url())),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "显示 Gemini 额度条",
                lambda _i, _m: self._toggle_hud_flag("enabled", True),
                checked=lambda _i: bool(self._hud_flag("enabled", True)),
            ),
            pystray.MenuItem(
                "额度：详情 (含重置时间)",
                lambda _i, _m: self._toggle_hud_flag("detailed", False),
                checked=lambda _i: bool(self._hud_flag("detailed", False)),
            ),
            pystray.MenuItem(
                "额度：显示剩余百分比",
                lambda _i, _m: self._toggle_hud_flag("showRemaining", True),
                checked=lambda _i: bool(self._hud_flag("showRemaining", True)),
            ),
            pystray.MenuItem(
                "额度位置：内嵌在栏内",
                _toggle_layout,
                checked=lambda _i: str(self._hud_flag("layout", "inside")) == "inside",
            ),
            pystray.MenuItem(
                "额度：空闲时自动刷新",
                lambda _i, _m: self._toggle_hud_flag("autoRefresh", True),
                checked=lambda _i: bool(self._hud_flag("autoRefresh", True)),
            ),
            pystray.MenuItem(
                "立即刷新额度",
                lambda _i, _m: threading.Thread(target=self._refresh_quota_now, daemon=True).start(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                lambda _i: self._ps_pool_label(),
                lambda _i, _m: self._toggle_ps_pool(),
                checked=lambda _i: self._ps_pool_label().startswith("常驻 PowerShell：空闲"),
            ),
            pystray.MenuItem(
                "重置 PowerShell 会话",
                lambda _i, _m: self._reset_ps_pool(),
            ),
            pystray.MenuItem(
                "已绑定对话自动预填 @Gemini Bridge",
                lambda _i, _m: self._toggle_autoprefill(),
                checked=lambda _i: self._autoprefill_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "打开项目目录",
                lambda _i, _m: (d := self._default_project_dir()) and _open_folder(d),
            ),
            pystray.MenuItem("打开 Bridge 数据目录", lambda _i, _m: _open_folder(self.state_dir)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("重启 Gemini Bridge", lambda _i, _m: self._restart_bridge()),
            pystray.MenuItem("退出 Gemini Bridge", lambda _i, _m: self._quit_bridge()),
        )

    def _run(self) -> None:
        try:
            import pystray
        except ImportError:
            log.warning("pystray is unavailable; gb-xqm tray disabled")
            return
        try:
            menu = self._build_menu()
            title = format_quota_tooltip(self.hud.get_summary())[:127] if self.hud else "Gemini Bridge"
            self.icon = pystray.Icon("gb-xqm-tray", _load_tray_icon(), title, menu)
            self.title_thread = threading.Thread(target=self._title_loop, name="GbXqmTrayTitle", daemon=True)
            self.title_thread.start()
            self.icon.run()
        except Exception:
            log.exception("gb-xqm tray icon failed")

    def start(self) -> None:
        if sys.platform != "win32":
            return
        if os.environ.get("GB_XQM_DISABLE_TRAY", "").strip() in ("1", "true", "yes"):
            return
        if self.thread is not None and self.thread.is_alive():
            return
        self.stopped.clear()
        self.thread = threading.Thread(target=self._run, name="GbXqmTray", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()
        icon = self.icon
        self.icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass


_ACTIVE_TRAY: BridgeTray | None = None
_TRAY_LOCK = threading.Lock()


def ensure_tray(state_dir: Path, hud, on_quit: Callable[[], None] | None = None) -> BridgeTray:
    global _ACTIVE_TRAY
    with _TRAY_LOCK:
        if _ACTIVE_TRAY is None:
            _ACTIVE_TRAY = BridgeTray(state_dir, hud, on_quit=on_quit)
            _ACTIVE_TRAY.start()
        return _ACTIVE_TRAY
