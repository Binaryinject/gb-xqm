"""Zero-patch native Win32 layered quota pill docked left of Gemini Bridge's Island.

Passively reads Gemini Desktop's visible UIA accessibility tree when the user visits
the Usage Limits page (`当前用量` / `每周限额`), persists the snapshot to
`%LOCALAPPDATA%\\GeminiBridge\\gb-xqm-quota.json`, and renders a matching pill via
`UpdateLayeredWindow` (no WebView2, no cookies/DPAPI, no upstream source edits).
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import struct
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_PCT_ZH_RE = re.compile(r"已使用\s*(\d+(?:\.\d+)?)\s*%")
_PCT_EN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*used", re.IGNORECASE)
_RESET_ZH_RE = re.compile(r"重置时间[：:]\s*((?:\d{1,2}月\d{1,2}日\s*)?(?:今天|明天)?\s*\d{1,2}:\d{2})")
_RESET_EN_RE = re.compile(r"resets?\s+(?:at\s+)?([A-Za-z]{3,9}\s+\d{1,2}(?:,?\s+\d{1,2}:\d{2}(?:\s*[AP]M)?)?|\d{1,2}:\d{2}(?:\s*[AP]M)?)", re.IGNORECASE)


def _extract_pct(text: str) -> float | None:
    m = _PCT_ZH_RE.search(text) or _PCT_EN_RE.search(text)
    if not m:
        return None
    val = float(m.group(1))
    return max(0.0, min(100.0, val))


def _extract_reset_label(text: str) -> str | None:
    m = _RESET_ZH_RE.search(text) or _RESET_EN_RE.search(text)
    if not m:
        return None
    return " ".join(m.group(1).strip().split())


def parse_reset_ms(label: str | None, now: datetime | None = None) -> int | None:
    """Best-effort parse of local reset time labels such as '9:50' or '12月29日10:50'."""
    if not label:
        return None
    ref = now or datetime.now()
    m_full = re.match(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})", label)
    if m_full:
        month, day, hour, minute = map(int, m_full.groups())
        try:
            dt = datetime(ref.year, month, day, hour, minute)
            if dt < ref - timedelta(days=180):
                dt = datetime(ref.year + 1, month, day, hour, minute)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    m_tmr = re.match(r"明天\s*(\d{1,2}):(\d{2})", label)
    if m_tmr:
        hour, minute = map(int, m_tmr.groups())
        dt = (ref + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        return int(dt.timestamp() * 1000)
    m_hm = re.match(r"(?:今天\s*)?(\d{1,2}):(\d{2})$", label)
    if m_hm:
        hour, minute = map(int, m_hm.groups())
        dt = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if dt < ref - timedelta(minutes=10):
            dt += timedelta(days=1)
        return int(dt.timestamp() * 1000)
    return None


def parse_quota_texts(texts: list[str], *, now: datetime | None = None) -> dict[str, Any]:
    """Parse Gemini UIA ListItem / text strings into structured 5h & weekly quota fields."""
    now_dt = now or datetime.now()
    found: dict[str, Any] = {}
    for raw in texts:
        if not raw:
            continue
        t = raw.strip()
        if "当前用量" in t or "current usage" in t.lower():
            pct = _extract_pct(t)
            reset = _extract_reset_label(t)
            if pct is not None:
                found["used5h"] = pct
                if reset:
                    found["reset5h"] = reset
                    ms = parse_reset_ms(reset, now_dt)
                    if ms is not None:
                        found["reset5hMs"] = ms
        if "每周限额" in t or "weekly limit" in t.lower():
            pct = _extract_pct(t)
            reset = _extract_reset_label(t)
            if pct is not None:
                found["usedWeekly"] = pct
                if reset:
                    found["resetWeekly"] = reset
                    ms = parse_reset_ms(reset, now_dt)
                    if ms is not None:
                        found["resetWeeklyMs"] = ms
    return found


def format_short_reset(label: str | None) -> str:
    if not label:
        return ""
    m = re.match(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}:\d{2})", label)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    m2 = re.search(r"(\d{1,2}:\d{2})", label)
    return m2.group(1) if m2 else label[:8]


def _fmt_pct(value: float) -> str:
    if abs(value - round(value)) < 0.05:
        return f"{int(round(value))}%"
    return f"{value:.1f}%"


def _remaining_tier_rgb(rem_pct: float, light: bool, stale: bool = False) -> tuple[int, int, int]:
    """Color ring & number strictly by remaining percentage (never falsely warn on 100%)."""
    if rem_pct < 25:
        return (197, 34, 31) if light else (244, 140, 132)
    if rem_pct < 60:
        return (159, 89, 0) if light else (242, 201, 76)
    return (29, 122, 74) if light else (120, 194, 108)


def _rgb_hex(rgb: tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def _draw_progress_arc(
    image: Any,
    cx: float,
    cy: float,
    radius: float,
    stroke: float,
    fraction: float,
    rgb: tuple[int, int, int],
) -> None:
    """Draw a smooth rounded-cap circular track + progress arc at high supersampling."""
    import math
    from PIL import ImageDraw

    d = ImageDraw.Draw(image)
    bbox = (cx - radius, cy - radius, cx + radius, cy + radius)
    half = stroke / 2.0
    # Subtle same-hue dark track (like the reference image).
    track_bbox = (bbox[0] - half, bbox[1] - half, bbox[2] + half, bbox[3] + half)
    d.arc(track_bbox, start=0, end=360, fill=(*rgb, 56), width=max(1, round(stroke)))

    frac = max(0.0, min(1.0, fraction))
    if frac <= 0.002:
        return
    if frac >= 0.998:
        d.arc(track_bbox, start=0, end=360, fill=(*rgb, 255), width=max(1, round(stroke)))
        return

    start_deg = -90.0
    end_deg = start_deg + 360.0 * frac
    d.arc(track_bbox, start=start_deg, end=end_deg, fill=(*rgb, 255), width=max(1, round(stroke)))

    # Crisp rounded end-caps at start and end angles.
    cap_r = half * 0.98
    for deg in (start_deg, end_deg):
        rad = math.radians(deg)
        px = cx + radius * math.cos(rad)
        py = cy + radius * math.sin(rad)
        d.ellipse((px - cap_r, py - cap_r, px + cap_r, py + cap_r), fill=(*rgb, 255))


def _render_dual_ring(size_px: int, outer_frac: float, outer_rgb, inner_frac: float, inner_rgb):
    """Render concentric dual rings at 4x internal supersampling for razor-sharp edges."""
    from PIL import Image

    ss = 4
    dim = size_px * ss
    layer = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    cx = cy = dim / 2.0
    outer_stroke = dim * 0.135
    outer_r = (dim / 2.0) - outer_stroke * 0.72
    inner_stroke = dim * 0.135
    inner_r = outer_r - outer_stroke * 1.48
    _draw_progress_arc(layer, cx, cy, outer_r, outer_stroke, outer_frac, outer_rgb)
    _draw_progress_arc(layer, cx, cy, inner_r, inner_stroke, inner_frac, inner_rgb)
    return layer.resize((size_px, size_px), Image.Resampling.LANCZOS)


def load_quota_state(path: Path) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "enabled": True,
        "layout": "inside",
        "showRemaining": True,
        "detailed": False,
        "autoRefresh": True,
        "autoRefreshMinutes": 10,
        "used5h": None,
        "reset5h": None,
        "reset5hMs": None,
        "rolledOver5h": False,
        "usedWeekly": None,
        "resetWeekly": None,
        "resetWeeklyMs": None,
        "rolledOverWeekly": False,
        "updatedAt": None,
    }
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                defaults.update(raw)
    except (OSError, ValueError):
        pass
    return defaults


def save_quota_state(path: Path, state: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        log.debug("Could not persist quota state", exc_info=True)


def format_updated_age(updated_at_ms: int | None, *, now_ms: int | None = None) -> str:
    if not updated_at_ms:
        return ""
    cur_ms = int(time.time() * 1000) if now_ms is None else now_ms
    secs = max(0, (cur_ms - int(updated_at_ms)) // 1000)
    if secs < 60:
        return "刚刚"
    if secs < 3600:
        return f"{secs // 60}m前"
    if secs < 86400:
        return f"{secs // 3600}h前"
    return f"{secs // 86400}d前"


def is_auto_refresh_due(
    state: dict[str, Any],
    *,
    now_ms: int,
    last_attempt_ms: int,
    idle_seconds: float,
    min_idle_seconds: float = 60.0,
    min_attempt_cooldown_ms: int = 120_000,
) -> bool:
    """Return True when an idle UIA quota refresh should run."""
    if not state.get("enabled", True) or not state.get("autoRefresh", True):
        return False
    if idle_seconds < min_idle_seconds:
        return False
    if last_attempt_ms and (now_ms - last_attempt_ms) < min_attempt_cooldown_ms:
        return False
    mins = max(1, int(state.get("autoRefreshMinutes") or 10))
    updated_at = state.get("updatedAt")
    if updated_at and (now_ms - int(updated_at)) < mins * 60_000:
        return False
    return True


def system_idle_seconds() -> float:
    """Seconds since last keyboard/mouse input on Windows."""
    if sys.platform != "win32":
        return 0.0
    try:
        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
        return elapsed_ms / 1000.0
    except Exception:
        return 0.0


def collect_quota_texts(
    root: Any,
    *,
    max_nodes: int = 400,
    include_fallback: bool = True,
) -> list[str]:
    """Read candidate quota text nodes from a Gemini UIA root without the old 80-item cap."""
    from System.Windows.Automation import AutomationElement, ControlType, PropertyCondition, TreeScope

    texts: list[str] = []
    seen: set[str] = set()
    control_types = [ControlType.ListItem]
    if include_fallback:
        control_types.extend([ControlType.MenuItem, ControlType.Text])
    for idx, ct in enumerate(control_types):
        nodes = root.FindAll(TreeScope.Descendants, PropertyCondition(AutomationElement.ControlTypeProperty, ct))
        limit = min(nodes.Count, max_nodes if idx == 0 else max_nodes * 2)
        for i in range(limit):
            nm = nodes[i].Current.Name
            if nm and nm not in seen:
                seen.add(nm)
                texts.append(nm)
        if idx == 0:
            parsed = parse_quota_texts(texts)
            if "used5h" in parsed and "usedWeekly" in parsed:
                return texts
    return texts


def _find_account_button(root: Any) -> Any | None:
    from System.Windows.Automation import AutomationElement, ControlType, PropertyCondition, TreeScope

    btn_cond = PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button)
    btns = root.FindAll(TreeScope.Descendants, btn_cond)
    for i in range(min(btns.Count, 200)):
        nm = (btns[i].Current.Name or "").strip()
        low = nm.lower()
        if "google 账号" in nm or "google account" in low:
            return btns[i]
    return None


def _dismiss_popup(hwnd: int) -> None:
    try:
        import win32con as c
        import win32gui as gui

        gui.PostMessage(hwnd, c.WM_KEYDOWN, c.VK_ESCAPE, 0)
        gui.PostMessage(hwnd, c.WM_KEYUP, c.VK_ESCAPE, 0)
    except Exception:
        pass


def apply_auto_rollover(state: dict[str, Any], *, now_ms: int | None = None) -> bool:
    """Automatically reset expired 5h/weekly quota windows after their reset time passes.

    Returns True when the state dict was modified.
    """
    cur_ms = int(time.time() * 1000) if now_ms is None else now_ms
    changed = False
    r5 = state.get("reset5hMs")
    if r5 and cur_ms > r5:
        state["used5h"] = 0.0
        state["reset5h"] = None
        state["reset5hMs"] = None
        state["rolledOver5h"] = True
        changed = True
    rw = state.get("resetWeeklyMs")
    if rw and cur_ms > rw:
        state["usedWeekly"] = 0.0
        state["resetWeekly"] = None
        state["resetWeeklyMs"] = None
        state["rolledOverWeekly"] = True
        changed = True
    if changed:
        state["updatedAt"] = cur_ms
    return changed


def quota_summary(state: dict[str, Any], *, now_ms: int | None = None) -> dict[str, Any]:
    cur_ms = int(time.time() * 1000) if now_ms is None else now_ms
    r5 = state.get("reset5hMs")
    rw = state.get("resetWeeklyMs")
    u5 = state.get("used5h")
    uw = state.get("usedWeekly")
    return {
        "enabled": bool(state.get("enabled", True)),
        "showRemaining": bool(state.get("showRemaining", True)),
        "detailed": bool(state.get("detailed", False)),
        "window5h": {
            "usedPercent": u5,
            "remainingPercent": None if u5 is None else round(max(0.0, 100.0 - u5), 1),
            "resetLabel": state.get("reset5h"),
            "resetTimeMs": r5,
            "rolledOver": bool(state.get("rolledOver5h", False)),
            "pastReset": bool(r5 and cur_ms > r5),
        },
        "weekly": {
            "usedPercent": uw,
            "remainingPercent": None if uw is None else round(max(0.0, 100.0 - uw), 1),
            "resetLabel": state.get("resetWeekly"),
            "resetTimeMs": rw,
            "rolledOver": bool(state.get("rolledOverWeekly", False)),
            "pastReset": bool(rw and cur_ms > rw),
        },
        "updatedAtMs": state.get("updatedAt"),
        "source": "gemini-desktop-uia",
    }


def _draw_mini_refresh(d: Any, cx: float, cy: float, r: float, color: str) -> None:
    """Draw a crisp vector refresh arrow (avoids missing Unicode glyphs in CJK fonts)."""
    from gemini_bridge.island_view import box

    # Clockwise arc ending at top-right (-45 deg), with clean right-angle arrow ticks.
    d.arc(box(cx - r, cy - r, cx + r, cy + r), start=25, end=310, fill=color, width=3)
    d.line(box(cx + r * 0.45, cy - r * 0.90, cx + r * 0.72, cy - r * 0.58), fill=color, width=3)
    d.line(box(cx + r * 0.72, cy - r * 0.58, cx + r * 0.25, cy - r * 0.50), fill=color, width=3)


def render_quota_pill(
    state: dict[str, Any],
    *,
    scale: float,
    light: bool,
    embedded: bool = False,
    now_ms: int | None = None,
    tunnel_status: str | None = None,
    return_meta: bool = False,
) -> Any:
    """Render compact concentric dual-ring quota indicator + optional Pipi tunnel indicator."""
    from PIL import Image, ImageDraw
    from gemini_bridge.island_view import DARK, HEADER, K, LIGHT, PAD, _font, box, shell, text
    from .tunnel import format_tunnel_color

    cur_ms = int(time.time() * 1000) if now_ms is None else now_ms
    ink, sec = (LIGHT if light else DARK)[:2]
    show_rem = bool(state.get("showRemaining", True))
    detailed = bool(state.get("detailed", False))
    u5 = state.get("used5h")
    uw = state.get("usedWeekly")
    s5 = bool(state.get("reset5hMs") and cur_ms > state["reset5hMs"])
    sw = bool(state.get("resetWeeklyMs") and cur_ms > state["resetWeeklyMs"])

    rem5 = None if u5 is None else max(0.0, min(100.0, 100.0 - u5))
    remw = None if uw is None else max(0.0, min(100.0, 100.0 - uw))

    outer_rgb = _remaining_tier_rgb(rem5 if rem5 is not None else 100.0, light, s5)
    inner_rgb = _remaining_tier_rgb(remw if remw is not None else 100.0, light, sw)
    if u5 is None:
        outer_rgb = (100, 108, 122) if not light else (150, 158, 172)
    if uw is None:
        inner_rgb = (100, 108, 122) if not light else (150, 158, 172)

    val5_str = "--" if u5 is None else _fmt_pct(rem5 if show_rem else u5)
    valw_str = "--" if uw is None else _fmt_pct(remw if show_rem else uw)
    if detailed and state.get("reset5h") and u5 is not None:
        val5_str += f" {format_short_reset(state.get('reset5h'))}"
    if detailed and state.get("resetWeekly") and uw is not None:
        valw_str += f" {format_short_reset(state.get('resetWeekly'))}"
    icon5_w = 11.5 if (s5 and u5 is not None) else 0.0
    iconw_w = 11.5 if (sw and uw is not None) else 0.0

    font_size = 11.8
    slash_color = "#6b7280" if not light else "#9ca3af"
    ring_logical = 18.0
    ring_gap = 7.0
    slash_pad = 6.0

    show_tunnel = bool(tunnel_status and tunnel_status != "missing")
    tunnel_label = "…" if tunnel_status in ("starting", "stopping") else "MCP"

    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    f5 = _font(font_size, True, not val5_str.isascii())
    fw = _font(font_size, True, not valw_str.isascii())
    fs = _font(font_size, False, False)
    ft = _font(10.6, True, not tunnel_label.isascii())
    w5 = probe.textlength(val5_str, f5) / K
    ww = probe.textlength(valw_str, fw) / K
    ws = probe.textlength("/", fs) / K
    wt = probe.textlength(tunnel_label, ft) / K if show_tunnel else 0.0
    tunnel_seg_w = (16.0 + 10.5 + wt) if show_tunnel else 0.0

    pad_left = 11.0 if embedded else 10.0
    pad_right = 8.0 if embedded else 11.0
    quota_end_x = pad_left + ring_logical + ring_gap + w5 + icon5_w + slash_pad + ws + slash_pad + ww + iconw_w
    logical_w = max(72, round(quota_end_x + tunnel_seg_w + pad_right))

    if embedded:
        image = Image.new("RGBA", ((logical_w + 2 * PAD) * K, (HEADER + 2 * PAD) * K))
    else:
        base = shell(112, HEADER, light)
        if logical_w == 112:
            image = base.copy()
        else:
            side = base.width // 2
            image = Image.new("RGBA", ((logical_w + 2 * PAD) * K, base.height))
            copy_side = min(side, image.width // 2)
            image.paste(base.crop((0, 0, copy_side, base.height)))
            image.paste(base.crop((base.width - copy_side, 0, base.width, base.height)), (image.width - copy_side, 0))
            mid = image.width - 2 * copy_side
            if mid > 0:
                strip = base.crop((side, 0, side + 1, base.height))
                image.paste(strip.resize((mid, base.height)), (copy_side, 0))

    d = ImageDraw.Draw(image)
    if embedded:
        edge = (LIGHT if light else DARK)[-1]
        d.line(box(2.0, 10.5, 2.0, 23.5), fill=edge, width=max(2, K - 1))

    # Draw concentric dual progress ring (outer = 5h, inner = weekly).
    ring_px = round(ring_logical * K)
    outer_frac = (rem5 / 100.0) if (rem5 is not None and show_rem) else ((u5 / 100.0) if u5 is not None else 0.0)
    inner_frac = (remw / 100.0) if (remw is not None and show_rem) else ((uw / 100.0) if uw is not None else 0.0)
    ring_img = _render_dual_ring(ring_px, outer_frac, outer_rgb, inner_frac, inner_rgb)
    rx = round((pad_left + PAD) * K)
    ry = round((HEADER / 2.0 + PAD) * K - ring_px / 2.0)
    image.alpha_composite(ring_img, (rx, ry))

    # Draw colored percentages separated by subtle '/'.
    stale_color = "#8b93a3" if not light else "#6b7280"
    tx = pad_left + ring_logical + ring_gap
    ty = 16.5
    text(d, tx, ty, val5_str, font_size, _rgb_hex(outer_rgb), True)
    tx += w5
    if icon5_w:
        _draw_mini_refresh(d, tx + 6.5, 16.5, 3.6, stale_color)
        tx += icon5_w
    tx += slash_pad
    text(d, tx, ty, "/", font_size, slash_color, False)
    tx += ws + slash_pad
    text(d, tx, ty, valw_str, font_size, _rgb_hex(inner_rgb), True)
    tx += ww
    if iconw_w:
        _draw_mini_refresh(d, tx + 6.5, 16.5, 3.6, stale_color)
        tx += iconw_w

    tunnel_split_px = None
    if show_tunnel:
        edge = (LIGHT if light else DARK)[-1]
        div_x = tx + 8.0
        d.line(box(div_x, 11.0, div_x, 22.5), fill=edge, width=max(2, K - 1))
        t_color = format_tunnel_color(str(tunnel_status), light)
        dot_x = div_x + 8.0
        d.ellipse(box(dot_x, 13.7, dot_x + 6.0, 19.7), fill=t_color)
        text(d, dot_x + 10.5, 16.5, tunnel_label, 10.6, sec if tunnel_status == "online" else t_color, True)
        tunnel_split_px = round((div_x + PAD) * scale)

    out_img = image.resize(
        (round((logical_w + 2 * PAD) * scale), round((HEADER + 2 * PAD) * scale)),
        Image.Resampling.LANCZOS,
    )
    if return_meta:
        return out_img, {"tunnel_split_px": tunnel_split_px}
    return out_img


def _paint_layer(hwnd: int, image: Any, position: tuple[int, int]) -> None:
    import win32gui as gui

    w, h = image.size
    pixels = image.convert("RGBa").tobytes("raw", "BGRa")
    header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    create = ctypes.windll.gdi32.CreateDIBSection
    create.restype = ctypes.c_void_p
    bmp = create(None, header, 0, ctypes.byref(bits), None, 0)
    if not bmp:
        raise ctypes.WinError()
    ctypes.memmove(bits, pixels, len(pixels))
    dc = gui.CreateCompatibleDC(0)
    old = gui.SelectObject(dc, bmp)
    try:
        gui.UpdateLayeredWindow(hwnd, 0, position, (w, h), dc, (0, 0), 0, (0, 0, 255, 1), 2)
    finally:
        gui.SelectObject(dc, old)
        gui.DeleteObject(bmp)
        gui.DeleteDC(dc)


def _desktop_light_theme() -> bool:
    import winreg
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            return bool(winreg.QueryValueEx(key, "AppsUseLightTheme")[0])
    except OSError:
        return False


def compute_pill_position(
    gemini_rect: tuple[int, int, int, int],
    island_rect: tuple[int, int, int, int] | None,
    pill_size: tuple[int, int],
    scale: float,
    *,
    layout: str = "inside",
) -> tuple[tuple[int, int], bool] | None:
    """Return ((x, y), embedded). Default 'inside' docks cleanly inside Bridge Island's empty gap."""
    from gemini_bridge.island_view import PAD

    gl, gt, gr, gb = gemini_rect
    pw, ph = pill_size
    pad = round(PAD * scale)
    vis_w = pw - 2 * pad
    gap = round(6 * scale)

    if island_rect is None:
        return None

    il, it, ir, ib = island_rect
    island_vis_w = (ir - il) - 2 * pad

    if layout == "left":
        left_x = il + pad - gap - vis_w - pad
        if left_x + pad >= gl + round(6 * scale):
            return (left_x, it), False

    # Mirror chat_bar.py right-side button reservation:
    # show_project = width >= 300; settings_w = min(150, max(86, width * 0.23)); notes = settings - 32
    logical_bar_w = island_vis_w / max(scale, 0.5)
    if logical_bar_w < 340:
        return None
    right_reserve = min(150.0, max(86.0, logical_bar_w * 0.23)) + 32.0 + 10.0
    history_end = 104.0
    available_w = (logical_bar_w - right_reserve - history_end) * scale
    if available_w < vis_w:
        return None
    inner_x = il + pad + round(history_end * scale) - pad
    return (inner_x, it), True


