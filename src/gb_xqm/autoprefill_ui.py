"""Zero-patch UI hook wiring `gb_core.AutoPrefillPolicy` to Gemini Bridge's toolbar.

Patches `gemini_bridge.desktop_toolbar.ToolbarApi.{connector_state,set_connector}`
idempotently without modifying upstream Gemini Bridge source files:
- Recognizes already-bound chats via:
  1) `set_connector(..., True)` clicks,
  2) `state["sent"]` from Bridge's toolbar check,
  3) `session.ticket` (`lookupOnly=True`) so long chats whose ticket message
     is scrolled out of the DOM are still recognized automatically, and
  4) persistent `%LOCALAPPDATA%\\GeminiBridge\\gb-xqm-bound-chats.json`.
- Checks `desktop_connector._Editor(hwnd).blank()` so Quill's localized empty
  placeholder text (e.g. `"接着提问\\n"`) is treated as empty `""`.
- Calls `desktop_connector.set_connector(hwnd, name, True)` to insert the real
  `@Gemini Bridge` mention chip cleanly, with a cooldown and clear-suppression.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from gb_core import DEFAULT_PREFILL_TEXT, AutoPrefillPolicy

log = logging.getLogger(__name__)

AUTO_PREFILL_ENV = "GB_XQM_AUTO_PREFILL"
_STATE_PATCH_ATTR = "_gb_xqm_autoprefill_wrapped"
_ORIG_STATE_ATTR = "_gb_xqm_orig_connector_state"
_ORIG_SET_ATTR = "_gb_xqm_orig_set_connector"
_PREFILL_COOLDOWN_SECONDS = 1.5
_LOOKUP_CACHE_TTL_SECONDS = 15.0

_POLICY = AutoPrefillPolicy(enabled=True, prefill_text=DEFAULT_PREFILL_TEXT)
_OVERRIDE: bool | None = None
_META_LOCK = threading.Lock()
_LAST_ACTIVE_TEXT: dict[str, str] = {}
_LAST_PREFILL_AT: dict[str, float] = {}
_LOOKUP_CHECKED_AT: dict[str, float] = {}
_PERSISTED_PATHS: set[str] = set()
_STORE_LOADED = False


def _bound_store_path() -> Path:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local_app) / "GeminiBridge" / "gb-xqm-bound-chats.json"


def _load_bound_store() -> None:
    global _STORE_LOADED
    with _META_LOCK:
        if _STORE_LOADED:
            return
        _STORE_LOADED = True
        path = _bound_store_path()
        try:
            if not path.is_file():
                return
            data = json.loads(path.read_text(encoding="utf-8"))
            items = data.get("boundPaths") if isinstance(data, dict) else []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and item.startswith("/app/"):
                        _PERSISTED_PATHS.add(item)
                        _POLICY.bind_chat(item)
        except Exception:
            log.debug("Failed loading bound chats store", exc_info=True)


def _save_bound_store_locked() -> None:
    path = _bound_store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"boundPaths": sorted(_PERSISTED_PATHS)}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        log.debug("Failed saving bound chats store", exc_info=True)


def _bind_and_persist(chat_path: str) -> None:
    _POLICY.bind_chat(chat_path)
    with _META_LOCK:
        if chat_path not in _PERSISTED_PATHS:
            _PERSISTED_PATHS.add(chat_path)
            _save_bound_store_locked()


def _unbind_and_persist(chat_path: str) -> None:
    _POLICY.unbind_chat(chat_path)
    with _META_LOCK:
        if chat_path in _PERSISTED_PATHS:
            _PERSISTED_PATHS.discard(chat_path)
            _save_bound_store_locked()


def autoprefill_enabled() -> bool:
    if _OVERRIDE is not None:
        return _OVERRIDE
    return os.environ.get(AUTO_PREFILL_ENV, "1").strip().lower() not in {"0", "false", "no", "off"}


def set_autoprefill_override(enabled: bool | None) -> None:
    """Override auto-prefill enablement at runtime (used by tray menu)."""
    global _OVERRIDE
    _OVERRIDE = enabled
    _POLICY.set_enabled(autoprefill_enabled())


def autoprefill_status() -> dict[str, Any]:
    _load_bound_store()
    snap = _POLICY.snapshot()
    snap["enabled"] = autoprefill_enabled()
    return snap


def _infer_send_transition(path: str, current_text: str, active: bool) -> bool:
    """Return True if an active bound input appears to have been sent (not cleared)."""
    tag = DEFAULT_PREFILL_TEXT.strip()
    stripped = (current_text or "").strip()
    with _META_LOCK:
        prev = _LAST_ACTIVE_TEXT.get(path, "")
        if stripped and active:
            _LAST_ACTIVE_TEXT[path] = stripped
            return False
        if not stripped and prev:
            _LAST_ACTIVE_TEXT[path] = ""
            if len(prev) > len(tag) + 1:
                return True
    return False


def _read_editor_text(dc: Any, hwnd: int) -> str | None:
    try:
        with dc._lock:
            ed = dc._Editor(hwnd)
            # Quill exposes localized placeholder text (e.g. "接着提问") as Value even when empty.
            if ed.blank():
                return ""
            return str(ed.read() or "")
    except Exception:
        return None


def _can_attempt_prefill(path: str, now: float | None = None) -> bool:
    current = time.monotonic() if now is None else now
    with _META_LOCK:
        last = _LAST_PREFILL_AT.get(path, 0.0)
        if current - last < _PREFILL_COOLDOWN_SECONDS:
            return False
        _LAST_PREFILL_AT[path] = current
        return True


def _lookup_bound_ticket(host: Any, cid: str | None, chat_path: str) -> bool:
    """Ask Bridge's local API (lookupOnly) if `chat_path` already has a session ticket."""
    if not cid or host is None:
        return False
    now = time.monotonic()
    with _META_LOCK:
        last = _LOOKUP_CHECKED_AT.get(chat_path, 0.0)
        if now - last < _LOOKUP_CACHE_TTL_SECONDS:
            return False
        _LOOKUP_CHECKED_AT[chat_path] = now
    try:
        reply = host.api.dispatch(
            {
                "v": 1,
                "op": "session.ticket",
                "cid": cid,
                "path": chat_path,
                "lookupOnly": True,
            }
        )
        token = (reply or {}).get("data", {}).get("sessionToken")
        return bool(token)
    except Exception:
        return False


