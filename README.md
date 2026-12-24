# gb-xqm

面向 **Gemini Bridge** 的零侵入外部插件套件（基于官方 `entry_points(group="gemini_bridge.plugins")` 机制），针对 Unity 6 + SVN 工作区（如 `D:\WorkSpace\ProjectXQM`）进行了深度优化，并附带 Windows 托盘菜单、额度条 HUD 与无控制台命令执行加速。

因为不修改 Gemini Bridge 上游源码，直接拉取官方更新不会产生合并冲突。

## 一键安装（同事/新机器）

前提：本机已安装 **Gemini Bridge**、**`uv`** 和 **`git`**。

### 1. 打开 PowerShell 执行一行安装

```powershell
uv pip install --python "$env:LOCALAPPDATA\GeminiBridge\install\venv\Scripts\python.exe" "git+https://github.com/Binaryinject/gb-core.git" "git+https://github.com/Binaryinject/gb-tunnel.git" "git+https://github.com/Binaryinject/gb-xqm.git"
```

> 三个仓库均为公开仓库，无需 GitHub Token。由于 `gb-core` 和 `gb-tunnel` 尚未发布到 PyPI，安装时请把三个仓库地址一起传入。

### 2. 更新到最新版本

```powershell
uv pip install --upgrade --python "$env:LOCALAPPDATA\GeminiBridge\install\venv\Scripts\python.exe" "git+https://github.com/Binaryinject/gb-core.git" "git+https://github.com/Binaryinject/gb-tunnel.git" "git+https://github.com/Binaryinject/gb-xqm.git"
```

### 3. 重启 Gemini Bridge 生效

- 首次安装后：手动退出并重新启动 Gemini Bridge。
- 后续更新后：可直接右键系统托盘图标，点击 **「重启 Gemini Bridge」**。
- 启动后打开 Gemini Bridge 设置 →「已安装可选插件」，即可看到并配置 `gb-xqm` 提供的两个插件卡片。

### 本地源码开发安装（可编辑模式）

```powershell
uv pip install --python "$env:LOCALAPPDATA\GeminiBridge\install\venv\Scripts\python.exe" --no-deps -e D:\GIT\gb-core -e D:\GIT\gb-tunnel -e D:\GIT\gb-xqm
```

## 注册的插件入口

### 1. `gb-xqm`（只读套件，`risk="normal"`，`permission_key="xqm_read"`）

- `unity_search`：基于多线程 `ripgrep`（`rg`）的高速搜索，自动跳过 `.svn/`、`tmp/`、`output/`、`Library/`、`Temp/`、`obj/`、`Logs/`、`UserSettings/`、`Bundles/`、`HotUpdateBaselines/`、`RuntimeLightbakerCache/`、`node_modules/`、二进制文件与默认 `*.meta`。
- `unity_guid_lookup`：Unity GUID 与资源路径双向反查，支持查找 `*.prefab`、`*.unity`、`*.mat`、`*.asset`、`*.controller`、`*.anim`、`*.meta` 引用。
- `svn_read`：只读 SVN 查询（`status`、`diff`、`log`、`info`、`blame`），使用 `--non-interactive` 与 UTF-8 `--xml` 解析。
- `code_outline`：快速带行号代码大纲，支持 `.cs`、`.asmdef`、`.asmref`、`.shader`、`.hlsl`、`.cginc`、`.compute`、`.json`、`.md`，并通过 `gb-core` 支持 `.py`、`.js`、`.jsx`、`.ts`、`.tsx`、`.go`、`.rs`。
- `batch_read_ranges`：单次调用批量读取多个 `path:start-end` 行段。
- `project_index`：调用项目内的 `.agents/workflows/index.py ... --json`。
- `project_lint`：快速规则检查（`System.Linq` 与 ZLinq、缺失/孤立 `.meta`、可疑 `targetTexture` 赋值、非法 UTF-8）。
- `xqm_env_status`：查看 `.mcp.json` 服务、`.agents/skills` 数量、CLI 路径及可选 `SetupAiEnv.ps1 -Json` 探测。
- `xqm_skill`：列出或读取 `.agents/skills/` 下的 `SKILL.md` 与辅助文件。
- `xqm_graph_call`：通过常驻 stdio MCP 会话代理只读调用 `.mcp.json` 中的 `codebase-memory-mcp`。
- `xqm_luban_read`：只读代理调用 `.mcp.json` 中的 `luban`（`list_tables`、`describe`、`get_schema`、`search_docs`、`validate`）。
- `xqm_openspec`：只读封装 `openspec`（`list`、`show`、`status`、`validate`）。

### 2. `gb-xqm-exec`（写入/执行套件，`risk="high"`，`permission_key="xqm_exec"`）

- `unity_compile`：触发 `unity command script recompile` 并渐进式轮询 `script recompile_status`，返回精简结构化错误。
- `unity_test`：运行 `unity command test run --mode EditMode ...`，返回精简失败摘要。
- `xqm_luban_generate`：代理调用 `luban` MCP 的 `generate` 工具。
- `svn_commit_safe`：通过 UTF-8 临时文件提交中文日志（`--non-interactive --encoding UTF-8 --file`），提交后自动回读 `svn log --xml` 校验中文完整性。

## 附加增强（零侵入钩子与托盘）

- **无控制台极速命令执行（`silent_exec.py`）**：接管经典 Windows PowerShell 5.1，使用 `CREATE_SUSPENDED` + Job Object 与常驻预热会话池（含 600 秒空闲 TTL 自动回收），大幅降低命令冷启动延迟并消除前端控制台闪窗。
- **系统托盘（`tray.py`）**：集成额度显示、隧道启停、窗口监听控制、常驻 PowerShell 会话管理，以及 **「重启 Gemini Bridge」** 一键重启菜单项。
- **依赖拆分**：通用底层已抽离至 [gb-core](https://github.com/Binaryinject/gb-core)，隧道启停与窗口监听已抽离至 [gb-tunnel](https://github.com/Binaryinject/gb-tunnel)。

## 常用环境变量

- `GB_XQM_RG_BIN` / `GEMINI_RG_BIN`：覆盖 `rg.exe` 路径。
- `GB_XQM_SVN_BIN`：覆盖 `svn.exe` 路径。
- `GB_XQM_UNITY_BIN`：覆盖 `unity.exe` 路径。
- `GB_XQM_PYTHON_BIN`：覆盖 `project_index` 使用的 `python.exe` 路径。
- `GB_XQM_SILENT_EXEC=0`：禁用 `silent_exec` 接管钩子。
- `GB_XQM_PERSISTENT_PS=0`：禁用常驻 PowerShell 会话池（回退到单次隐藏进程）。
- `GB_XQM_DISABLE_TRAY=1`：禁用 `gb-xqm` 系统托盘图标。

## 测试

```powershell
& "$env:LOCALAPPDATA\GeminiBridge\install\venv\Scripts\python.exe" -I tests\test_gb_xqm.py -v
```
