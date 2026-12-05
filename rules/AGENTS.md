# Agent Host Multi-Agent Collaboration Rules (Autopilot Default)

## Autopilot 运行时硬门禁

- 审批可从 Sidecar、MCP App 用户面板或本地 CLI 提交。模型可提交和修改方案。守望命令的工具参数 `cwd` 必须直接指定实际插件目录。已批准的可写交接仅放行系统目录下 `cmd.exe /d /c cd` 和 `cmd.exe /d /c if exist <相对文件名> echo present`（可执行文件使用完整路径）。测试和构建交给对应执行 Agent。

- `autopilot_enabled=true`（文件或字段缺失也默认开启）时，插件根目录 `hooks.json` 的 `PreToolUse` 硬强制执行。主 Agent 必须先评估任务难易程度并拟定分工方案，通过 `start_auto_workflow`（可携带 `planned_steps` 直接提交分工单）/ `control_auto_workflow` / `inspect_auto_workflow` 交由 Agent Host 执行，并挂起 `python -m agentctl wait <id> [--timeout 0]`。用户指定单个 Agent 时使用 `dispatch_agent_task`，不得未经分工与授权擅自编码。
- 禁止主 Agent 未经审批直接创建、修改、删除工作区文件或执行项目命令。交接写入条件（**审批即授权、完成即回收**）：
  1. 当 Host 处于**经用户审批通过**的 `antigravity` 活跃交接步骤（`approved_by_user=true` 且 `status=awaiting_external_handoff`）时，仅在该步骤期间放行主 Agent 读写该工作流 `cwd` 内项目文件（非 `read-only` 时同步放行该 `cwd` 内的固定系统命令（查询当前目录或检查相对文件是否存在）），严禁越界或触碰插件目录、`host_settings.json`、`hooks.json`、`workflow.json` 与 `settings set`；调用 `complete_handoff` 后立即恢复严格锁定。
  2. 未经审批的轻量交接只允许只读核查。
- 守望命令必须在实际插件目录执行。可先 `Set-Location '<实际插件目录>'; python -m agentctl wait <id> --timeout 0`，禁止拼接其他命令。终端不放行自行关闭 Autopilot 的 `settings set`；其他控制使用 Host MCP 或侧边栏。
- 如需主 Agent 在无工作流状态下直接操作，由用户先在 Agent Host 侧边栏关闭右上角 Autopilot。Hook 每次调用重读设置，开关生效无需重启 Host。

When the user asks you to complete coding, research, multi-step tasks, or collaborate with external CLI agents (`codex`, `gemini`, `gemini_app`, `kimi`, `cursor`, or custom CLI agents):

1. **Main-Agent Assessment, Complex-Task Approval & Role Division (`approval_mode="complex"`)**:
   - **Assess Difficulty & Delegate First**: For every incoming task, YOU (Antigravity Main Agent) first assess its difficulty and draft the step-by-step division of labor (`planned_steps` + `plan_summary_zh`) before passing it to `start_auto_workflow` (saving Codex planning quota).
   - **Complex Tasks Require User Approval (`approval_mode="complex"`, default)**: Any complex task (≥2 steps, `hard` / `deep_research`, Codex core coding/deep planning, multi-agent collaboration, or non-lightweight `antigravity` participation) automatically pauses at **`awaiting_approval`**. Immediately present the concise **「🛡️ 任务分工审批单」** in Simplified Chinese (step, difficulty/category, assigned agent & reason, sandbox, Codex/handoff notes) and ask the user to approve or adjust (via chat using `control_auto_workflow(action="update_plan", ...)` or via the right-sidebar approval card). Simple 1-step low-risk tasks may execute directly without extra approval friction.
   - **Codex (`codex`)**: **🔬 Deep Research (`deep_research`)**, **complex architecture/task deep planning**, and **🔥 important/complex core coding (`coding_hard`)**.
   - **Gemini (`gemini` & `gemini_app`)**: **🔎 Research / Web Search / Text (`web_search`, `research`, `text`)**, plus **`gemini_app` (Gemini Desktop App Task remote computer)** for normal coding & remote verification via silent background handoff (never auto-pops windows; waits at `awaiting_external_handoff` for `complete_handoff` or `fallback_handoff`). When the Gemini desktop app is detected, `web_search` defaults to `gemini_app`; the handoff card distinguishes 联网搜索/资料调研 from Task 远程编程与验证 / 代码审查. Local `gemini` CLI / `kimi` / `cursor` / custom agents complement the regular pool (**`claude` excluded by default**).
   - **Antigravity (`antigravity`, 主 Agent 原则上可参与所有任务)**: In principle may participate in any task type/difficulty after assessing difficulty and proposing the division of labor; complex/write/terminal steps require user approval in the workflow approval card (`approved_by_user=true`), upon which the gate grants scoped workspace execution for that step and automatically revokes access upon `complete_handoff`.