class QuotaHud:
    def __init__(self, state_dir: Path):
        from .tunnel import TunnelController
        self.path = state_dir / "gb-xqm-quota.json"
        self.tunnel = TunnelController(state_dir)
        self.tunnel_split_px: int | None = None
        self.lock = threading.Lock()
        self.state = load_quota_state(self.path)
        self.stopped = threading.Event()
        self.hwnd = None
        self.thread: threading.Thread | None = None
        self.last_render_key = None
        self.last_pos = None
        self.last_scan = 0.0
        self.last_auto_attempt_ms = 0
        self._refresh_lock = threading.Lock()
        self.light = False
        self.theme_check = 0.0
        self.checked_win: tuple[int, int] | None = None
        self.checked_match = False

    def start(self) -> None:
        if sys.platform != "win32":
            return
        if os.environ.get("GB_XQM_DISABLE_QUOTA_HUD", "").strip() in ("1", "true", "yes"):
            return
        if self.thread is not None and self.thread.is_alive():
            return
        self.stopped.clear()
        self.thread = threading.Thread(target=self._run, name="GbXqmQuotaHud", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()

    def get_summary(self) -> dict[str, Any]:
        with self.lock:
            return quota_summary(dict(self.state))

    def _update_state(self, patch: dict[str, Any]) -> bool:
        with self.lock:
            full = dict(patch)
            if "used5h" in patch:
                full["rolledOver5h"] = False
            if "usedWeekly" in patch:
                full["rolledOverWeekly"] = False
            changed = any(self.state.get(k) != v for k, v in full.items())
            if not changed:
                return False
            self.state.update(full)
            self.state["updatedAt"] = int(time.time() * 1000)
            save_quota_state(self.path, self.state)
            return True

    def _auto_rollover_locked(self, now_ms: int) -> bool:
        if apply_auto_rollover(self.state, now_ms=now_ms):
            save_quota_state(self.path, self.state)
            self.last_render_key = None
            return True
        return False

    def _toggle_flag(self, key: str) -> None:
        with self.lock:
            self.state[key] = not bool(self.state.get(key, False))
            save_quota_state(self.path, self.state)
            self.last_render_key = None

    def _target_gemini(self):
        import win32api
        import win32gui as gui
        import win32process

        hwnd = gui.GetForegroundWindow()
        if not hwnd:
            return None
        if hwnd == self.hwnd and self.checked_win and self.checked_match:
            hwnd = self.checked_win[0]
        if gui.IsIconic(hwnd) or not gui.IsWindowVisible(hwnd):
            return None
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        if self.checked_win != (hwnd, pid):
            self.checked_win = (hwnd, pid)
            self.checked_match = False
            if gui.GetClassName(hwnd) == "Chrome_WidgetWin_1":
                proc = win32api.OpenProcess(0x1000, False, pid)
                try:
                    buf = ctypes.create_unicode_buffer(32768)
                    ln = ctypes.c_ulong(len(buf))
                    ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(
                        ctypes.c_void_p(int(proc)), 0, buf, ctypes.byref(ln)
                    )
                    self.checked_match = bool(ok and Path(buf.value).name.lower() == "gemini.exe")
                finally:
                    proc.Close()
        if not self.checked_match:
            return None
        left, top = gui.ClientToScreen(hwnd, (0, 0))
        _, _, w, h = gui.GetClientRect(hwnd)
        scale = (ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(hwnd)) or 96) / 96
        return hwnd, (left, top, left + w, top + h), scale

    def _island_info(self, cached_hwnd: int | None) -> tuple[int | None, tuple[int, int, int, int] | None]:
        import win32gui as gui

        h = cached_hwnd
        if not h or not gui.IsWindow(h):
            h = gui.FindWindow(f"GeminiBridgeIsland{os.getpid()}", None)
        if not h or not gui.IsWindowVisible(h):
            return h or None, None
        r = gui.GetWindowRect(h)
        if r[2] - r[0] < 20 or r[3] - r[1] < 20:
            return h, None
        return h, r

    @staticmethod
    def _is_above(hwnd: int, ref_hwnd: int) -> bool:
        import win32con as c
        import win32gui as gui

        cur = ref_hwnd
        for _ in range(32):
            cur = gui.GetWindow(cur, c.GW_HWNDPREV)
            if not cur:
                return False
            if cur == hwnd:
                return True
        return False

    def _wndproc(self, hwnd, msg, wp, lp):
        import win32con as c
        import win32gui as gui

        if msg == c.WM_MOUSEACTIVATE:
            return 3  # MA_NOACTIVATE
        if msg == c.WM_LBUTTONUP:
            mx = ctypes.c_short(lp & 0xFFFF).value
            if self.tunnel_split_px is not None and mx >= self.tunnel_split_px:
                self.tunnel.toggle_async(on_change=self._invalidate_render)
            else:
                self._toggle_flag("detailed")
            return 0
        if msg == c.WM_RBUTTONUP:
            mx = ctypes.c_short(lp & 0xFFFF).value
            if self.tunnel_split_px is not None and mx >= self.tunnel_split_px:
                self.tunnel.toggle_async(on_change=self._invalidate_render)
            else:
                self._toggle_flag("showRemaining")
            return 0
        return gui.DefWindowProc(hwnd, msg, wp, lp)

    def _invalidate_render(self) -> None:
        self.last_render_key = None
        self._probe_key = None  # type: ignore[attr-defined]

    def _find_gemini_hwnd(self) -> int | None:
        import win32gui as gui

        target = self._target_gemini()
        if target:
            return target[0]
        hwnd = gui.FindWindow("Chrome_WidgetWin_1", "Gemini")
        if hwnd and gui.IsWindowVisible(hwnd) and not gui.IsIconic(hwnd):
            return hwnd
        return None

    def refresh_now(self, *, interactive: bool = True) -> bool:
        """Scan Gemini UIA for quota; when interactive=True, briefly toggle the account popup if needed."""
        if not self._refresh_lock.acquire(blocking=False):
            return False
        try:
            import win32gui as gui
            from gemini_bridge.desktop_island import load_automation
            load_automation()
            from System import IntPtr
            from System.Windows.Automation import AutomationElement, InvokePattern

            hwnd = self._find_gemini_hwnd()
            if not hwnd or not gui.IsWindow(hwnd):
                return False
            root = AutomationElement.FromHandle(IntPtr(hwnd))
            parsed = parse_quota_texts(collect_quota_texts(root))
            if parsed and ("used5h" in parsed or "usedWeekly" in parsed):
                if self._update_state(parsed):
                    self._invalidate_render()
                return True
            if not interactive:
                return False
            btn = _find_account_button(root)
            if btn is None:
                return False
            try:
                inv = btn.GetCurrentPattern(InvokePattern.Pattern)
                inv.Invoke()
            except Exception:
                return False
            updated = False
            try:
                for _ in range(10):
                    if self.stopped.wait(0.25):
                        break
                    root = AutomationElement.FromHandle(IntPtr(hwnd))
                    parsed = parse_quota_texts(collect_quota_texts(root))
                    if parsed and ("used5h" in parsed or "usedWeekly" in parsed):
                        if self._update_state(parsed):
                            self._invalidate_render()
                        updated = True
                        break
            finally:
                _dismiss_popup(hwnd)
            return updated
        except Exception:
            log.debug("Quota refresh_now failed", exc_info=True)
            return False
        finally:
            self._refresh_lock.release()

    def _scan_uia_loop(self) -> None:
        try:
            ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
            from gemini_bridge.desktop_island import load_automation
            load_automation()
            from System import IntPtr
            from System.Windows.Automation import AutomationElement
        except Exception:
            log.warning("Quota UIA scanner unavailable", exc_info=True)
            return

        while not self.stopped.is_set():
            with self.lock:
                fast = bool(self.state.get("rolledOver5h") or self.state.get("rolledOverWeekly"))
            if self.stopped.wait(0.8 if fast else 2.0):
                break
            try:
                now_ms = int(time.time() * 1000)
                with self.lock:
                    self._auto_rollover_locked(now_ms)
                    snapshot = dict(self.state)
                target = self._target_gemini()
                if target:
                    hwnd, _, _ = target
                    root = AutomationElement.FromHandle(IntPtr(hwnd))
                    parsed = parse_quota_texts(collect_quota_texts(root))
                    if parsed and self._update_state(parsed):
                        self._invalidate_render()
                        continue
                if is_auto_refresh_due(
                    snapshot,
                    now_ms=now_ms,
                    last_attempt_ms=self.last_auto_attempt_ms,
                    idle_seconds=system_idle_seconds(),
                    min_idle_seconds=60.0,
                ):
                    if self._find_gemini_hwnd():
                        self.last_auto_attempt_ms = now_ms
                        self.refresh_now(interactive=True)
            except Exception:
                self.stopped.wait(1.0)

    def _run(self) -> None:
        import win32api
        import win32con as c
        import win32gui as gui

        user = ctypes.windll.user32
        user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        cls = gui.WNDCLASS()
        cls.lpszClassName = f"GbXqmQuotaHud{os.getpid()}"
        cls.hInstance = win32api.GetModuleHandle(None)
        cls.lpfnWndProc = self._wndproc
        cls.hCursor = gui.LoadCursor(0, c.IDC_HAND)
        gui.RegisterClass(cls)
        self.hwnd = gui.CreateWindowEx(
            c.WS_EX_LAYERED | c.WS_EX_TOOLWINDOW | c.WS_EX_TOPMOST | 0x08000000,
            cls.lpszClassName,
            "Gemini Quota",
            c.WS_POPUP,
            0, 0, 0, 0, 0, 0, cls.hInstance, None,
        )
        threading.Thread(target=self._scan_uia_loop, name="GbXqmQuotaUIA", daemon=True).start()
        island_hwnd: int | None = None
        last_island_size: tuple[int, int] | None = None
        size_changed_at = 0.0
        missing_since: float | None = None
        last_move_at = 0.0
        dwm = getattr(ctypes.windll, "dwmapi", None)
        try:
            while not self.stopped.is_set() and not gui.PumpWaitingMessages():
                now = time.monotonic()
                try:
                    target = self._target_gemini()
                except Exception:
                    target = None
                if not target:
                    missing_since = None
                    if gui.IsWindowVisible(self.hwnd):
                        gui.ShowWindow(self.hwnd, c.SW_HIDE)
                        self.last_pos = None
                    user.MsgWaitForMultipleObjects(0, None, False, 90, c.QS_ALLINPUT)
                    continue

                if now >= self.theme_check:
                    self.light = _desktop_light_theme()
                    self.theme_check = now + 3.0

                _, grect, scale = target
                island_hwnd, irect = self._island_info(island_hwnd)
                now_ms = int(time.time() * 1000)
                with self.lock:
                    self._auto_rollover_locked(now_ms)
                    snapshot = dict(self.state)
                if not snapshot.get("enabled", True):
                    if gui.IsWindowVisible(self.hwnd):
                        gui.ShowWindow(self.hwnd, c.SW_HIDE)
                        self.last_pos = None
                    user.MsgWaitForMultipleObjects(0, None, False, 200, c.QS_ALLINPUT)
                    continue

                if irect is None:
                    # Brief debounce prevents 1-frame hide/show flash during enter/transition.
                    if missing_since is None:
                        missing_since = now
                    if now - missing_since >= 0.14 and gui.IsWindowVisible(self.hwnd):
                        gui.ShowWindow(self.hwnd, c.SW_HIDE)
                        self.last_pos = None
                    user.MsgWaitForMultipleObjects(0, None, False, 32, c.QS_ALLINPUT)
                    continue
                missing_since = None

                # Wait for Bridge Island size animation (Shuttle flight) to settle before showing.
                # Window dragging keeps size constant and tracks immediately via DwmFlush().
                island_size = (irect[2] - irect[0], irect[3] - irect[1])
                if island_size != last_island_size:
                    last_island_size = island_size
                    size_changed_at = now
                if now - size_changed_at < 0.14:
                    if gui.IsWindowVisible(self.hwnd):
                        gui.ShowWindow(self.hwnd, c.SW_HIDE)
                        self.last_pos = None
                    user.MsgWaitForMultipleObjects(0, None, False, 16, c.QS_ALLINPUT)
                    continue

                now_ms = int(time.time() * 1000)
                past5 = bool(snapshot.get("reset5hMs") and now_ms > snapshot["reset5hMs"])
                pastw = bool(snapshot.get("resetWeeklyMs") and now_ms > snapshot["resetWeeklyMs"])

                layout = str(snapshot.get("layout") or "inside")
                t_status = self.tunnel.status()
                base_key = (
                    snapshot.get("used5h"), snapshot.get("reset5h"),
                    snapshot.get("usedWeekly"), snapshot.get("resetWeekly"),
                    bool(snapshot.get("showRemaining")), bool(snapshot.get("detailed")),
                    past5, pastw, round(scale, 3), self.light, layout, t_status,
                )
                if base_key != getattr(self, "_probe_key", None):
                    self._probe_img, meta = render_quota_pill(
                        snapshot, scale=scale, light=self.light, embedded=(layout == "inside"),
                        now_ms=now_ms, tunnel_status=t_status, return_meta=True,
                    )
                    self._probe_meta = meta
                    self._probe_key = base_key
                    self.last_render_key = None
                probe_img = self._probe_img
                probe_meta = getattr(self, "_probe_meta", {})
                placed = compute_pill_position(grect, irect, probe_img.size, scale, layout=layout)
                if placed is None and snapshot.get("detailed"):
                    compact = dict(snapshot, detailed=False)
                    compact_img, c_meta = render_quota_pill(
                        compact, scale=scale, light=self.light, embedded=(layout == "inside"),
                        now_ms=now_ms, tunnel_status=t_status, return_meta=True,
                    )
                    placed = compute_pill_position(grect, irect, compact_img.size, scale, layout=layout)
                    if placed is not None:
                        probe_img = compact_img
                        probe_meta = c_meta
                if placed is None:
                    if gui.IsWindowVisible(self.hwnd):
                        gui.ShowWindow(self.hwnd, c.SW_HIDE)
                        self.last_pos = None
                    user.MsgWaitForMultipleObjects(0, None, False, 40, c.QS_ALLINPUT)
                    continue

                pos, embedded = placed
                render_key = (*base_key, embedded, probe_img.size)
                visible = bool(gui.IsWindowVisible(self.hwnd))
                need_z_raise = bool(island_hwnd and not self._is_above(self.hwnd, island_hwnd))
                moved = (pos != self.last_pos)
                if moved:
                    last_move_at = now

                if render_key != self.last_render_key:
                    if embedded == (layout == "inside"):
                        img, meta = probe_img, probe_meta
                    else:
                        img, meta = render_quota_pill(
                            snapshot, scale=scale, light=self.light, embedded=embedded,
                            now_ms=now_ms, tunnel_status=t_status, return_meta=True,
                        )
                    self.tunnel_split_px = meta.get("tunnel_split_px")
                    _paint_layer(self.hwnd, img, pos)
                    self.last_render_key = render_key
                    self.last_pos = pos
                    flags = c.SWP_NOACTIVATE | c.SWP_NOSIZE
                    if not visible:
                        flags |= c.SWP_SHOWWINDOW
                    if not need_z_raise and visible:
                        flags |= c.SWP_NOZORDER
                    gui.SetWindowPos(self.hwnd, c.HWND_TOPMOST, *pos, 0, 0, flags)
                elif moved or not visible or need_z_raise:
                    flags = c.SWP_NOACTIVATE | c.SWP_NOSIZE
                    if not visible:
                        flags |= c.SWP_SHOWWINDOW
                    if not need_z_raise and visible:
                        flags |= c.SWP_NOZORDER
                    gui.SetWindowPos(self.hwnd, c.HWND_TOPMOST, *pos, 0, 0, flags)
                    self.last_pos = pos

                # Lock to DWM compositor vsync while dragging/moving for tear-free tracking.
                if (now - last_move_at < 0.25) and dwm is not None and dwm.DwmFlush() == 0:
                    continue
                user.MsgWaitForMultipleObjects(0, None, False, 32, c.QS_ALLINPUT)
        except Exception:
            log.exception("Quota HUD loop failed")
        finally:
            self.stopped.set()
            try:
                if self.hwnd:
                    gui.DestroyWindow(self.hwnd)
                gui.UnregisterClass(cls.lpszClassName, cls.hInstance)
            except Exception:
                pass


_ACTIVE_HUD: QuotaHud | None = None
_HUD_LOCK = threading.Lock()


def ensure_quota_hud(state_dir: Path) -> QuotaHud:
    global _ACTIVE_HUD
    with _HUD_LOCK:
        if _ACTIVE_HUD is None:
            _ACTIVE_HUD = QuotaHud(state_dir)
            _ACTIVE_HUD.start()
        return _ACTIVE_HUD
