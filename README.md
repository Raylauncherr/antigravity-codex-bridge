<p align="center">
  <img src="assets/banner_mascot.jpg" alt="Antigravity Codex Bridge Mascot" width="180" />
</p>

<h1 align="center">Local Antigravity ↔ Official Codex MCP Bridge</h1>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT" /></a>
  <a href="#安全与隐私边界可逐行审计"><img src="https://img.shields.io/badge/Dependencies-Zero%20(Stdlib%20Only)-2ea44f" alt="Dependencies: Zero" /></a>
  <a href="#核心亮点"><img src="https://img.shields.io/badge/Transport-Local%20Stdio%20Only-0969da" alt="Transport: Local Stdio" /></a>
  <a href="#安全与隐私边界可逐行审计"><img src="https://img.shields.io/badge/Reverse%20Proxy-None-2ea44f" alt="Proxy: None" /></a>
</p>

一个**纯本地、零第三方依赖、零反代**的 MCP（Model Context Protocol）通信桥，让 **Antigravity（Gemini）** 直接通过本机标准输入输出管道（`stdio`）调度官方 **OpenAI Codex（ChatGPT）**，并内置实时状态侧边栏与全局监控面板。

---

## 为什么需要它？—— 异构多 Agent 协作闭环

在日常工程开发中，不同模型往往各有所长：

- **Antigravity（Gemini）** 擅长自然语言需求理解、方案讨论、上下文拆解与全局验收；
- **Codex（ChatGPT）** 擅长深度代码实现、复杂定位与长程工程执行。

如果没有本地桥接，开发者只能在两个对话窗口之间反复复制粘贴需求、代码片段与报错日志——人成了两个 AI 之间的“信息搬运工”。

本项目打通了本地双向闭环，形成清晰的 **“规划 → 执行 → 验收 → 迭代”** 协作流：

```mermaid
flowchart LR
    U[开发者提出需求] --> AG[Antigravity / Gemini<br/>理解意图 · 拆解指令 · 路由会话]
    AG -->|MCP stdio 工具调用| BR[Local Codex Bridge<br/>纯本地管道 · 命名会话路由 · Git 变更审计]
    BR -->|codex app-server --stdio| CX[官方 Codex / ChatGPT<br/>在指定沙箱与工作区执行]
    CX -->|返回结果 + Token + Git Diff| AG
    AG -->|代码审查 · 校验需求| CHK{是否达标?}
    CHK -- 存在遗漏/缺陷 --> AG
    CHK -- 验收通过 --> DONE[交付给开发者]
```

这一协作模式的实际工程价值：
1. **免去人工搬运**：Antigravity 直接将结构化任务派发给 Codex，并自动接收其输出与 Git 改动摘要。
2. **分工提效与 Token 优化**：由 Antigravity 完成需求收敛与指令拆解，再交给 Codex 聚焦执行具体改动，减少在执行侧反复试错造成的无效上下文消耗。
3. **交叉复核降低出错率**：Codex 执行完成后，Antigravity 可直接审查 `changed_files` 与 `diff_stat` 甚至运行本地测试；若发现偏差，可立即在原会话中追加修正指令，形成持续完善闭环直到满足要求。

---

## 核心亮点

### 1. 极致轻量与零依赖
- **全仓库核心代码仅 ~155 KB**（含 3 张可选视觉资源约 500 KB），启动即用。
- **零第三方 Python 依赖**：后端仅使用 Python 3.11+ 标准库，无需 `pip install` 任何包。
- **原生前端无构建产物**：内置监控 UI（`ui/dashboard.html`、`ui/sidebar.html`）为纯手写原生 HTML/CSS/JS，无打包混淆代码，便于直接审计。

### 2. 安全与隐私边界（可逐行审计）
本项目在代码层面内置了可自动化验证的安全边界（见 `tests/test_bridge.py` 中的 `TestSecurityBoundaries`）：

| 安全维度 | 实现机制 | 验证方式 |
| --- | --- | --- |
| **零网络外联 / 零反代** | 桥接层不引入 `urllib`、`http`、`socket`、`requests`、`httpx`、`aiohttp` 等任何网络库；前端无 `fetch`、`XMLHttpRequest`、`WebSocket` 或外部 URL | 单元测试通过 Python `ast.parse` 与正则自动扫描拦截 |
| **纯官方直连** | 仅通过本机 `stdin/stdout` 管道拉起官方 `codex app-server --stdio`，所有模型请求均由官方客户端按官方协议直连 | 可审计 `bridge/client.py` |
| **零凭证接触** | 默认剥离环境变量中的 `OPENAI_API_KEY` / `CODEX_API_KEY`，强制复用官方 `codex login` 登录态；不读取 `auth.json`、Cookie 或系统凭据库 | 可审计 `bridge/discovery.py` 与 `bridge/client.py` |
| **本地隔离存储** | 会话映射、调用遥测与额度缓存仅存于本目录 `data/`；支持 `CODEX_BRIDGE_LOG_CONTENT=0` 禁止落盘提示词与回复摘要 | 可审计 `bridge/telemetry.py` |
| **沙箱与工作区保护** | 执行任务默认启用 `workspace-write` 沙箱且强制 `networkAccess=False`；同一 Git 仓库与同一 Thread 内置互斥锁，防止并发写入冲突 | 可审计 `bridge/client.py` |