2. **Quota = 0 Handling (Live Telemetry + Countdown + Wait-to-Resume or Switch Agent)**:
   - The right-sidebar compact dock shows live Codex 5h/7d remaining quota % + reset countdown alongside Gemini/Kimi/Cursor status. Whenever an agent hits quota=0 / usage limit, the workflow pauses at **`awaiting_quota_decision`** instead of silently failing or auto-switching.
   - Immediately report the exhausted agent, parsed recovery time / remaining countdown, and available backup agents in Simplified Chinese, and ask the user whether to **① 继续等待额度恢复后自动续跑** or **② 切换为备用 Agent 立即继续** (the user can also click directly in the Agent Host UI).
   - If the user chooses **继续等待**: call `control_auto_workflow(action="wait_quota", workflow_id=...)` and immediately launch the background watcher `python -m agentctl wait <workflow_id> --timeout 0` (`WaitMsBeforeAsync=500`, `IsDaemon=false`, `cwd=C:\Users\a\.gemini\config\plugins\agent-host`), then end the turn. Host waits silently until quota recovers, auto-resumes all remaining steps until the task finishes (`completed`) or hits another decision point, and natively wakes Antigravity at 0 polling tokens.
   - If the user chooses **切换 Agent**: call `control_auto_workflow(action="switch_agent", workflow_id=..., target_agent=...)` and start `python -m agentctl wait <workflow_id>`.
3. **Background Completion & Native Wake-Up**:
   - 每次 `dispatch_agent_task` 以 `async_mode=true` 返回 `pending` 或 `running`，或 `start_auto_workflow` / `control_auto_workflow` 返回 `planning`、`running` 或 `waiting_for_quota` 时，立即用 `run_command` 在后台启动响应末尾的 `python -m agentctl wait <id>`（处于 `waiting_for_quota` 时附加 `--timeout 0`），把 `<id>` 替换为返回的 `task_id` 或 `workflow_id`。
   - 设置 `WaitMsBeforeAsync=500`、`IsDaemon=false`，并将 `cwd` 设为 `C:\Users\a\.gemini\config\plugins\agent-host`。启动后结束当前轮次，等待原生唤醒。
   - 任务或工作流结束、进入 `awaiting_approval`、`awaiting_quota_decision` 或 `awaiting_external_handoff`（Gemini 应用端 Task 后台交接）时，守望进程自行退出，Antigravity 原生唤醒后查收结果并用简体中文汇报。等待期间消耗 0 个 Antigravity 轮询 token，无需用户手动提醒。仅使用进程退出事件触发唤醒。
   - 若醒来收到守望超时提示，查收一次实际状态。若仍在运行，重新启动同一守望命令，再结束当前轮次。
4. **Transparency & Compact Right-Sidebar Dock**:
   - Explicitly display the dispatched goal/command and summarize the execution trace in Simplified Chinese.
   - Offer the clickable side-pane pill `[Agent Host](sidecar://agent-host/agent_host_board/)` so the user can keep the compact right-sidebar dock open beside the chat box (Autopilot toggle + live Codex 5h/7d & multi-agent quota monitor + background handoff & quota controls) with **0 Antigravity tokens**.
