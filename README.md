# gb-xqm

Zero-patch external plugin package for **Gemini Bridge** (`entry_points(group="gemini_bridge.plugins")`), tailored for Unity 6 + SVN workspaces such as `D:\WorkSpace\ProjectXQM`.

Because it uses Gemini Bridge's official plugin API instead of modifying upstream source code, pulling GitHub updates to Gemini Bridge never causes merge conflicts. If a Gemini Bridge upgrade recreates its Python venv, reinstall with one command:

```powershell
uv pip install --python "$env:LOCALAPPDATA\GeminiBridge\install\venv\Scripts\python.exe" -e D:\GIT\gb-xqm
```

## Entry Points

### 1. `gb-xqm` (Read-only, `risk="normal"`, `permission_key="xqm_read"`)
Uses the existing `read` permission scoped to the selected project checkout:

- `unity_search`: Multi-threaded `ripgrep` (`rg`) file/text search skipping `.svn/`, `tmp/`, `output/`, `**/Library/`, `**/Temp/`, `**/obj/`, `**/Logs/`, `**/UserSettings/`, `**/Bundles/`, `**/HotUpdateBaselines/`, `**/RuntimeLightbakerCache/`, `**/node_modules/`, binary extensions, and (by default) `*.meta`. Pushes extension globs (`*.cs`, `*.{cs,shader}`) via `--type-add` / `-t` so ignore rules stay intact.
- `unity_guid_lookup`: Bidirectional Unity GUID ↔ asset path and reference finder (`*.prefab`, `*.unity`, `*.mat`, `*.asset`, `*.controller`, `*.anim`, `*.meta`).
- `svn_read`: Read-only SVN commands (`status`, `diff`, `log`, `info`, `blame`) with `--non-interactive` and UTF-8 `--xml` decoding.
- `code_outline`: Fast line-numbered outline for `.cs`, `.asmdef`, `.shader`, `.hlsl`, `.json`, `.md`.
- `batch_read_ranges`: Read multiple `path:start-end` line slices in a single MCP call.
- `project_index`: Wraps `.agents/workflows/index.py ... --json` when present in the checkout.
- `project_lint`: Fast rule checks on specified paths (`System.Linq` vs ZLinq, missing/orphan `.meta`, suspicious `targetTexture` assignments, invalid UTF-8).
- `xqm_env_status`: Reports `.mcp.json` servers, `.agents/skills` count, detected CLIs, and optional `SetupAiEnv.ps1 -Json` probe.
- `xqm_skill`: Lists all `.agents/skills/` entries or reads any skill's `SKILL.md` / helper file.
- `xqm_graph_call`: Proxies read-only calls to `codebase-memory-mcp` from `.mcp.json` over a persistent stdio MCP session.
- `xqm_luban_read`: Proxies read-only calls (`list_tables`, `describe`, `get_schema`, `search_docs`, `validate`) to `luban` from `.mcp.json`.
- `xqm_openspec`: Read-only wrapper for `openspec` (`list`, `show`, `status`, `validate`).

### 2. `gb-xqm-exec` (Write / Exec, `risk="high"`, `permission_key="xqm_exec"`)
- `unity_compile` (`command` scope, prefix `unity command`): Triggers `unity command script recompile` and polls `script recompile_status`, returning compact structured errors.
- `unity_test` (`command` scope, prefix `unity command`): Runs `unity command test run --mode EditMode ...`, returning compact failure summaries.
- `xqm_luban_generate` (`plugin:xqm_exec` scope): Proxies `luban` MCP `generate` tool.
- `svn_commit_safe` (`plugin:xqm_exec` scope — requires explicit opt-in in Bridge UI): Writes commit message to a UTF-8 file, commits with `--non-interactive --encoding UTF-8 --file`, and reads back `svn log --xml -r <rev>` to verify UTF-8 message integrity.

## Environment Overrides

- `GB_XQM_RG_BIN` / `GEMINI_RG_BIN`: Override path to `rg.exe`.
- `GB_XQM_SVN_BIN`: Override path to `svn.exe`.
- `GB_XQM_UNITY_BIN`: Override path to `unity.exe`.
- `GB_XQM_PYTHON_BIN`: Override path to `python.exe` for `project_index`.
