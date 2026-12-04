# Agent Host 原生 Autopilot 门禁

更新日期：2026-12-05。工程保持现有原生插件布局。

| 路径 | 用途 |
| --- | --- |
| `hooks.json` | 根目录原生 Hook 注册，匹配全部 `PreToolUse`，注册 `SessionStart` |
| `hooks/autopilot_gate.py` | 纯标准库门禁，每次读取本插件 `host_settings.json` |
| `tests/test_autopilot_gate.py` | Windows `cmd /c` 集成测试、注入/路径逃逸测试、antigravity 交接授权测试、模块导入检查 |
| `tests/test_web_search_and_handoff.py` | 真实 Gemini 桌面端检测、`web_search` 路由、交接回传/降级与 antigravity 端到端测试 |
| `rules/AGENTS.md` | 主 Agent 硬门禁规则 |
| `skills/agent-host/SKILL.md` | Host 委派与守望工作流说明 |

执行验证：`python -B -m unittest discover -s tests -p "test_*.py" -v`。测试创建隔离的临时插件副本、临时 runs root 与 `runs_roots.json` 索引（`AGENT_HOST_GATE_RUNS_ROOTS` / `AGENTCTL_RUNS_DIR` / `AGENTCTL_RUNS_ROOTS_FILE`），结束后清理；不运行待检查的项目命令，不修改真实设置，不控制已有工作流或求解器。

## 生效与边界

- 命令为 `python -B -S hooks/autopilot_gate.py`：`-B` 禁止字节码缓存，`-S` 跳过 site 初始化以减少启动开销和额外导入。输出符合原生 camelCase JSON 协议。
- 新增 `hooks.json` 需 Antigravity 重新发现并注册。所附原生文档没有承诺向现有会话热加载新增 Hook，不能认定当前会话已经生效。应在允许的时机重载 Antigravity 插件配置/应用并新建会话验证；本次不执行重载，避免干扰现有工作流。`SessionStart` 按原生生命周期在新会话注入一次。
- 注册后，Autopilot 开关每次调用实时读取；仅布尔值 `false` 关闭门禁。文件缺失、损坏或类型异常均保守开启。
- 文件例外仅支持已知单目标工具模式，目标必须位于宿主提供的 artifact 目录内；阻止越界、额外目标、原始补丁、Windows 设备路径及已存在的链接逃逸。
- 工作流处于 `antigravity` 交接时，另允许其 `cwd` 内轻量单文件写入；不得修改插件、`host_settings.json` / `workflow.json`、已注册运行目录或越界目标。
- 终端只放行 `run_command` 的 `python -m agentctl wait <id> [--timeout <非负秒数>]`，允许前导 `Set-Location` / `cd` 到实际插件目录。禁用其他 agentctl 子命令，防止自行执行 `settings set --autopilot off`。禁止环境覆盖及 shell 注入语法。
- 未知工具默认拒绝；新只读工具需要审查后显式加入白名单。MCP 和 Host 控制工具按需求放行；本门禁不是 MCP 服务内部权限控制或操作系统沙箱。它约束已加载该插件的 Antigravity 主 Agent，不拦截 Host 子工作进程。
- 不添加宣称“当前会话门禁已加载”的 UI 标记，因为侧边栏没有原生 Hook 注册确认信号。
- `.agent-runs/` 为既有运行数据，包含历史提示和日志中的旧路径；保持原样，不改写运行记录。维护中的规则与技能旧路径已修复。
- 本任务未保留测试临时目录，未移动或删除既有工程/缓存。机器负载与进程调度会影响端到端延迟，测试打印中位数与最大值。

## 验证记录

- 19 项自动化测试全部通过（13 项门禁 + 6 项联网搜索/交接端到端）；最终一轮 130 次统计的真实 Hook 调用，中位数 61.70ms，最大 96.61ms（受机器负载影响）；另有无 `PLUGIN_ROOT` 的脚本定位测试。20 个 `agentctl` 模块全部通过语法和导入检查。
- Antigravity 2.0 的 `run_command` 元数据 `toolSummary` / `NotificationTimeoutSeconds` 已加入守望命令参数白名单；真实 `cmd /c` 放行测试覆盖。
- 真实检测到 `C:\Users\a\AppData\Local\Google\Gemini\Gemini.exe`；`_resolve_step_agent("web_search", "normal", "gemini", load_role_routing(), {})` 返回 `"gemini_app"`。`web_search` 交接、`complete_external_handoff_async` 续跑至 `completed`、`fallback_external_handoff_async` 切换备用 Agent 均有端到端测试。
- `antigravity` 交接测试验证：工作流 `cwd` 内轻量写入放行；越界写入、`host_settings.json` / `workflow.json` 修改、非 `wait` 终端命令与 `invoke_subagent(TypeName="self")` 拦截；无活跃交接时恢复全量拦截；`search_web`、浏览器/图像/研究子 Agent 与带 `toolSummary` 的守望命令放行。
- 最终一轮最大值为 96.61ms；但不同负载下曾观测到 122.95ms / 200.74ms，因此仍不能承诺含 Windows/Python 进程启动的每次调用均严格低于 100ms。使用纯标准库、`-B -S` 并去除 pathlib 导入降低开销；不以放松检查换取速度。
- 真实 `host_settings.json` 未修改，保留 `autopilot_enabled=true`、`quota_policy=wait`。
- 通用 workspace hygiene 审计报告 5 个缺少目录错误、17 个根目录布局警告，均为其 `D:\work` 项目骨架与此原生插件布局不匹配；遵循用户指定的原生插件结构，不创建无用骨架或移动文件。
- 没有重启、停止或控制 `wf-20261204-160242-2eeaee`、其他工作流、`ansysedt` 或 `hf3d`；运行时加载验证留待用户可安全重载 Antigravity 时进行。
