"""Project-agnostic core helpers shared by Gemini Bridge plugin packages."""

from .mcp_client import StdioMcpSession
from .outline_langs import SUPPORTED_GENERIC_EXTS, extract_generic_symbols
from .project_profile import detect_project_profile, ignore_globs_for_profile
from .win_proc import build_env, hidden_startupinfo, run_process, win_creationflags

__all__ = [
    "SUPPORTED_GENERIC_EXTS",
    "StdioMcpSession",
    "build_env",
    "detect_project_profile",
    "extract_generic_symbols",
    "hidden_startupinfo",
    "ignore_globs_for_profile",
    "run_process",
    "win_creationflags",
]
