"""Compatibility re-export of standalone `gb_tunnel` package."""

from gb_tunnel import (
    ADMIN_PORT,
    WINDOW_WATCH_MUTEX,
    TunnelController,
    format_check_outcome,
    format_tunnel_color,
    format_watcher_status_label,
    is_installed,
    is_window_watcher_running,
    tunnel_dir,
    watcher_script_path,
)

__all__ = [
    "ADMIN_PORT",
    "WINDOW_WATCH_MUTEX",
    "TunnelController",
    "format_check_outcome",
    "format_tunnel_color",
    "format_watcher_status_label",
    "is_installed",
    "is_window_watcher_running",
    "tunnel_dir",
    "watcher_script_path",
]
