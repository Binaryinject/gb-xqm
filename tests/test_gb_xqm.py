"""Unit and contract tests for gb-xqm."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gb_core import (
    detect_project_profile,
    extract_generic_symbols,
    ignore_globs_for_profile,
)
from gb_core.mcp_client import is_transport_error
from gb_xqm import EXEC_PLUGIN, READ_PLUGIN
from gb_xqm.ai_env import CODEBASE_MEMORY_READ_TOOLS, LUBAN_READ_TOOLS, xqm_env_status_impl, xqm_skill_impl
from gb_xqm.common import parse_extension_glob
from gb_xqm.outline import batch_outline_impl, batch_read_ranges_impl, code_outline_impl
from gb_xqm.project_qa import batch_verify_impl, project_lint_impl
from gb_xqm.quota_hud import (
    apply_auto_rollover,
    compute_pill_position,
    format_short_reset,
    format_updated_age,
    is_auto_refresh_due,
    parse_quota_texts,
    parse_reset_ms,
    quota_summary,
)
from gb_xqm.search import batch_search_impl, unity_search_impl
from gb_xqm.silent_exec import (
    build_hidden_powershell_argv,
    build_launcher_argv,
    build_persistent_invocation,
    hidden_startupinfo,
    install_silent_command_patch,
    is_classic_powershell,
    parse_stdout_sentinel,
    pool_status,
    reset_pool,
    set_persistent_override,
    strip_stderr_sentinel,
    uninstall_silent_command_patch,
)
from gb_xqm.unity_cli import _is_compile_finished
from gb_xqm.tray import _format_check_outcome, format_quota_tooltip, format_watcher_status_label
from gb_xqm.tunnel import format_tunnel_color
from gb_xqm.svn_tools import _parse_log_xml, _parse_status_xml
from gb_xqm.unity_refs import unity_guid_lookup_impl


class _FakeProjects:
    def __init__(self, checkout: Path):
        self.checkout = checkout.resolve()

    def select(self, project=None, worktree=None):
        return "TestProject", {"root": str(self.checkout)}, self.checkout

    def path(self, checkout: Path, value: str) -> Path:
        p = Path(value)
        full = (p if p.is_absolute() else checkout / p).resolve()
        if not full.is_relative_to(checkout.resolve()):
            raise PermissionError("Outside checkout")
        return full


class TestGbXqm(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.projects = _FakeProjects(self.root)
        # Create fake Unity + SVN workspace
        (self.root / ".svn" / "pristine").mkdir(parents=True)
        (self.root / ".svn" / "pristine" / "dup.cs").write_text("class UniqueNeedle {}", encoding="utf-8")
        (self.root / "tmp").mkdir()
        (self.root / "tmp" / "junk.cs").write_text("class UniqueNeedle {}", encoding="utf-8")
        (self.root / "ProjectXQM" / "Library").mkdir(parents=True)
        (self.root / "ProjectXQM" / "Library" / "cache.cs").write_text("class UniqueNeedle {}", encoding="utf-8")

        assets = self.root / "ProjectXQM" / "Assets" / "Scripts"
        assets.mkdir(parents=True)
        cs = assets / "PlayerController.cs"
        cs.write_text(
            "using System.Linq;\n"
            "namespace Game.UI {\n"
            "    public class PlayerController {\n"
            "        public void Move() { var x = UniqueNeedle; cam.targetTexture = rt; }\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        guid = "a" * 32
        (assets / "PlayerController.cs.meta").write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")
        (assets / "Orphan.cs.meta").write_text("fileFormatVersion: 2\nguid: " + "b" * 32 + "\n", encoding="utf-8")
        (assets / "NoMeta.cs").write_text("public class NoMeta {}\n", encoding="utf-8")
        prefab = self.root / "ProjectXQM" / "Assets" / "UI.prefab"
        prefab.write_text(f"m_Script: {{fileID: 11500000, guid: {guid}, type: 3}}\n", encoding="utf-8")
        (self.root / "ProjectXQM" / "Assets" / "UI.prefab.meta").write_text("fileFormatVersion: 2\nguid: " + "c" * 32 + "\n", encoding="utf-8")
        (self.root / ".mcp.json").write_text(json.dumps({"mcpServers": {"codebase-memory-mcp": {"command": "codebase-memory-mcp"}}}), encoding="utf-8")
        skill_dir = self.root / ".agents" / "skills" / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo skill\n---\n# Body\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_extension_glob(self):
        self.assertEqual(parse_extension_glob("*.cs"), ["cs"])
        self.assertEqual(parse_extension_glob("*.{cs, shader}"), ["cs", "shader"])
        self.assertIsNone(parse_extension_glob("Assets/*"))
        self.assertIsNone(parse_extension_glob("*"))

    def test_unity_search_skips_svn_tmp_library_and_meta(self):
        res = unity_search_impl(self.projects, query="UniqueNeedle", mode="text", glob="*.cs")
        paths = [m["path"] for m in res["matches"]]
        self.assertEqual(paths, ["ProjectXQM/Assets/Scripts/PlayerController.cs"])

        name_res = unity_search_impl(self.projects, query="Player", mode="name")
        name_paths = [m["path"] for m in name_res["matches"]]
        self.assertEqual(name_paths, ["ProjectXQM/Assets/Scripts/PlayerController.cs"])

        meta_res = unity_search_impl(self.projects, query="aaaa", mode="text", include_meta=True)
        self.assertTrue(any(m["path"].endswith(".meta") for m in meta_res["matches"]))

    def test_unity_guid_lookup(self):
        guid = "a" * 32
        res_by_guid = unity_guid_lookup_impl(self.projects, guid=guid)
        self.assertEqual(res_by_guid["asset_path"], "ProjectXQM/Assets/Scripts/PlayerController.cs")
        self.assertTrue(any(r["path"] == "ProjectXQM/Assets/UI.prefab" for r in res_by_guid["references"]))

        res_by_path = unity_guid_lookup_impl(self.projects, asset_path="ProjectXQM/Assets/Scripts/PlayerController.cs")
        self.assertEqual(res_by_path["guid"], guid)
        self.assertEqual(res_by_path["reference_count"], 1)

    def test_outline_and_batch_read(self):
        out = code_outline_impl(self.projects, path="ProjectXQM/Assets/Scripts/PlayerController.cs")
        names = [s["name"] for s in out["symbols"]]
        self.assertIn("Game.UI", names)
        self.assertIn("PlayerController", names)
        self.assertIn("Move", names)

        br = batch_read_ranges_impl(self.projects, ranges=["ProjectXQM/Assets/Scripts/PlayerController.cs:1-3"])
        self.assertTrue(br["slices"][0]["ok"])
        self.assertIn("using System.Linq;", br["slices"][0]["content"])

    def test_project_lint(self):
        res = project_lint_impl(
            self.projects,
            paths=[
                "ProjectXQM/Assets/Scripts/PlayerController.cs",
                "ProjectXQM/Assets/Scripts/Orphan.cs.meta",
                "ProjectXQM/Assets/Scripts/NoMeta.cs",
            ],
        )
        rules = {i["rule"] for i in res["issues"]}
        self.assertIn("prefer-zlinq", rules)
        self.assertIn("check-target-texture", rules)
        self.assertIn("orphan-meta", rules)
        self.assertIn("missing-meta", rules)

    def test_svn_xml_parsers(self):
        log_xml = '<?xml version="1.0"?><log><logentry revision="2199"><author>dev</author><date>2026-12-24</date><msg>中文测试消息</msg><paths><path action="M">/trunk/A.cs</path></paths></logentry></log>'
        logs = _parse_log_xml(log_xml)
        self.assertEqual(logs[0]["revision"], 2199)
        self.assertEqual(logs[0]["message"], "中文测试消息")

        st_xml = f'<?xml version="1.0"?><status><target path="."><entry path="{self.root / "ProjectXQM/Assets/UI.prefab"}"><wc-status item="modified" props="none"/></entry></target></status>'
        st = _parse_status_xml(st_xml, self.root)
        self.assertEqual(st[0]["status"], "modified")
        self.assertEqual(st[0]["path"], "ProjectXQM/Assets/UI.prefab")

    def test_ai_env_and_skills(self):
        st = xqm_env_status_impl(self.projects)
        self.assertEqual(st["vcs"], "svn")
        self.assertIn("codebase-memory-mcp", st["mcp_json_servers"])
        self.assertEqual(st["skills_count"], 1)
        sk = xqm_skill_impl(self.projects)
        self.assertEqual(sk["skills"][0]["name"], "demo-skill")
        body = xqm_skill_impl(self.projects, skill="demo-skill")
        self.assertIn("# Body", body["content"])
        self.assertIn("search_graph", CODEBASE_MEMORY_READ_TOOLS)
        self.assertIn("list_tables", LUBAN_READ_TOOLS)

    def test_plugin_metadata_contract(self):
        self.assertEqual(READ_PLUGIN.risk, "normal")
        self.assertEqual(EXEC_PLUGIN.risk, "high")
        self.assertNotEqual(READ_PLUGIN.id, EXEC_PLUGIN.id)
        self.assertNotEqual(READ_PLUGIN.permission_key, EXEC_PLUGIN.permission_key)

    def test_quota_parsing_and_placement(self):
        from datetime import datetime
        now = datetime(2026, 12, 24, 9, 1)
        texts = [
            "当前用量已使用 0%重置时间：9:50",
            "每周限额重置时间：12月29日10:50已使用 1%",
        ]
        parsed = parse_quota_texts(texts, now=now)
        self.assertEqual(parsed["used5h"], 0.0)
        self.assertEqual(parsed["reset5h"], "9:50")
        self.assertEqual(parsed["usedWeekly"], 1.0)
        self.assertEqual(parsed["resetWeekly"], "12月29日10:50")
        self.assertEqual(format_short_reset(parsed["resetWeekly"]), "12/29")
        self.assertEqual(format_short_reset(parsed["reset5h"]), "9:50")
        self.assertIsNotNone(parse_reset_ms("9:50", now))
        summary = quota_summary(parsed, now_ms=int(now.timestamp() * 1000))
        self.assertEqual(summary["window5h"]["remainingPercent"], 100.0)
        self.assertEqual(summary["weekly"]["remainingPercent"], 99.0)
        self.assertFalse(summary["window5h"]["pastReset"])

        # Auto-rollover resets expired 5h window without touching unexpired weekly window.
        st = dict(parsed, used5h=42.0, usedWeekly=15.0)
        changed = apply_auto_rollover(st, now_ms=st["reset5hMs"] + 60_000)
        self.assertTrue(changed)
        self.assertEqual(st["used5h"], 0.0)
        self.assertIsNone(st["reset5hMs"])
        self.assertTrue(st["rolledOver5h"])
        self.assertEqual(st["usedWeekly"], 15.0)
        self.assertIsNotNone(st["resetWeeklyMs"])

        # Default 'inside' placement: seamlessly inside Bridge Island blank gap right of "最近记录".
        placed_inside = compute_pill_position((0, 0, 1200, 900), (400, 50, 1084, 108), (140, 58), 1.0)
        self.assertEqual(format_updated_age(None, now_ms=100_000), "")
        self.assertEqual(format_updated_age(100_000, now_ms=130_000), "刚刚")
        self.assertEqual(format_updated_age(100_000, now_ms=400_000), "5m前")
        self.assertEqual(format_updated_age(100_000, now_ms=7_400_000), "2h前")

        now_ms = 20 * 60_000
        base = {"enabled": True, "autoRefresh": True, "autoRefreshMinutes": 10, "updatedAt": 5 * 60_000}
        self.assertTrue(is_auto_refresh_due(base, now_ms=now_ms, last_attempt_ms=0, idle_seconds=60.0))
        self.assertFalse(is_auto_refresh_due(base, now_ms=now_ms, last_attempt_ms=0, idle_seconds=30.0))
        self.assertFalse(is_auto_refresh_due(dict(base, autoRefresh=False), now_ms=now_ms, last_attempt_ms=0, idle_seconds=120.0))
        self.assertFalse(is_auto_refresh_due(dict(base, updatedAt=15 * 60_000), now_ms=now_ms, last_attempt_ms=0, idle_seconds=120.0))
        self.assertFalse(is_auto_refresh_due(base, now_ms=now_ms, last_attempt_ms=now_ms - 60_000, idle_seconds=120.0))

        self.assertIsNotNone(placed_inside)
        pos_in, emb_in = placed_inside
        self.assertTrue(emb_in)
        self.assertEqual(pos_in, (400 + 104, 50))

        # Compact top pill (<340 logical width) hides quota badge cleanly.
        self.assertIsNone(compute_pill_position((0, 0, 1200, 900), (500, 50, 636, 108), (140, 58), 1.0))

        # Optional 'left' placement still works when requested.
        placed_left = compute_pill_position((0, 0, 1200, 900), (400, 50, 900, 108), (150, 58), 1.0, layout="left")
        self.assertIsNotNone(placed_left)
        pos, embedded = placed_left
        self.assertFalse(embedded)
        self.assertLess(pos[0], 400)

    def test_tray_tooltip(self):
        self.assertEqual(format_quota_tooltip({}), "Gemini Bridge")
        tip = format_quota_tooltip({
            "showRemaining": False,
            "window5h": {"usedPercent": 0.0, "remainingPercent": 100.0},
            "weekly": {"usedPercent": 1.0, "remainingPercent": 99.0},
        })
        self.assertEqual(tip, "Gemini Bridge · 5h 0% | 周 1%")
        tip_rem = format_quota_tooltip({
            "showRemaining": True,
            "window5h": {"usedPercent": 12.5, "remainingPercent": 87.5},
            "weekly": {"usedPercent": 1.0, "remainingPercent": 99.0},
        })
        self.assertEqual(tip_rem, "Gemini Bridge · 5h 余87.5% | 周 余99%")

    def test_tray_watcher_labels(self):
        self.assertEqual(format_watcher_status_label(False, False), "窗口监听: 未安装")
        self.assertEqual(format_watcher_status_label(True, False), "窗口监听: 未启动")
        self.assertEqual(format_watcher_status_label(True, True), "窗口监听: 运行中")
        self.assertEqual(format_watcher_status_label(True, True, "链路正常"), "窗口监听: 运行中  ·  链路正常")
        self.assertEqual(_format_check_outcome("healthy: ok"), "链路正常")
        self.assertEqual(_format_check_outcome("would_recover: stopped"), "检测到待恢复")
        self.assertEqual(_format_check_outcome("timeout: net"), "探测超时(已保留进程)")
        self.assertEqual(_format_check_outcome("skipped: other"), "已跳过")
        self.assertEqual(_format_check_outcome("recovered: ok"), "已恢复")

    def test_tunnel_indicator_render_and_colors(self):
        from gb_xqm.quota_hud import render_quota_pill
        self.assertEqual(format_tunnel_color("online", False), "#6fd8a0")
        self.assertEqual(format_tunnel_color("starting", False), "#f5c96e")
        self.assertEqual(format_tunnel_color("offline", False), "#f48c84")
        img, meta = render_quota_pill(
            {"used5h": 0.0, "usedWeekly": 1.0, "showRemaining": True, "detailed": False},
            scale=1.0, light=False, embedded=True, tunnel_status="online", return_meta=True,
        )
        self.assertIsNotNone(meta["tunnel_split_px"])
        self.assertGreater(img.width, meta["tunnel_split_px"])

    def test_search_output_modes_and_batch_search(self):
        files_res = unity_search_impl(self.projects, query="UniqueNeedle", output_mode="files", glob="*.cs")
        self.assertEqual(files_res["engine"], "rg-files-match")
        self.assertEqual([m["path"] for m in files_res["matches"]], ["ProjectXQM/Assets/Scripts/PlayerController.cs"])

        cnt_res = unity_search_impl(self.projects, query="UniqueNeedle", output_mode="count", glob="*.cs")
        self.assertEqual(cnt_res["engine"], "rg-count")
        self.assertEqual(cnt_res["matches"][0]["count"], 1)

        batch = batch_search_impl(
            self.projects,
            queries=[
                {"type": "text", "query": "UniqueNeedle", "glob": "*.cs", "output_mode": "files"},
                {"type": "name", "query": "Player"},
                {"type": "guid", "query": "a" * 32},
            ],
        )
        self.assertEqual(batch["query_count"], 3)
        self.assertTrue(all(r["ok"] for r in batch["results"]))
        self.assertEqual(batch["results"][2]["asset_path"], "ProjectXQM/Assets/Scripts/PlayerController.cs")

    def test_batch_outline_and_batch_verify(self):
        bo = batch_outline_impl(
            self.projects,
            paths=["ProjectXQM/Assets/Scripts/PlayerController.cs", "ProjectXQM/Assets/Scripts/Missing.cs"],
        )
        self.assertEqual(bo["file_count"], 2)
        self.assertTrue(bo["files"][0]["ok"])
        self.assertFalse(bo["files"][1]["ok"])

        bv = batch_verify_impl(
            self.projects,
            paths=["ProjectXQM/Assets/Scripts/PlayerController.cs"],
            output_mode="compact",
        )
        self.assertEqual(len(bv["checks"]), 2)
        self.assertTrue(bv["checks"][1]["ok"])
        self.assertIn("warnings", bv["checks"][1]["summary"])

    def test_silent_exec_helpers_and_patch(self):
        import os
        self.assertTrue(is_classic_powershell(r"C:\WINDOWS\System32\WindowsPowerShell\v1.0\powershell.exe"))
        self.assertFalse(is_classic_powershell(r"C:\Program Files\PowerShell\7\pwsh.exe"))
        self.assertFalse(is_classic_powershell(None))

        argv = build_hidden_powershell_argv("powershell.exe", "Write-Output 'ok'")
        self.assertEqual(argv[:4], ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"])
        self.assertNotIn("-WindowStyle", argv)
        self.assertNotIn("--join-shell", argv[4])

        launcher = build_launcher_argv("GeminiBridge-test", argv, executable="pythonw.exe")
        self.assertEqual(launcher[:2], ["pythonw.exe", "-I"])
        self.assertTrue(launcher[2].endswith("silent_exec.py"))
        self.assertEqual(launcher[3:5], ["--run-in-job", "GeminiBridge-test"])
        self.assertEqual(launcher[5:], argv)

        inv = build_persistent_invocation("Write-Output 'hi'", r"D:\GIT\gb-xqm", "tok123")
        self.assertTrue(inv.startswith("__gbx_run '"))
        self.assertTrue(inv.endswith("'tok123'\n"))

        out_buf = bytearray(b"hello\r\n__GBX_END_tok123:42__\r\n")
        self.assertEqual(parse_stdout_sentinel(out_buf, "tok123"), 42)
        self.assertEqual(bytes(out_buf), b"hello\r\n")

        err_buf = bytearray(b"warn\r\n__GBX_ERR_tok123__\r\n")
        self.assertTrue(strip_stderr_sentinel(err_buf, "tok123"))
        self.assertEqual(bytes(err_buf), b"warn\r\n")

        set_persistent_override(False)
        self.assertFalse(pool_status()["enabled"])
        set_persistent_override(True)
        self.assertTrue(pool_status()["enabled"])
        self.assertEqual(reset_pool(), 0)
        set_persistent_override(None)

        if os.name == "nt":
            si = hidden_startupinfo()
            self.assertIsNotNone(si)
            self.assertEqual(si.wShowWindow, 0)
            self.assertTrue(install_silent_command_patch())
            self.assertTrue(install_silent_command_patch())
            self.assertTrue(uninstall_silent_command_patch())

    def test_unity_compile_finished_helper(self):
        self.assertTrue(_is_compile_finished(0, {"compiling": False}))
        self.assertFalse(_is_compile_finished(0, {"compiling": True}))
        self.assertTrue(_is_compile_finished(0, {"status": "completed"}))
        self.assertFalse(_is_compile_finished(0, {"status": "compiling", "message": "previous errors"}))
        self.assertFalse(_is_compile_finished(1, {"compiling": False}))
        self.assertFalse(_is_compile_finished(0, "Compiling scripts; 0 errors so far"))
        self.assertTrue(_is_compile_finished(0, "Script compilation completed"))

    def test_gb_core_profile_and_ignores(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "package.json").write_text("{}", encoding="utf-8")
            (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
            (root / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
            (root / "go.mod").write_text("module example.com/x\n", encoding="utf-8")
            profiles = detect_project_profile(root)
            self.assertEqual(profiles, {"git", "node", "python", "rust", "go"})
            globs = ignore_globs_for_profile(profiles)
            self.assertIn("!dist/**", globs)
            self.assertIn("!.next/**", globs)
            self.assertIn("!.venv/**", globs)
            self.assertIn("!target/**", globs)
            self.assertIn("!vendor/**", globs)

    def test_gb_core_outline_langs_and_integration(self):
        py_syms = extract_generic_symbols(".py", [
            "class Greeter:",
            "    async def hello(self, name):",
            "        return name",
        ])
        self.assertEqual([(s["kind"], s["name"]) for s in py_syms], [("class", "Greeter"), ("def", "hello")])

        ts_syms = extract_generic_symbols(".ts", [
            "export interface User { id: string }",
            "export type Role = 'admin' | 'user'",
            "export const formatUser = (u: User) => u.id",
            "export function greet(u: User) {}",
        ])
        self.assertEqual(
            [(s["kind"], s["name"]) for s in ts_syms],
            [("interface", "User"), ("type", "Role"), ("function", "formatUser"), ("function", "greet")],
        )

        go_syms = extract_generic_symbols(".go", [
            "package main",
            "type Server struct{}",
            "func (s *Server) Start() error { return nil }",
            "func main() {}",
        ])
        self.assertEqual(
            [(s["kind"], s["name"]) for s in go_syms],
            [("package", "main"), ("type", "Server"), ("method", "Start"), ("func", "main")],
        )

        rs_syms = extract_generic_symbols(".rs", [
            "pub struct Engine {}",
            "pub trait Runner {}",
            "impl Runner for Engine {",
            "    pub async fn run(&self) {}",
        ])
        self.assertEqual(
            [(s["kind"], s["name"]) for s in rs_syms],
            [("struct", "Engine"), ("trait", "Runner"), ("impl", "Runner for Engine"), ("fn", "run")],
        )

        py_file = self.root / "sample.py"
        py_file.write_text("class Demo:\n    def ping(self):\n        pass\n", encoding="utf-8")
        out = code_outline_impl(self.projects, path="sample.py")
        self.assertEqual(out["symbol_count"], 2)
        self.assertEqual(out["symbols"][0]["name"], "Demo")

    def test_persistent_pool_idle_ttl_and_transport_error(self):
        from gb_xqm.silent_exec import _PersistentPool

        class _FakeWorker:
            def __init__(self, last_used: float):
                self.last_used = last_used
                self.closed = False

            def is_alive(self) -> bool:
                return not self.closed

            def close(self) -> None:
                self.closed = True

        pool = _PersistentPool(idle_ttl_seconds=10.0)
        old_w = _FakeWorker(last_used=100.0)
        new_w = _FakeWorker(last_used=108.0)
        pool._idle = [old_w, new_w]
        pruned = pool._prune_expired(now=112.0)
        self.assertEqual(pruned, 1)
        self.assertTrue(old_w.closed)
        self.assertFalse(new_w.closed)
        self.assertEqual(pool._idle, [new_w])

        self.assertTrue(is_transport_error(BrokenPipeError("pipe")))
        self.assertTrue(is_transport_error(RuntimeError("MCP server 'x' closed stdout.")))
        self.assertFalse(is_transport_error(ValueError("bad args")))

    def test_autoprefill_ui_hook_and_send_inference(self):
        import os
        from gb_xqm.autoprefill_ui import (
            _infer_send_transition,
            autoprefill_status,
            install_autoprefill_patch,
            set_autoprefill_override,
            uninstall_autoprefill_patch,
        )

        # Sending a message with text longer than just the tag triggers True.
        self.assertFalse(_infer_send_transition("/app/abc", "@Gemini Bridge 帮我测一下", True))
        self.assertTrue(_infer_send_transition("/app/abc", "", False))

        # Clearing just the prefilled tag does NOT count as a send.
        self.assertFalse(_infer_send_transition("/app/def", "@Gemini Bridge", True))
        self.assertFalse(_infer_send_transition("/app/def", "", False))

        set_autoprefill_override(False)
        self.assertFalse(autoprefill_status()["enabled"])
        set_autoprefill_override(True)
        self.assertTrue(autoprefill_status()["enabled"])
        set_autoprefill_override(None)

        if os.name == "nt":
            self.assertTrue(install_autoprefill_patch())
            self.assertTrue(install_autoprefill_patch())
            self.assertTrue(uninstall_autoprefill_patch())



    def test_native_island_autoprefill_poll_and_db_lookup(self):
        import re
        import sqlite3
        import tempfile
        import types
        from pathlib import Path
        from unittest.mock import patch
        import gb_xqm.autoprefill_ui as ap

        class FakeIsland:
            def __init__(self, path, *, native_island=True, toolbar=None, demo=False, enabled=True, hwnd=123):
                self.path = path
                self.native_island = native_island
                self.toolbar = toolbar
                self.demo = demo
                self.enabled = enabled
                self.layout_target = (hwnd, 1, 1.0)

        self.assertTrue(ap._should_poll_island(FakeIsland(Path("."), native_island=True, toolbar=object())))
        self.assertTrue(ap._should_poll_island(FakeIsland(Path("."), native_island=False, toolbar=None)))
        self.assertFalse(ap._should_poll_island(FakeIsland(Path("."), native_island=False, toolbar=types.SimpleNamespace(failed=False))))
        self.assertFalse(ap._should_poll_island(FakeIsland(Path("."), native_island=True, demo=True)))

        with tempfile.TemporaryDirectory() as td:
            db_dir = Path(td)
            db_path = db_dir / "control.sqlite3"
            import contextlib
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "CREATE TABLE chat_sessions(cid TEXT NOT NULL, chat_path TEXT NOT NULL, token TEXT NOT NULL UNIQUE)"
                )
                conn.execute(
                    "INSERT INTO chat_sessions(cid, chat_path, token) VALUES ('c1', '/app/islandtest1', 'tok_dummy')"
                )
                conn.commit()
            ap._DB_CHECKED_AT.clear()
            self.assertTrue(ap._db_has_bound_chat(db_dir, "/app/islandtest1"))
            self.assertFalse(ap._db_has_bound_chat(db_dir, "/app/notbound"))

            calls = []

            class FakeEditor:
                def __init__(self, hwnd):
                    self.hwnd = hwnd
                def blank(self):
                    return True
                def read(self):
                    return "接着提问\n"

            fake_dc = types.SimpleNamespace(
                _lock=__import__('threading').Lock(),
                _Editor=FakeEditor,
                connector_state=lambda hwnd, name: {"available": True, "active": False, "sent": False, "chatPath": "/app/islandtest1"},
                set_connector=lambda hwnd, name, active: (calls.append((hwnd, name, active)) or {"active": True}),
            )
            island = FakeIsland(db_dir / "island.json", native_island=True, hwnd=777)
            ap._DB_CHECKED_AT.clear()
            ap._LAST_PREFILL_AT.clear()
            ap._POLICY.unbind_chat("/app/islandtest1")
            with patch.object(ap, "_save_bound_store_locked", lambda: None):
                ok = ap._poll_island_once(island, fake_dc, re.compile(r"/app/[a-z0-9]+"))
            self.assertTrue(ok)
            self.assertEqual(calls, [(777, "Gemini Bridge", True)])
            ap._POLICY.unbind_chat("/app/islandtest1")
            ap._PERSISTED_PATHS.discard("/app/islandtest1")


if __name__ == "__main__":
    unittest.main()
