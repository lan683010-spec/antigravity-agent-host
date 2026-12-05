# Agent Host (`agent-host`) for Antigravity

**Agent Host** 是面向反重力 **Antigravity** 的多 Agent 协同插件，灵感来自 `BytePioneer-AI/codex-host` 与 `zetbrush/multiagents`。它让主控统一调度外部 CLI 编程助手，并通过可视化控制台查看指令、运行过程、代码变更和最终结果。

支持 **OpenAI Codex CLI**、**Cursor CLI**、**Claude Code**、**Kimi Code CLI**、**Gemini CLI**，也支持通过本地 `custom_agents.json` 或 `register_custom_agent` MCP 工具注册自定义 CLI 扩展。内置 `mock` 适配器可用于离线流程验证。

## 核心功能

- **🛡️ 主控难易评估、复杂任务审批单与「审批即授权」**：交付复杂任务时，由主 Agent 先评估难易度并拟定分工方案（0 Codex 规划额度），自动暂停在 `awaiting_approval` 发送清晰的**「任务分工审批单」**；支持对话直接修改分工，批准由用户在面板确认；可在右侧精简栏下拉调整每步 Agent / 沙箱权限 / 勾选跳过后一键批准（简单单步任务自动判断直跑，侧栏支持切换 `复杂先审 / 全部先审 / 免审批`）。主 Agent 原则上可参与所有任务，经用户审批授权后 `PreToolUse` 硬门禁仅在该步骤执行期间放行工作区读写与必要验证命令，完成回传后自动恢复严格锁定。
- **📌 右侧栏贴边精简模式 & 实时额度监控**：Sidecar 辅助侧栏（紧贴对话框右侧并排常驻）默认以精简贴边版呈现，置顶常驻 **「🤖 启用 Host Autopilot 模式」** 开关与审批策略选择，并直接读取本机 Codex `rate_limits` 展示 **5 小时窗口 / 7 天周窗口真实剩余百分比与精确重置倒计时**，同时汇总 Gemini CLI、Gemini 应用端、Kimi（含近期会话 Token）与 Cursor 状态；一键可展开/收起完整控制台。
- **🤖 默认自动规划与灵活分级分工（Host Autopilot，省 Token）**：默认优先进入自动规划模式（遵循开关状态）。只需下达一次高层目标（或在侧栏面板零主控 Token 直接启动），Host 本地后台引擎自动执行完整流水线：**Codex 负责结构化任务大纲规划、🔬 深度研究（`deep_research`）与 🔥 最难核心编程（`coding_hard`） → 常规编程灵活分配给反重力 Gemini / Gemini 应用端（Task 远程电脑模式·后台交接不弹窗） / Kimi / Cursor（及已注册自定义 Agent，默认不含 Claude） → 🌐 网页搜索交给 Gemini 应用端（未安装时自动回退本地 Gemini CLI），🔎 资料调研与 📝 文本整理交给 Gemini**。
- **✨ Gemini 应用端（Task 远程沙箱）后台静默交接**：常规编程池支持分配适合云端远程电脑独立编程与验证的步骤给 `gemini_app`；检测到 Gemini 桌面端时，`web_search` 默认通过应用端完成联网搜索交接（`research` 也可按路由交给应用端完成 Deep Research）。执行时仅在后台生成交接指令文件并显示交接卡片（**绝不自动弹出应用窗口**），卡片按 联网搜索/资料调研 与 Task 远程编程/代码审查 展示对应文案；复制执行验证后回传结果即可自动续跑后续步骤，也可一键改用备用 Agent 执行。
- **⏳ Agent 额度为 0 实时倒计时与“继续等待自动续跑 / 切换 Agent”**：当任意 Agent 触发额度为 0 / `usage limit` 时，自动解析 CLI 返回的恢复时间（如 Codex 的 `try again at Dec 5th, 2026 12:11 AM`、相对时长或 ISO 时间），在面板**右上角每秒实时刷新恢复倒计时**，并暂停流水线弹出明确决策卡片：
  - 选择 **「⏳ 继续等待」**：后台进入零轮询 Token 守望模式，到达恢复时间后自动从暂停步骤唤醒并续跑全部后续步骤，直至任务彻底完成或中间出现需要人工决策的问题；
  - 选择 **「🔀 切换 Agent」**：立刻切换至指定备用 Agent（如 Gemini / Kimi / Cursor）继续完成当前任务。
