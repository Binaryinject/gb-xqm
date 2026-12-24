"""Zero-patch UI hook wiring `gb_core.AutoPrefillPolicy` to Gemini Bridge's toolbar.

Patches `gemini_bridge.desktop_toolbar.ToolbarApi.{connector_state,set_connector}`
idempotently without modifying upstream Gemini Bridge source files:
- Only chats already bound to Bridge (`set_connector(..., True)` or `state["sent"]`)
  are eligible for auto-prefill.
- Uses `desktop_connector._Editor(hwnd).read()` to verify the input box is empty
  before calling `desktop_connector.set_connector(hwnd, name, True)`.
- Never overwrites user text and backs off if the user clears the prefilled tag.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from gb_core import DEFAULT_PREFILL_TEXT, AutoPrefillPolicy

log = logging.getLogger(__name__)

AUTO_PREFILL_ENV = "GB_XQM_AUTO_PREFILL"
_STATE_PATCH_ATTR = "_gb_xqm_autoprefill_wrapped"
_ORIG_STATE_ATTR = "_gb_xqm_orig_connector_state"
_ORIG_SET_ATTR = "_gb_xqm_orig_set_connector"
_PREFILL_COOLDOWN_SECONDS = 1.5

_POLICY = AutoPrefillPolicy(enabled=True, prefill_text=DEFAULT_PREFILL_TEXT)
_OVERRIDE: bool | None = None
_META_LOCK = threading.Lock()
_LAST_ACTIVE_TEXT: dict[str, str] = {}
_LAST_PREFILL_AT: dict[str, float] = {}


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
    snap = _POLICY.snapshot()
    snap["enabled"] = autoprefill_enabled()
    return snap


def _infer_send_transition(path: str, current_text: str, active: bool) -> bool:
    """Return True if an active bound input appears to have been sent (not cleared).

    When the user sends a message with `@Gemini Bridge <prompt>`, the editor text
    jumps from longer-than-just-tag to empty. When the user backspaces just the
    prefilled tag, the previous text only contained the tag itself.
    """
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


def install_autoprefill_patch() -> bool:
    """Idempotently hook `ToolbarApi.connector_state` and `ToolbarApi.set_connector`."""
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
                    _POLICY.bind_chat(path)
                elif active is False:
                    _POLICY.unbind_chat(path)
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
                _POLICY.bind_chat(path)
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