def install_autoprefill_patch() -> bool:
    """Idempotently hook `ToolbarApi.connector_state` and `ToolbarApi.set_connector`."""
    _load_bound_store()
    if os.name != "nt":
        return False
    try:
        from gemini_bridge import desktop_toolbar
    except Exception:
        log.debug("gemini_bridge.desktop_toolbar unavailable; skipping auto-prefill patch.")
        return False

    api_cls = getattr(desktop_toolbar, "ToolbarApi", None)
    if api_cls is None:
        return False
    current_state = getattr(api_cls, "connector_state", None)
    current_set = getattr(api_cls, "set_connector", None)
    if current_state is None or current_set is None:
        return False
    if getattr(current_state, _STATE_PATCH_ATTR, False):
        return True

    orig_state = current_state
    orig_set = current_set
    chat_path_re = getattr(desktop_toolbar, "CHAT_PATH", None)

    def _is_chat_path(path: str) -> bool:
        return bool(path and chat_path_re is not None and chat_path_re.fullmatch(path))

    def _wrapped_set_connector(self, name, active, cid):
        state = orig_set(self, name, active, cid)
        try:
            path = str((state or {}).get("chatPath") or "")
            if _is_chat_path(path):
                if active is True and state.get("active"):
                    _bind_and_persist(path)
                elif active is False:
                    _unbind_and_persist(path)
        except Exception:
            log.debug("auto-prefill set_connector hook error", exc_info=True)
        return state

    def _wrapped_connector_state(self, name, cid):
        state = orig_state(self, name, cid)
        try:
            if not isinstance(state, dict):
                return state
            path = str(state.get("chatPath") or "")
            if not _is_chat_path(path):
                return state

            if state.get("sent"):
                _bind_and_persist(path)
            elif not _POLICY.is_bound(path) and _lookup_bound_ticket(getattr(self, "_host", None), cid, path):
                _bind_and_persist(path)

            if not autoprefill_enabled() or not _POLICY.is_bound(path):
                return state
            if not state.get("available"):
                return state

            hwnd = self._client()
            if not hwnd:
                return state

            from gemini_bridge import desktop_connector as dc

            editor_text = _read_editor_text(dc, hwnd)
            if editor_text is None:
                return state

            active = bool(state.get("active"))
            if _infer_send_transition(path, editor_text, active):
                _POLICY.mark_sent(path)

            if active:
                _POLICY.observe(path, editor_text)
                return state

            decision = _POLICY.observe(path, editor_text)
            if decision.should_prefill and _can_attempt_prefill(path):
                res = dc.set_connector(hwnd, name, True)
                if isinstance(res, dict) and res.get("active"):
                    state["active"] = True
                    log.info("Auto-prefilled %r for bound chat %s", name, path)
        except Exception:
            log.debug("auto-prefill connector_state hook error", exc_info=True)
        return state

    setattr(_wrapped_connector_state, _STATE_PATCH_ATTR, True)
    setattr(_wrapped_connector_state, _ORIG_STATE_ATTR, orig_state)
    setattr(_wrapped_set_connector, _ORIG_SET_ATTR, orig_set)
    api_cls.connector_state = _wrapped_connector_state
    api_cls.set_connector = _wrapped_set_connector
    log.info("Installed gb-xqm auto-prefill hook for bound Gemini Bridge chats.")
    return True


def uninstall_autoprefill_patch() -> bool:
    """Restore original `ToolbarApi.connector_state` and `ToolbarApi.set_connector`."""
    restored = False
    try:
        from gemini_bridge import desktop_toolbar
        api_cls = getattr(desktop_toolbar, "ToolbarApi", None)
        if api_cls is None:
            return False
        cur_state = getattr(api_cls, "connector_state", None)
        orig_state = getattr(cur_state, _ORIG_STATE_ATTR, None)
        if orig_state is not None:
            api_cls.connector_state = orig_state
            restored = True
        cur_set = getattr(api_cls, "set_connector", None)
        orig_set = getattr(cur_set, _ORIG_SET_ATTR, None)
        if orig_set is not None:
            api_cls.set_connector = orig_set
            restored = True
    except Exception:
        pass
    return restored