> **严谨说明**：本桥接层本身不联网、不代理、不接触凭据，但实际的代码读写和命令执行由你本机安装的官方 `codex` 在指定 `cwd` 目录内完成（默认 `approvalPolicy="never"` 以实现自动化闭环）。建议仅将 `cwd` 指向受 Git 版本控制的项目目录，以便结合本项目的 Git 变更审计随时追踪和回滚改动。

### 3. 实用工程特性
- **多会话命名路由**：支持将中文或语义化别名（如 `工程推进`、`前端改造`、`排障`）绑定到持久化的 Codex `thread_id`，也支持一键扫描并绑定你本机已有的 Codex CLI / Desktop 历史会话。
- **同步等待 + 异步长任务无缝切换**：短任务可在 `sync_wait_sec` 内直接返回结果；耗时任务自动 handoff 返回 `job_id`，支持进度推送、轮询等待与随时取消（`codex_cancel_task`）。
- **自动 Git 变更审计**：每次 `codex_run_task` 执行前后自动快照工作区状态，精准计算本次轮次实际改动的文件列表（`changed_files`）与 `diff_stat`。
- **空闲自动释放底层进程**：默认启用 `CODEX_BRIDGE_AUTO_RELEASE=1`，任务空闲时自动释放 `codex app-server` 子进程，避免长期占用线程锁导致 Codex Desktop 无法复用同一会话。
- **内置 Antigravity MCP App 可视化面板**：
  - **全局控制台（`Codex 控制台`）**：查看官方 5 小时 / 每周滚动额度、命名会话路由表、一键扫描绑定历史会话、近 7 天调用与 Token 统计、模型用量分布与系统健康体检。
  - **右侧实时状态栏（`Codex 状态`）**：实时展示当前执行步骤、耗时、5h/周额度条及改动文件快捷入口。

---

## 内置 MCP 工具一览

| 工具名 | 用途 | 权限特性 |
| --- | --- | --- |
| `codex_list_models` | 列出本机官方 Codex 可用模型、推理强度与二进制路径 | 只读 |
| `codex_discover_threads` | 扫描本机 Codex CLI / Desktop 历史会话，便于绑定复用 | 只读 |
| `codex_manage_sessions` | 管理命名会话路由表（`list` / `bind` / `unbind`） | 本地状态 |
| `codex_ask` | 向 Codex 发起只读提问、架构评审或根因分析 | `read-only` |
| `codex_run_task` | 派发代码开发/修改任务（默认 `workspace-write`，禁联网，带 Git 审计） | 工作区读写 |
| `codex_start_task` | 后台异步启动长耗时任务，立即返回 `job_id` | 工作区读写 |
| `codex_task_status` | 查询异步任务进度或阻塞等待完成 | 只读 |
| `codex_cancel_task` | 中断正在执行的异步 Codex 任务 | 控制操作 |
| `codex_manage_threads` | 管理当前活跃 thread（`list` / `close` / `reset` 重启底层服务） | 进程管理 |
| `codex_open_monitor` | 打开全局 `Codex 控制台` MCP App UI | 只读 UI |
| `codex_open_status` | 打开右侧边栏 `Codex 状态` 实时监控 UI | 只读 UI |

---

## 环境要求与快速开始

### 前置条件
1. **Python 3.11+**（无需安装任何第三方包）
2. 本机已安装官方 **OpenAI Codex**（CLI 或 Desktop）并完成官方登录（`codex login`）
3. 支持 MCP 的客户端（如 **Antigravity**；其中 `Codex 控制台` 与 `Codex 状态` 面板基于 Antigravity MCP App UI 扩展，其他标准 MCP 客户端同样可正常调用全部核心工具）

> **平台兼容性**：Windows 支持自动探测 `WindowsApps` 安装路径、PowerShell `Get-AppxPackage`、`~/.codex/config.toml` 与 `PATH`；macOS / Linux 可通过 `PATH` 中的 `codex` 或环境变量 `CODEX_BIN` 自动定位。

### 1. 获取项目
```bash
git clone https://github.com/Raylauncherr/antigravity-codex-bridge.git
cd antigravity-codex-bridge
```
> 不会用 Git 的朋友也可以直接点击仓库右上角绿色 **Code → Download ZIP** 解压到任意不含中文空格的稳定目录。