- **🔔 零 Token 后台守望与原生唤醒（`agentctl wait`）**：后台任务与自动规划流水线支持通过 `python -m agentctl wait <id>`（等待额度恢复时支持 `--timeout 0`）静默守望，在完成、待审批或需要额度决策时自动退出唤醒 Antigravity 主控，等待期间消耗 0 轮询 Token。
- **Windows Codex Desktop 与自定义流式 Agent 兼容**：自动发现 Windows 下 Codex Desktop 内置 `codex.exe` 并兼容新版 Codex CLI 参数；增强自定义 CLI 适配器对 Claude/CodeBuddy 风格 `stream-json` 正文与报错事件的解析。
- **简体中文自然语言翻译与解读**：为主控指令、实时运行流和最终结果提供通俗中文说明，同时保留原始命令、事件与回复以便核对。当前使用离线规则解释常见命令和事件，并优先提取 Agent 按要求生成的中文回复；无法可靠翻译的内容会明确提示并保留原文。
- **按 Agent 分组的任务列表**：左侧按 Agent 展示任务，支持折叠与展开，便于切换和查看多个助手的进展。
- **任务删除与陈旧任务清理**：支持永久删除单个任务，以及按 Agent 或全局批量清理已结束的任务；批量清理保留运行中的任务。
- **Git Diff 审查**：查看任务捕获的 `diff.patch`，结合工作目录、Git worktree、沙箱设置和实际 CLI 命令审查代码变更。
- **多轮 Resume**：向已有任务追加指令或审查反馈，延续同一个 Agent 会话；需要适配器支持恢复且任务已记录 `session_id`。
- **实时可视化与调度**：通过 Sidecar 侧栏或 MCP App 查看执行事件，支持健康检查、任务派发、状态检查与停止任务。

## 安装

准备好 Git、Python（建议 3.11 或更新版本）和 Node.js，确保 `python`、`node` 可从命令行调用。按需安装并登录要使用的 Agent CLI；Antigravity 环境需支持插件及 Sidecar 运行时。

将仓库克隆到 `~/.gemini/config/plugins/agent-host` 即可由 Antigravity 自动加载。私有仓库需要使用具有访问权限的 GitHub 账号。

**Windows PowerShell：**

```powershell
git clone https://github.com/lan683010-spec/antigravity-agent-host.git "$HOME/.gemini/config/plugins/agent-host"
```

**macOS / Linux：**

```bash
git clone https://github.com/lan683010-spec/antigravity-agent-host.git ~/.gemini/config/plugins/agent-host
```

若 Antigravity 已在运行且尚未发现插件，可重启后加载。插件通过 `plugin.json`、`mcp_config.json` 和 `sidecars/agent_host_board/sidecar.json` 提供元数据、MCP 服务与侧栏入口。

## 快速使用

1. 在 Antigravity 中要求主控打开 Agent Host 控制台并检查各 Agent 的健康状态。
2. 指定目标 Agent、工作目录和任务要求，派发任务；在控制台查看主控命令与实时运行流。
3. 查看最终结果与 Git Diff，通过 Resume 继续追问，或清理已结束的任务。

控制台入口：`sidecar://agent-host/agent_host_board/`；MCP App 入口：`ui://agent-host/app.html`。

也可在插件目录运行 CLI 查看帮助或检查环境：

```text
python -m agentctl --help
python -m agentctl doctor
```

## 项目结构与本地数据

```text
agentctl/                    CLI、Agent 适配器与任务运行核心
assets/                      插件图标
bin/                         MCP 服务与嵌入式界面
rules/                       主控协同规则
sidecars/agent_host_board/   Sidecar 服务与可视化控制台
skills/agent-host/           Antigravity 协同技能说明
```

`.agent-runs/` 保存本地运行数据，`runs_roots.json` 记录本机任务目录索引，`custom_agents.json`、`routing.json`、`host_settings.json`、`quota_state.json` 保存本机扩展、开关与额度倒计时状态。这些内容以及 Python 缓存、字节码、日志和操作系统元数据均由 `.gitignore` 排除，不上传到 GitHub。自定义 Agent 配置需要在安装机器上单独注册。
