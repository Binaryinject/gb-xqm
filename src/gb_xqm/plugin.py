"""Official Gemini Bridge plugin entry points for ProjectXQM (Unity + SVN + AI Env)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from .ai_env import (
    CODEBASE_MEMORY_READ_TOOLS,
    LUBAN_EXEC_TOOLS,
    LUBAN_READ_TOOLS,
    MCP_HUB,
    xqm_env_status_impl,
    xqm_mcp_call_impl,
    xqm_openspec_impl,
    xqm_skill_impl,
)
from .outline import batch_outline_impl, batch_read_ranges_impl, code_outline_impl
from .project_qa import batch_verify_impl, project_index_impl, project_lint_impl
from .quota_hud import ensure_quota_hud, load_quota_state, quota_summary
from .search import batch_search_impl, unity_search_impl
from .autoprefill_ui import install_autoprefill_patch
from .silent_exec import install_silent_command_patch, prewarm_pool
from .svn_tools import svn_commit_safe_impl, svn_read_impl
from .tray import ensure_tray
from .unity_cli import find_unity_project_dir, unity_compile_impl, unity_test_impl
from .unity_refs import unity_guid_lookup_impl

_READ_TOOLS = {
    "unity_search",
    "xqm_batch_search",
    "unity_guid_lookup",
    "svn_read",
    "code_outline",
    "batch_read_ranges",
    "project_index",
    "project_lint",
    "xqm_batch_verify",
    "xqm_env_status",
    "xqm_skill",
    "xqm_graph_call",
    "xqm_luban_read",
    "xqm_openspec",
    "gemini_quota_get",
}

_EXEC_TOOLS = {
    "unity_compile",
    "unity_test",
    "xqm_luban_generate",
    "svn_commit_safe",
}


class _BatchQueryItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text", "regex", "name", "guid", "svn_status"] = "text"
    query: str = ""
    under: str = "."
    glob: str = "*"
    output_mode: Literal["content", "files", "count"] = "content"
    limit: Annotated[int, Field(ge=1, le=100)] = 25
    include_meta: bool = False
    label: str | None = None


def _parse_args_json(raw: str | None) -> dict[str, Any]:
    s = (raw or "").strip()
    if not s:
        return {}
    data = json.loads(s)
    if not isinstance(data, dict):
        raise ValueError("`arguments_json` must decode to a JSON object.")
    return data


def _register_read_tools(ctx) -> None:
    from gemini_bridge.permission_scope import Scope

    try:
        install_silent_command_patch()
    except Exception:
        pass
    try:
        install_autoprefill_patch()
    except Exception:
        pass

    mcp = ctx.mcp
    projects = ctx.projects
    ro = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    @mcp.tool(annotations=ro)
    async def unity_search(
        query: Annotated[str, Field(min_length=1, max_length=512)],
        mode: Literal["text", "name"] = "text",
        output_mode: Literal["content", "files", "count"] = "content",
        under: str = ".",
        glob: str = "*",
        case_sensitive: bool = False,
        include_ignored: bool = False,
        include_meta: bool = False,
        regex: bool = False,
        group_by_file: bool = False,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=120)] = 40,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Fast multi-threaded ripgrep search for Unity + SVN projects (ProjectXQM 高速搜索，优先于内置 search_files). Use output_mode='files' or 'count' for broad scans before reading content. Automatically skips .svn/, tmp/, output/, Library/, Temp/, obj/, Logs/, Bundles/, HotUpdateBaselines/, binary assets, and (unless include_meta=true) *.meta."""
        return await asyncio.to_thread(
            unity_search_impl, projects,
            query=query, mode=mode, output_mode=output_mode, under=under, glob=glob,
            case_sensitive=case_sensitive, include_ignored=include_ignored,
            include_meta=include_meta, offset=offset, limit=limit,
            regex=regex, group_by_file=group_by_file, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def xqm_batch_search(
        queries: Annotated[list[_BatchQueryItem], Field(min_length=1, max_length=12)],
        max_total_chars: Annotated[int, Field(ge=2000, le=40000)] = 20000,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Run 1-12 parallel queries in ONE MCP round-trip (批量并行搜索，大幅减少往返). Each item supports type='text'|'regex'|'name'|'guid'|'svn_status', query, under, glob, output_mode='content'|'files'|'count', limit, include_meta, label."""
        raw_queries = [q.model_dump() for q in queries]
        return await asyncio.to_thread(
            batch_search_impl, projects,
            queries=raw_queries, max_total_chars=max_total_chars,
            project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def unity_guid_lookup(
        guid: str | None = None,
        asset_path: str | None = None,
        under: str | None = None,
        find_references: bool = True,
        limit: Annotated[int, Field(ge=1, le=200)] = 80,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Bidirectional Unity GUID <-> asset path and serialized reference lookup via ripgrep (Unity 资源 GUID 与 prefab/unity/mat/asset 引用双向反查). Provide exactly one of `guid` or `asset_path`."""
        return await asyncio.to_thread(
            unity_guid_lookup_impl, projects,
            guid=guid, asset_path=asset_path, under=under,
            find_references=find_references, limit=limit,
            project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def svn_read(
        action: Literal["status", "diff", "log", "info", "blame"] = "status",
        paths: list[str] | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        revision: str | None = None,
        args: list[str] | None = None,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Read-only SVN inspection with UTF-8 XML decoding (查看 SVN 状态、diff、中文日志、info、blame，无乱码)."""
        return await asyncio.to_thread(
            svn_read_impl, projects,
            action=action, paths=paths, limit=limit,
            revision=revision, args=args, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def code_outline(
        path: str | None = None,
        paths: list[str] | None = None,
        max_symbols: Annotated[int, Field(ge=1, le=400)] = 160,
        max_total_chars: Annotated[int, Field(ge=2000, le=40000)] = 20000,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Fast line-numbered outline for one `path` or batch `paths` (up to 30 files in parallel) for .cs, .shader, .hlsl, .cginc, .compute, .md, .json, .asmdef, .asmref."""
        if paths:
            return await asyncio.to_thread(
                batch_outline_impl, projects,
                paths=paths, max_symbols_per_file=min(max_symbols, 120),
                max_total_chars=max_total_chars, project=project, worktree=worktree,
            )
        if not path:
            raise ValueError("Provide either `path` or `paths`.")
        return await asyncio.to_thread(
            code_outline_impl, projects,
            path=path, max_symbols=max_symbols, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def batch_read_ranges(
        ranges: list[str],
        max_total_chars: Annotated[int, Field(ge=1000, le=40000)] = 24000,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Read up to 20 'path:start-end' slices in one call to minimize MCP round-trips (一次调用批量读取多个文件行段)."""
        return await asyncio.to_thread(
            batch_read_ranges_impl, projects,
            ranges=ranges, max_total_chars=max_total_chars, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def project_index(
        query: str,
        paths: list[str] | None = None,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Query the project's `.agents/workflows/index.py` router to discover relevant skills and docs (按任务描述与变动路径查项目 Skill 与规范文档)."""
        return await asyncio.to_thread(
            project_index_impl, projects,
            query=query, paths=paths, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def project_lint(
        paths: list[str] | None = None,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Quick ProjectXQM preflight lint: missing/orphan .meta, System.Linq vs ZLinq, non-null targetTexture, invalid UTF-8. Defaults to modified files from `svn status` when `paths` is omitted."""
        return await asyncio.to_thread(
            project_lint_impl, projects,
            paths=paths, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def xqm_batch_verify(
        paths: list[str] | None = None,
        include_openspec: bool = False,
        output_mode: Literal["compact", "full"] = "compact",
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Compact read-only preflight suite running `svn status` + `project_lint` (+ optional `openspec validate`). Returns 1-line PASS summaries and expands details only on issues/failures."""
        return await asyncio.to_thread(
            batch_verify_impl, projects,
            paths=paths, include_openspec=include_openspec,
            output_mode=output_mode, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def xqm_env_status(
        run_setup_probe: bool = False,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Inspect ProjectXQM's AI environment (.mcp.json servers, .agents/skills count, CLI paths, optional SetupAiEnv.ps1 -Json report)."""
        return await asyncio.to_thread(
            xqm_env_status_impl, projects,
            run_setup_probe=run_setup_probe, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def xqm_skill(
        skill: str | None = None,
        subpath: str = "SKILL.md",
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """List all project skills under `.agents/skills/` or read a specific skill's SKILL.md / helper file (直接读取项目内置的 22 个 Skill)."""
        return await asyncio.to_thread(
            xqm_skill_impl, projects,
            skill=skill, subpath=subpath, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def xqm_graph_call(
        tool: str,
        arguments_json: str = "{}",
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Proxy read-only calls to the project's `codebase-memory-mcp` server declared in `.mcp.json`. Pass tool arguments as a JSON object string in `arguments_json` (e.g. `'{\"name_pattern\":\"Order\"}'`)."""
        return await asyncio.to_thread(
            xqm_mcp_call_impl, projects,
            server_name="codebase-memory-mcp", tool_name=tool,
            arguments=_parse_args_json(arguments_json), allowlist=CODEBASE_MEMORY_READ_TOOLS,
            project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def xqm_luban_read(
        tool: Literal["list_tables", "describe", "get_schema", "search_docs", "validate"],
        arguments_json: str = "{}",
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Proxy read-only calls to the project's `luban` MCP server declared in `.mcp.json`. Pass optional arguments as JSON string in `arguments_json`; `conf` is auto-detected when omitted."""
        return await asyncio.to_thread(
            xqm_mcp_call_impl, projects,
            server_name="luban", tool_name=tool,
            arguments=_parse_args_json(arguments_json), allowlist=LUBAN_READ_TOOLS,
            timeout=60.0, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=ro)
    async def xqm_openspec(
        action: Literal["list", "show", "status", "validate"] = "list",
        target: str | None = None,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Read-only OpenSpec CLI wrapper (`list`, `show`, `status`, `validate`)."""
        return await asyncio.to_thread(
            xqm_openspec_impl, projects,
            action=action, target=target, project=project, worktree=worktree,
        )

    hud = ensure_quota_hud(ctx.state)

    def _cleanup_all() -> None:
        hud.stop()
        MCP_HUB.close_all()

    tray = ensure_tray(ctx.state, hud, on_quit=_cleanup_all)

    @mcp.tool(annotations=ro)
    async def gemini_quota_get(
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Return the latest Gemini 5-hour and weekly quota snapshot captured from Gemini Desktop UIA (`gb-xqm-quota.json`)."""
        return await asyncio.to_thread(lambda: hud.get_summary() if hud else quota_summary(load_quota_state(ctx.state / "gb-xqm-quota.json")))

    def resolve_read(resolver, cid, action, args):
        project_name, _, checkout = resolver.select(args.get("project"), args.get("worktree"))
        targets = [str(checkout)]
        return Scope(
            project_name,
            ("read",),
            targets,
            f"gb-xqm read action: {action}",
        )

    ctx.register_tools(_READ_TOOLS, resolve_read)

    # Lazily prewarm .mcp.json stdio servers and persistent PowerShell after startup.
    try:
        _, _, default_checkout = projects.select()
        MCP_HUB.prewarm(default_checkout, delay_seconds=3.0)
        prewarm_pool(default_checkout, delay_seconds=3.5)
    except Exception:
        pass

    async def shutdown_hub() -> None:
        tray.stop()
        hud.stop()
        await asyncio.to_thread(MCP_HUB.close_all)

    ctx.shutdown.append(shutdown_hub)


def _register_exec_tools(ctx) -> None:
    from gemini_bridge.permission_scope import Scope

    try:
        install_silent_command_patch()
    except Exception:
        pass

    mcp = ctx.mcp
    projects = ctx.projects
    mutating = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)

    @mcp.tool(annotations=mutating)
    async def unity_compile(
        wait_seconds: Annotated[int, Field(ge=5, le=180)] = 90,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Trigger `unity command script recompile` and poll `script recompile_status` (Unity CLI 编译并等待结果，禁止 Computer Use)."""
        return await asyncio.to_thread(
            unity_compile_impl, projects,
            wait_seconds=wait_seconds, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=mutating)
    async def unity_test(
        mode: Literal["EditMode", "PlayMode"] = "EditMode",
        filter_name: str = "EBGame.Core.Tests",
        filter_type: Literal["assembly", "class", "method", "category"] = "assembly",
        timeout_seconds: Annotated[float, Field(ge=15.0, le=300.0)] = 180.0,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Run Unity CLI tests and return compact JSON summary (通过 Unity CLI 跑 EditMode/PlayMode 测试)."""
        return await asyncio.to_thread(
            unity_test_impl, projects,
            mode=mode, filter_name=filter_name, filter_type=filter_type,
            timeout_seconds=timeout_seconds, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=mutating)
    async def xqm_luban_generate(
        args: str,
        luban_dll: str | None = None,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Proxy `luban` MCP `generate` tool to regenerate config outputs (需高风险审批)."""
        payload: dict[str, Any] = {"args": args}
        if luban_dll:
            payload["lubanDll"] = luban_dll
        return await asyncio.to_thread(
            xqm_mcp_call_impl, projects,
            server_name="luban", tool_name="generate",
            arguments=payload, allowlist=LUBAN_EXEC_TOOLS,
            timeout=120.0, project=project, worktree=worktree,
        )

    @mcp.tool(annotations=mutating)
    async def svn_commit_safe(
        message: Annotated[str, Field(min_length=1, max_length=4000)],
        targets: list[str],
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Commit explicit paths to SVN using a UTF-8 message file + `--encoding UTF-8` and automatically read back `svn log --xml` to verify Chinese text integrity."""
        return await asyncio.to_thread(
            svn_commit_safe_impl, projects,
            message=message, targets=targets, project=project, worktree=worktree,
        )

    def resolve_exec(resolver, cid, action, args):
        project_name, _, checkout = resolver.select(args.get("project"), args.get("worktree"))
        if action in {"unity_compile", "unity_test"}:
            unity_dir = find_unity_project_dir(checkout)
            return Scope(
                project_name,
                ("command",),
                [str(unity_dir)],
                f"Unity CLI: {action}",
                command_prefix="unity command",
            )
        if action == "svn_commit_safe":
            targets = [str(checkout / t) for t in (args.get("targets") or [])[:20]]
            return Scope(
                project_name,
                ("plugin:xqm_exec",),
                targets or [str(checkout)],
                f"SVN UTF-8 安全提交 ({len(args.get('targets') or [])} 个目标)",
            )
        return Scope(
            project_name,
            ("plugin:xqm_exec",),
            [str(checkout)],
            f"gb-xqm-exec: {action}",
        )

    ctx.register_tools(_EXEC_TOOLS, resolve_exec)


@dataclass(frozen=True)
class _PluginSpec:
    id: str
    name: str
    description: str
    permission_key: str
    risk: str
    _register: object

    def register_tools(self, ctx) -> None:
        self._register(ctx)


READ_PLUGIN = _PluginSpec(
    id="gb-xqm",
    name="ProjectXQM Unity/SVN/AI 环境只读套件",
    description="高速 rg 搜索、GUID 反查、SVN 只读 UTF-8 查询、代码大纲、批量读段、硬规则快检，以及直连 .mcp.json（codebase-memory-mcp / luban）、22 个 Skill、index.py 和 openspec。",
    permission_key="xqm_read",
    risk="normal",
    _register=_register_read_tools,
)

EXEC_PLUGIN = _PluginSpec(
    id="gb-xqm-exec",
    name="ProjectXQM Unity/SVN/Luban 执行套件",
    description="Unity CLI 编译/测试、Luban 生成与 SVN UTF-8 安全提交（提交后自动 log --xml 回读校验）。",
    permission_key="xqm_exec",
    risk="high",
    _register=_register_exec_tools,
)