### 2. 一键安装（推荐，30 秒搞定）
本项目内置零依赖一键安装脚本，会自动识别你的 Python 与项目路径、安全备份原有配置、写入 Antigravity 全局配置 `~/.gemini/config/mcp_config.json`，并自动执行官方 Codex 连通性自检：

- **Windows 用户**：直接双击文件夹里的 **`install.bat`**（或在终端运行 `python install.py`）
- **macOS / Linux 用户**：在终端运行 `python3 install.py`

看到自检通过提示后，**退出并重新打开 Antigravity** 即可直接使用！

> **实用可选参数**：
> - 严格隐私模式（不落盘提示词/回复摘要）：`python install.py --no-content-log`
> - 预览但不修改文件：`python install.py --dry-run`
> - 一键卸载配置：`python install.py --uninstall`

### 3. 开始使用
重启 Antigravity 后，你会看到内置的 **`Codex 控制台`** 与右侧 **`Codex 状态`** 面板，直接用自然语言跟 Antigravity 对话即可：
- 「帮我扫描一下本机 Codex 的历史会话，把主项目那个绑定为 `工程推进`」
- 「你先拆解一下这个需求，然后交给 Codex 在当前目录里实现并跑完测试，最后你再帮我审查」

<details>
<summary>其他 MCP 客户端 / 手动配置方式（点击展开）</summary>

参考 [`mcp_config.example.json`](mcp_config.example.json)，在你的 MCP 配置文件（Antigravity 为 `~/.gemini/config/mcp_config.json`）的 `mcpServers` 中加入：

```json
{
  "mcpServers": {
    "local-codex": {
      "command": "python",
      "args": [
        "/absolute/path/to/antigravity-codex-bridge/run_server.py"
      ],
      "env": {
        "CODEX_BRIDGE_LOG_CONTENT": "1"
      }
    }
  }
}
```

> **Windows 手动配置注意**：JSON 中反斜杠必须双写（例如 `"D:\\antigravity-codex-bridge\\run_server.py"`）。
>
> 手动自检与单元测试命令：
> ```bash
> python run_server.py --doctor
> python -m unittest discover -s tests -v
> ```

</details>

---

## 环境变量说明

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `CODEX_BIN` | 自动探测 | 手动指定官方 `codex` 可执行文件绝对路径 |
| `CODEX_BRIDGE_DATA_DIR` | `<repo>/data` | 自定义本地状态与遥测数据目录 |
| `CODEX_BRIDGE_LOG_CONTENT` | `1` | 设为 `0` 时，本地遥测不落盘提示词和回复预览 |
| `CODEX_BRIDGE_TELEMETRY` | `1` | 设为 `0` 时完全关闭本地 JSONL 调用历史记录 |
| `CODEX_BRIDGE_AUTO_RELEASE` | `1` | 设为 `0` 时禁用空闲自动释放底层 `app-server` 进程 |
| `CODEX_BRIDGE_SYNC_WAIT_SEC` | `120` | 同步工具默认最大等待秒数（范围 `0`–`150`） |
| `CODEX_ALLOW_API_KEY` | `0` | 默认剥离 API Key 强制走官方登录态；仅在显式需要 API Key 模式时设为 `1` |

---

## 目录结构

```text
.
├── install.py               # 零依赖一键安装/卸载脚本（自动写入 Antigravity 配置并自检）
├── install.bat              # Windows 双击一键安装入口
├── run_server.py            # 零依赖 stdio MCP 服务端入口与并发调度
├── bridge/
│   ├── client.py            # 官方 codex app-server --stdio 通信客户端与任务管理
│   ├── discovery.py         # 官方 Codex 二进制路径探测与非敏感默认配置读取
│   ├── git_audit.py         # 只读 Git 工作区变更快照与 Diff 统计
│   ├── sessions.py          # 本地持久化命名会话路由表
│   ├── telemetry.py         # 线程安全实时状态追踪与本地 JSONL 遥测
│   └── __version__.py       # 版本信息
├── ui/
│   ├── dashboard.html       # 全局监控面板（原生 HTML/CSS/JS）
│   └── sidebar.html         # 右侧实时状态栏（原生 HTML/CSS/JS）
├── assets/                  # 可选状态栏/面板视觉图标（缺失时自动降级）
├── tests/
│   └── test_bridge.py       # 单元测试与 AST/正则安全边界测试
└── mcp_config.example.json  # MCP 客户端配置示例
```

---

## 隐私与开源声明

- 本项目基于 [MIT License](LICENSE) 开源。
- 本项目为社区独立开发的本地 MCP 桥接工具，与 Google（Antigravity / Gemini）或 OpenAI（Codex / ChatGPT）无官方隶属关系。
- 运行时产生的所有本地数据均位于 `data/` 目录，已通过 `.gitignore` 默认排除，请勿将 `data/` 提交至公开代码仓库。
