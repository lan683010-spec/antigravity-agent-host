#!/usr/bin/env python3
"""Zero-dependency MCP Server + MCP App backend for Antigravity Agent Host.

Exposes tools to dispatch, resume, inspect, and stop external CLI agents
(Codex, Cursor, Claude Code, Gemini CLI, and custom JSON adapters) and serves
the interactive MCP App UI at `ui://agent-host/app.html`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

# Ensure bundled agentctl is importable
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from agentctl.adapters import get_adapter, list_adapters  # noqa: E402
from agentctl.adapters.custom import save_custom_adapter  # noqa: E402
from agentctl.core.quota import (  # noqa: E402
    clear_quota_state,
    collect_live_quotas,
    load_host_settings,
    load_quota_states,
    save_host_settings,
)
from agentctl.core.runner import AgentRunner, command_summary_zh, result_summary_zh  # noqa: E402
from agentctl.core.store import RunStore, register_runs_root  # noqa: E402
from agentctl.core.workflow import (  # noqa: E402
    WorkflowEngine,
    WorkflowStore,
    format_workflow_summary_zh,
    load_role_routing,
    save_role_routing,
)
from agentctl.models import RunRequest  # noqa: E402

APP_URI = "ui://agent-host/app.html"
APP_HTML_PATH = Path(__file__).resolve().parent / "app.html"

INLINE_UI_META = {
    "ui": {
        "resourceUri": APP_URI,
        "visibility": ["model", "app"],
    }
}

PANE_UI_META = {
    "ui": {
        "resourceUri": APP_URI,
        "visibility": ["model", "app"],
    },
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Agent Host"},
            {"type": "global", "title": "Agent Host"},
        ]
    },
}


def _default_workspace_runs_dir() -> Path:
    default_ws = Path(r"G:\antigravity workspace\.agent-runs")
    if default_ws.parent.is_dir():
        default_ws.mkdir(parents=True, exist_ok=True)
        register_runs_root(default_ws)
        return default_ws
    cwd_runs = (Path.cwd() / ".agent-runs").resolve()
    cwd_runs.mkdir(parents=True, exist_ok=True)
    register_runs_root(cwd_runs)
    return cwd_runs


def _build_snapshot(
    store: RunStore,
    *,
    selected_task_id: str | None = None,
    include_health: bool = False,
    limit: int = 25,
) -> dict[str, Any]:
    tasks = [t.to_dict() for t in store.list_tasks(limit=limit, all_workspaces=True)]
    active_id = selected_task_id or (tasks[0]["task_id"] if tasks else None)
    selected_meta: dict[str, Any] | None = None
    events: list[dict[str, Any]] = []
    diff_text = ""

    if active_id:
        try:
            selected_meta = store.load_meta(active_id).to_dict()
            events = store.read_events(active_id, limit=250)
            diff_text = store.read_diff(active_id)
        except Exception:
            selected_meta = None

    health: list[dict[str, Any]] = []
    if include_health:
        for adapter in list_adapters(include_mock=True):
            try:
                health.append(adapter.health_check().to_dict())
            except Exception as exc:
                health.append(
                    {
                        "agent": adapter.name,
                        "available": False,
                        "authenticated": False,
                        "error": str(exc),
                    }
                )

    wf_store = WorkflowStore(store)
    workflows = [w.to_dict() for w in wf_store.list_workflows(limit=15)]

    return {
        "selectedTaskId": active_id,
        "selectedTask": selected_meta,
        "events": events,
        "diff": diff_text,
        "tasks": tasks,
        "workflows": workflows,
        "routing": load_role_routing(),
        "hostSettings": load_host_settings(),
        "quotaStates": load_quota_states(),
        "liveQuotas": collect_live_quotas(),
        "geminiDesktopAvailable": _find_gemini_desktop_exe() is not None,
        "health": health,
    }


def _find_gemini_desktop_exe() -> Path | None:
    local_app = os.environ.get("LOCALAPPDATA")
    candidates = [
        Path(local_app) / "Google" / "Gemini" / "Gemini.exe" if local_app else None,
        Path.home() / "AppData" / "Local" / "Google" / "Gemini" / "Gemini.exe",
    ]
    for p in candidates:
        if p and p.is_file():
            return p
    return None


def _format_task_summary(meta: dict[str, Any], events: list[dict[str, Any]], diff: str) -> str:
    cmd_str = " ".join(meta.get("command_argv") or [])
    running = meta.get("status") in ("pending", "running")
    result_zh = (None if running else meta.get("result_summary_zh")) or result_summary_zh(
        meta, events, diff, partial=True)
    lines = [
        "### 🗣️ 最终结果通俗解读（简体中文）",
        result_zh,
        "\n### 🗣️ 主控命令通俗解读（简体中文）",
        meta.get("command_summary_zh") or command_summary_zh(meta),
        f"\n### 原始详细记录：任务 `{meta.get('task_id')}`",
        f"- **子 Agent**: `{meta.get('agent')}` | **原始状态**: `{meta.get('status')}` | **会话编号**: `{meta.get('session_id') or '-'}`",
        f"- **沙箱**: `{meta.get('sandbox')}` | **工作目录**: `{meta.get('effective_cwd')}`",
        f"- **命令行（原始）**: `{cmd_str}`",
        f"- **当前可见事件**: {len(events)} 条 | **Git 差异**: {len(diff)} 个字符",
    ]
    if meta.get("error"):
        lines.append(f"- **异常原文**: {meta['error']}")
    if meta.get("final_response"):
        lines.append("\n#### 最终回复原文\n" + str(meta["final_response"]))
    return "\n".join(lines)


TOOLS: list[dict[str, Any]] = [
    {
        "name": "delete_agent_task",
        "title": "Delete Agent Tasks",
        "description": "Permanently delete one task (stopping it if running), or clean finished tasks across workspaces, optionally by agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Single task to delete."},
                "clean_finished": {"type": "boolean", "description": "Clean all non-running tasks."},
                "agent": {"type": "string", "description": "Optional agent filter for cleanup; all means every agent."},
            },
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "open_agent_host",
        "title": "Agent Host Dashboard",
        "description": "Open the Codex-Host style multi-agent visual dashboard to inspect dispatched commands, live agent thinking/tool execution streams, git diffs, and agent health.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Optional task_id to focus in the dashboard.",
                },
                "include_health": {
                    "type": "boolean",
                    "description": "Whether to run CLI health checks for Codex, Cursor, Claude, Kimi Code, and Gemini.",
                },
            },
        },
        "_meta": PANE_UI_META,
    },
    {
        "name": "dispatch_agent_task",
        "title": "Dispatch Task to External Agent",
        "description": "Command an external CLI coding agent (codex, cursor, claude, kimi, gemini, mock, or custom) to execute a task and render its live visual execution card.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "description": "Target agent name: 'codex', 'cursor', 'claude', 'kimi', 'gemini', 'mock', or a registered custom agent.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Detailed task instructions and acceptance criteria sent to the agent.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory path (defaults to current workspace).",
                },
                "title": {
                    "type": "string",
                    "description": "Short human-readable title for the task thread.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "danger-full-access"],
                    "description": "Execution sandbox permission level (default: workspace-write).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model override for the target agent.",
                },
                "worktree": {
                    "type": "boolean",
                    "description": "Run in an isolated Git worktree branch for safe parallel execution.",
                },
                "async_mode": {
                    "type": "boolean",
                    "description": "If true (recommended for long tasks), spawns in background after waiting `wait_sec` so live progress can be watched in the Agent Host dashboard.",
                },
                "wait_sec": {
                    "type": "number",
                    "description": "Seconds to wait before returning when async_mode=true (default: 8).",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Maximum execution time in seconds (default: 600).",
                },
            },
            "required": ["agent", "prompt"],
        },
        "_meta": INLINE_UI_META,
    },
    {
        "name": "resume_agent_task",
        "title": "Resume Multi-Turn Agent Session",
        "description": "Send follow-up instructions or review feedback to an existing agent task session (`codex exec resume`, `cursor --resume`, `claude --resume`, `kimi -S`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Existing task_id to resume.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Follow-up prompt or revision instructions.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model override.",
                },
                "async_mode": {
                    "type": "boolean",
                    "description": "If true, runs in background after `wait_sec`.",
                },
                "wait_sec": {
                    "type": "number",
                    "description": "Seconds to wait when async_mode=true (default: 8).",
                },
            },
            "required": ["task_id", "prompt"],
        },
        "_meta": INLINE_UI_META,
    },
    {
        "name": "inspect_agent_task",
        "title": "Inspect Agent Task & Live Stream",
        "description": "Fetch live status, normalized thinking/tool events, and git diff for a task (or list recent tasks).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID to inspect (if omitted, returns latest task and task list).",
                },
                "wait_sec": {
                    "type": "number",
                    "description": "Optional seconds to wait if the task is currently running (default: 0).",
                },
                "include_health": {
                    "type": "boolean",
                    "description": "Include CLI health check status.",
                },
            },
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "stop_agent_task",
        "title": "Stop Running Agent Task",
        "description": "Terminate a running external agent process tree by task_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID to terminate.",
                },
            },
            "required": ["task_id"],
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "check_agents_health",
        "title": "Check Installed CLI Agents Health",
        "description": "Verify installation, version, executable path, and authentication status for Codex, Cursor, Claude Code, Kimi Code, Gemini CLI, and custom registered agents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "description": "Optional single agent name to check.",
                },
            },
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "register_custom_agent",
        "title": "Register New Custom CLI Agent Adapter",
        "description": "Dynamically register a new CLI coding agent (e.g. pi, opencode, aider, qwen) without modifying code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Short lowercase identifier for the agent (e.g., 'pi', 'opencode', 'aider').",
                },
                "executable": {
                    "type": "string",
                    "description": "Executable name in PATH or full path to binary.",
                },
                "description": {
                    "type": "string",
                    "description": "Human-readable description of the agent.",
                },
                "run_args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "CLI argument template for new tasks. Placeholders: {prompt}, {cwd}, {sandbox}, {model}.",
                },
                "resume_args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "CLI argument template for resuming sessions. Placeholders: {session_id}, {prompt}, {cwd}, {model}.",
                },
                "stdin_prompt": {
                    "type": "boolean",
                    "description": "Whether to pass the prompt via stdin instead of argv.",
                },
            },
            "required": ["name", "executable"],
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "start_auto_workflow",
        "title": "Start Autonomous Multi-Agent Workflow (Codex Plan + Deep Research + Hard Coding -> Flexible Regular Pool -> Gemini Web/Text)",
        "description": "Default token-saving Host autopilot (respects the top-right '启用 Host Autopilot 模式' toggle): ONE call lets Codex plan a structured task outline with difficulty tiers, then Host autonomously routes Codex to deep research (deep_research) and the hardest core coding (coding_hard), regular coding flexibly to Antigravity Gemini / Kimi / Cursor / custom agents (without Claude), and web-search/text/regular research to Gemini. Pauses with reset countdown & Wait-vs-Switch prompt whenever an agent hits quota=0.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": "High-level user goal and constraints.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Target working directory path.",
                },
                "title": {
                    "type": "string",
                    "description": "Short Chinese title for the workflow.",
                },
                "auto_execute": {
                    "type": "boolean",
                    "description": "Optional explicit override. Omit to follow Host approval_mode (default 'complex': auto-pause complex tasks for user approval, auto-run simple 1-step tasks). Set false to force awaiting_approval.",
                },
                "approval_mode": {
                    "type": "string",
                    "enum": ["always"],
                    "description": "Omit to inherit user policy, or require approval with 'always'.",
                },
                "planned_steps": {
                    "type": "array",
                    "description": "Optional structured division-of-labor steps drafted directly by the Main Agent (0 Codex planning quota). Each item: {id, title, category, difficulty, agent, sandbox, depends_on, prompt, acceptance, routing_note}.",
                    "items": {"type": "object"},
                },
                "plan_summary_zh": {
                    "type": "string",
                    "description": "Optional concise Chinese summary of the Main Agent's difficulty assessment and delegation plan when planned_steps is supplied.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "danger-full-access"],
                    "description": "Default sandbox mode for coding steps (default: workspace-write).",
                },
                "max_parallel": {
                    "type": "integer",
                    "description": "Max independent steps to run in parallel (default: 2).",
                },
                "wait_sec": {
                    "type": "number",
                    "description": "Seconds to wait before returning initial status (default: 8). Host continues autonomously in background.",
                },
                "coding_hard_agent": {
                    "type": "string",
                    "description": "Agent reserved for hardest core coding steps (default: codex).",
                },
                "deep_research_agent": {
                    "type": "string",
                    "description": "Agent reserved for deep research steps (default: codex).",
                },
                "coding_agent": {
                    "type": "string",
                    "description": "Agent for normal/easy coding steps ('auto' for flexible Antigravity Gemini / kimi / cursor / custom agents, or explicit agent name).",
                },
                "research_agent": {
                    "type": "string",
                    "description": "Override for web_search/research/text agent; omit or leave empty to follow role routing (default: web_search→gemini_app, research/text→gemini).",
                },
                "quota_policy": {
                    "type": "string",
                    "enum": ["ask", "wait", "switch"],
                    "description": "How to handle quota=0: 'ask' (default, prompt Wait vs Switch with countdown), 'wait' (auto wait for recovery & resume), or 'switch' (auto switch to backup).",
                },
                "force": {
                    "type": "boolean",
                    "description": "If true, bypasses the top-right Autopilot toggle when the user explicitly requested starting an Autopilot workflow.",
                },
            },
            "required": ["goal"],
        },
        "_meta": INLINE_UI_META,
    },
    {
        "name": "open_gemini_desktop",
        "title": "Launch Local Gemini Desktop App",
        "description": "Launch the installed local Google Gemini Desktop application (app UI helper).",
        "inputSchema": {"type": "object", "properties": {}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "inspect_auto_workflow",
        "title": "Inspect Autonomous Workflow Status & Chinese Report",
        "description": "Fetch live progress, Codex task outline, step assignments, quota countdown, and final Simplified Chinese report of an autonomous workflow.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow_id": {
                    "type": "string",
                    "description": "Workflow ID to inspect (if omitted, returns the latest workflow and workflow list).",
                },
                "wait_sec": {
                    "type": "number",
                    "description": "Optional seconds to wait for workflow state change (default: 0).",
                },
            },
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "control_auto_workflow",
        "title": "Control Autonomous Workflow, Quota Wait/Switch, or Host Settings",
        "description": "Approve ('approve'), retry ('retry'), wait for quota recovery & auto-resume ('wait_quota'), switch exhausted agent ('switch_agent'), stop ('stop'), delete ('delete'), update routing ('set_routing'), read/update top-right Host Autopilot toggle & quota policy ('get_settings'/'set_settings'), or clear quota badge ('clear_quota').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "approve",
                        "update_plan",
                        "retry",
                        "wait_quota",
                        "switch_agent",
                        "complete_handoff",
                        "fallback_handoff",
                        "stop",
                        "delete",
                        "set_routing",
                        "get_settings",
                        "set_settings",
                        "clear_quota",
                    ],
                },
                "workflow_id": {
                    "type": "string",
                    "description": "Target workflow ID (required for workflow actions).",
                },
                "steps": {
                    "type": "array",
                    "description": "Full replacement step list for action='update_plan'.",
                    "items": {"type": "object"},
                },
                "step_updates": {
                    "type": "array",
                    "description": "Partial per-step edits for action='update_plan', e.g. [{\"id\":\"step_2\",\"agent\":\"kimi\",\"skipped\":false}].",
                    "items": {"type": "object"},
                },
                "plan_summary_zh": {
                    "type": "string",
                    "description": "Optional updated Chinese plan overview for action='update_plan'.",
                },
                "approve_after_update": {
                    "type": "boolean",
                    "description": "If true with action='update_plan', immediately approves and starts execution after applying edits.",
                },
                "target_agent": {
                    "type": "string",
                    "description": "Optional backup/local agent name when action='switch_agent' or 'fallback_handoff'.",
                },
                "result_text": {
                    "type": "string",
                    "description": "Returned result from the external handoff (Gemini app search/research/coding/review, or a controlled Antigravity step) when action='complete_handoff'.",
                },
                "autopilot_enabled": {
                    "type": "boolean",
                    "description": "Enable/disable Host Autopilot mode when action='set_settings'.",
                },
                "compact_sidebar": {
                    "type": "boolean",
                    "description": "Enable/disable compact right-sidebar dock mode when action='set_settings'.",
                },
                "approval_mode": {
                    "type": "string",
                    "enum": ["complex", "always", "never"],
                    "description": "Default approval strategy when action='set_settings': 'complex' (default), 'always', or 'never'.",
                },
                "quota_policy": {
                    "type": "string",
                    "enum": ["ask", "wait", "switch"],
                    "description": "Default quota=0 policy when action='set_settings'.",
                },
                "agent": {
                    "type": "string",
                    "description": "Optional agent name to clear when action='clear_quota'.",
                },
                "routing": {
                    "type": "object",
                    "description": "Optional role mapping for set_routing, e.g. {\"planner\":\"codex\",\"deep_research\":\"codex\",\"coding_hard\":\"codex\",\"coding\":\"gemini_app\",\"web_search\":\"gemini_app\",\"research\":\"gemini\"}.",
                },
                "wait_sec": {
                    "type": "number",
                    "description": "Optional wait seconds after approve/retry/wait_quota/switch_agent/complete_handoff/fallback_handoff (default: 2).",
                },
            },
            "required": ["action"],
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
]

# The MCP host exposes the panel capability only to the embedded app.
_control = next(tool for tool in TOOLS if tool["name"] == "control_auto_workflow")
_panel = deepcopy(_control)
_panel.update(name="panel_workflow_control", title="用户面板审批与设置",
              description="Apply a user's approval card or settings change.",
              _meta={"ui": {"visibility": ["app"]}})
_panel["inputSchema"]["properties"]["action"]["enum"] = ["update_plan", "approve", "set_settings"]
for action in ("approve", "set_settings"):
    _control["inputSchema"]["properties"]["action"]["enum"].remove(action)
_control["inputSchema"]["properties"].pop("approve_after_update")
_control["description"] = "Edit a pending plan or manage progress. Approval and settings require the user panel."
for tool in (_panel, _control):
    tool["inputSchema"]["properties"]["expected_revision"] = {"type": "integer", "minimum": 0}
TOOLS.append(_panel)


def handle_tool_call(name: str, args: dict[str, Any], store: RunStore, runner: AgentRunner) -> dict[str, Any]:
    if name == "delete_agent_task":
        task_id = args.get("task_id")
        clean = args.get("clean_finished", False)
        agent = args.get("agent")
        if not isinstance(clean, bool) or bool(task_id) == clean:
            raise ValueError("Specify either task_id or clean_finished=true")
        if agent is not None and not isinstance(agent, str):
            raise ValueError("agent must be a string")
        if clean:
            deleted = store.clean_tasks(agent=None if agent == "all" else agent)
        else:
            deleted = [task_id] if store.delete_task(task_id) else []
        snap = _build_snapshot(store)
        snap["deleted"] = deleted
        return {
            "content": [{"type": "text", "text": f"已{'清理' if clean else '删除'} {len(deleted)} 个任务。"}],
            "structuredContent": snap,
        }

    if name == "open_agent_host":
        snap = _build_snapshot(
            store,
            selected_task_id=args.get("task_id"),
            include_health=bool(args.get("include_health", True)),
        )
        summary = f"Agent Host Dashboard opened. Total recorded tasks: {len(snap['tasks'])}."
        if snap["selectedTask"]:
            summary += "\n\n" + _format_task_summary(snap["selectedTask"], snap["events"], snap["diff"])
        return {
            "content": [{"type": "text", "text": summary}],
            "structuredContent": snap,
        }

    if name == "dispatch_agent_task":
        cwd = str(args.get("cwd") or r"G:\antigravity workspace")
        cwd_path = Path(cwd).expanduser().resolve()
        if (cwd_path / ".agent-runs").is_dir() or cwd_path.is_dir():
            ws_runs = cwd_path / ".agent-runs"
            ws_runs.mkdir(parents=True, exist_ok=True)
            store = RunStore(ws_runs)
            runner = AgentRunner(store)

        req = RunRequest(
            agent=str(args["agent"]),
            prompt=str(args["prompt"]),
            cwd=str(cwd_path),
            sandbox=str(args.get("sandbox") or "workspace-write"),  # type: ignore[arg-type]
            model=args.get("model"),
            timeout_sec=int(args.get("timeout_sec") or 600),
            use_worktree=bool(args.get("worktree", False)),
            title=args.get("title"),
            dispatcher="Antigravity Main Agent",
        )
        async_mode = bool(args.get("async_mode", True))
        wait_sec = float(args.get("wait_sec", 8.0))
        if async_mode:
            meta = runner.start_task_async(req, wait_sec=wait_sec)
        else:
            meta = runner.run_task(req)

        snap = _build_snapshot(store, selected_task_id=meta.task_id, include_health=False)
        text = _format_task_summary(meta.to_dict(), snap["events"], snap["diff"])
        if meta.status in ("pending", "running"):
            text += f"\n- **自动唤醒守望命令**：`python -m agentctl wait {meta.task_id}`（由 Antigravity 挂入后台任务，完成后自动唤醒查收）"
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": snap,
        }

    if name == "resume_agent_task":
        task_id = str(args["task_id"])
        prompt = str(args["prompt"])
        async_mode = bool(args.get("async_mode", True))
        wait_sec = float(args.get("wait_sec", 8.0))
        if async_mode:
            meta = runner.resume_task_async(
                task_id,
                prompt,
                model=args.get("model"),
                wait_sec=wait_sec,
            )
        else:
            meta = runner.resume_task(
                task_id,
                prompt,
                model=args.get("model"),
            )
        snap = _build_snapshot(store, selected_task_id=meta.task_id, include_health=False)
        text = _format_task_summary(meta.to_dict(), snap["events"], snap["diff"])
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": snap,
        }

    if name == "inspect_agent_task":
        task_id = args.get("task_id")
        wait_sec = float(args.get("wait_sec") or 0.0)
        if task_id and wait_sec > 0:
            runner.wait_for_task(str(task_id), wait_sec=wait_sec)
        snap = _build_snapshot(
            store,
            selected_task_id=str(task_id) if task_id else None,
            include_health=bool(args.get("include_health", False)),
        )
        if snap["selectedTask"]:
            text = _format_task_summary(snap["selectedTask"], snap["events"], snap["diff"])
        else:
            text = "No tasks found."
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": snap,
        }

    if name == "stop_agent_task":
        task_id = str(args["task_id"])
        meta = runner.stop_task(task_id)
        snap = _build_snapshot(store, selected_task_id=meta.task_id, include_health=False)
        return {
            "content": [{"type": "text", "text": f"Task `{task_id}` stopped (status={meta.status})."}],
            "structuredContent": snap,
        }

    if name == "check_agents_health":
        target = args.get("agent")
        adapters = [get_adapter(str(target))] if target else list_adapters(include_mock=True)
        reports = [a.health_check().to_dict() for a in adapters]
        lines = ["### External CLI Agents Health Status"]
        for r in reports:
            avail = "INSTALLED" if r["available"] else "MISSING"
            auth = "LOGGED_IN" if r["authenticated"] else "NOT_LOGGED_IN"
            lines.append(
                f"- **{r['agent']}**: `{avail}` | `{auth}` | version: `{r.get('version') or '-'}` | `{r.get('auth_detail') or r.get('error') or ''}`"
            )
        return {
            "content": [{"type": "text", "text": "\n".join(lines)}],
            "structuredContent": {"health": reports},
        }

    if name == "register_custom_agent":
        spec = {
            "name": args["name"],
            "executable": args["executable"],
            "description": args.get("description") or f"Custom CLI agent ({args['name']})",
            "run_args": args.get("run_args") or ["-p", "{prompt}"],
            "resume_args": args.get("resume_args") or ["--resume", "{session_id}", "-p", "{prompt}"],
            "stdin_prompt": bool(args.get("stdin_prompt", False)),
        }
        adapter = save_custom_adapter(spec)
        report = adapter.health_check().to_dict()
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"Registered custom agent `{adapter.name}` ({adapter.description}). Available={report['available']}",
                }
            ],
            "structuredContent": {"adapter": spec, "health": report},
        }

    if name == "start_auto_workflow":
        host_cfg = load_host_settings()
        if not host_cfg.get("autopilot_enabled", True) and not bool(args.get("force", False)):
            snap = _build_snapshot(store)
            return {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "⏸️ **Host Autopilot 模式当前处于关闭状态**（右上角开关为关闭）。\n"
                            "如需使用自动规划流水线，请点击面板右上角的「启用 Host Autopilot 模式」开关，或在指令中明确要求开启；"
                            "否则将由主控直接执行或按单任务方式调度。"
                        ),
                    }
                ],
                "structuredContent": {**snap, "autopilotDisabled": True},
            }

        cwd = str(args.get("cwd") or r"G:\antigravity workspace")
        cwd_path = Path(cwd).expanduser().resolve()
        ws_runs = cwd_path / ".agent-runs"
        ws_runs.mkdir(parents=True, exist_ok=True)
        ws_store = RunStore(ws_runs)
        engine = WorkflowEngine(ws_store)

        routing_overrides: dict[str, str] = {}
        if args.get("coding_hard_agent"):
            routing_overrides["coding_hard"] = str(args["coding_hard_agent"])
        if args.get("deep_research_agent"):
            routing_overrides["deep_research"] = str(args["deep_research_agent"])
        if args.get("coding_agent"):
            ca = str(args["coding_agent"])
            routing_overrides["coding"] = ca
            routing_overrides["testing"] = ca
            routing_overrides["review"] = ca
        if args.get("research_agent"):
            ra = str(args["research_agent"])
            routing_overrides["web_search"] = ra
            routing_overrides["research"] = ra
            routing_overrides["text"] = ra

        if args.get("approval_mode") not in (None, "always"):
            raise ValueError("模型仅可沿用用户审批策略或要求全部先审")
        wf = engine.start_workflow_async(
            goal=str(args["goal"]),
            cwd=str(cwd_path),
            title=args.get("title"),
            auto_execute=args.get("auto_execute") if "auto_execute" in args else None,
            default_sandbox=str(args.get("sandbox") or "workspace-write"),
            max_parallel=int(args.get("max_parallel") or 2),
            routing_overrides=routing_overrides or None,
            quota_policy=args.get("quota_policy"),
            approval_mode=args.get("approval_mode"),
            planned_steps=args.get("planned_steps"),
            plan_summary_zh=args.get("plan_summary_zh"),
            wait_sec=float(args.get("wait_sec", 8.0)),
        )
        snap = _build_snapshot(ws_store)
        snap["selectedWorkflow"] = wf.to_dict()
        text = format_workflow_summary_zh(wf)
        if wf.status in ("planning", "running"):
            text += f"\n- **自动唤醒守望命令**：`python -m agentctl wait {wf.workflow_id}`（由 Antigravity 挂入后台任务，完成后或遇到额度决策时自动唤醒）"
        elif wf.status == "waiting_for_quota":
            text += f"\n- **额度恢复守望命令**：`python -m agentctl wait {wf.workflow_id} --timeout 0`（后台 0 token 守望直至恢复并完成任务）"
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": snap,
        }

    if name == "inspect_auto_workflow":
        engine = WorkflowEngine(store)
        wf_id = args.get("workflow_id")
        wait_sec = float(args.get("wait_sec") or 0.0)
        if wf_id and wait_sec > 0:
            wf = engine.wait_for_workflow(str(wf_id), wait_sec=wait_sec)
        elif wf_id:
            wf = engine.wf_store.load(str(wf_id))
        else:
            wfs = engine.wf_store.list_workflows(limit=15)
            wf = wfs[0] if wfs else None
        snap = _build_snapshot(store)
        snap["selectedWorkflow"] = wf.to_dict() if wf else None
        text = format_workflow_summary_zh(wf) if wf else "当前暂无自动规划工作流记录。"
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": snap,
        }

    if name in ("panel_workflow_control", "control_auto_workflow"):
        action = str(args["action"])
        approve = args.get("approve_after_update", False)
        if not isinstance(approve, bool):
            raise ValueError("approve_after_update 必须为布尔值")
        if name == "panel_workflow_control":
            if action not in ("update_plan", "approve", "set_settings"):
                raise ValueError("无效的面板操作")
        elif action in ("approve", "set_settings") or approve:
            raise PermissionError("批准或更改设置需要用户在面板确认")
        engine = WorkflowEngine(store)
        if action == "get_settings":
            snap = _build_snapshot(store)
            cfg = snap["hostSettings"]
            qstates = snap["quotaStates"]
            ap_str = "已开启" if cfg.get("autopilot_enabled", True) else "已关闭"
            q_txt = (
                "；".join(f"{ag}({info.get('countdown_zh')})" for ag, info in qstates.items())
                if qstates
                else "无额度耗尽记录"
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Host Autopilot 模式：{ap_str} | 审批策略：{cfg.get('approval_mode', 'complex')} | 额度为 0 策略：{cfg.get('quota_policy')} | 额度恢复监控：{q_txt}",
                    }
                ],
                "structuredContent": snap,
            }
        if action == "set_settings":
            patch: dict[str, Any] = {}
            if "autopilot_enabled" in args and args["autopilot_enabled"] is not None:
                patch["autopilot_enabled"] = bool(args["autopilot_enabled"])
            if "compact_sidebar" in args and args["compact_sidebar"] is not None:
                patch["compact_sidebar"] = bool(args["compact_sidebar"])
            if args.get("quota_policy"):
                patch["quota_policy"] = str(args["quota_policy"])
            if args.get("approval_mode"):
                patch["approval_mode"] = str(args["approval_mode"])
            updated_cfg = save_host_settings(patch)
            snap = _build_snapshot(store)
            ap_str = "已开启" if updated_cfg.get("autopilot_enabled", True) else "已关闭"
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"已更新 Host 设置：Autopilot={ap_str}，审批策略={updated_cfg.get('approval_mode', 'complex')}，额度为 0 默认策略={updated_cfg.get('quota_policy')}。",
                    }
                ],
                "structuredContent": snap,
            }
        if action == "clear_quota":
            clear_quota_state(args.get("agent"))
            snap = _build_snapshot(store)
            target_ag = args.get("agent") or "全部 Agent"
            return {
                "content": [{"type": "text", "text": f"已清除 {target_ag} 的额度耗尽倒计时记录。"}],
                "structuredContent": snap,
            }
        if action == "set_routing":
            updated = save_role_routing(dict(args.get("routing") or {}))
            snap = _build_snapshot(store)
            return {
                "content": [{"type": "text", "text": f"已更新默认角色分配策略：{json.dumps(updated, ensure_ascii=False)}"}],
                "structuredContent": snap,
            }
        wf_id = str(args.get("workflow_id") or "").strip()
        if not wf_id:
            raise ValueError("workflow_id is required")
        wait_sec = float(args.get("wait_sec", 2.0))
        if action == "approve":
            wf = engine.approve_and_execute_async(wf_id, wait_sec=wait_sec)
            msg = format_workflow_summary_zh(wf)
            if wf.status in ("planning", "running"):
                msg += f"\n- **自动唤醒守望命令**：`python -m agentctl wait {wf.workflow_id}`"
        elif action == "update_plan":
            wf = engine.update_plan_steps(
                wf_id,
                steps=args.get("steps"),
                step_updates=args.get("step_updates"),
                plan_summary_zh=args.get("plan_summary_zh"),
                approve_after_update=approve,
                expected_revision=args.get("expected_revision"),
                wait_sec=wait_sec,
            )
            msg = format_workflow_summary_zh(wf)
            if wf.status in ("planning", "running"):
                msg += f"\n- **自动唤醒守望命令**：`python -m agentctl wait {wf.workflow_id}`"
        elif action == "retry":
            wf = engine.retry_failed_async(wf_id, wait_sec=wait_sec)
            msg = format_workflow_summary_zh(wf)
            if wf.status in ("planning", "running"):
                msg += f"\n- **自动唤醒守望命令**：`python -m agentctl wait {wf.workflow_id}`"
        elif action == "wait_quota":
            wf = engine.choose_quota_wait_async(wf_id, wait_sec=wait_sec)
            msg = format_workflow_summary_zh(wf)
            if wf.status in ("waiting_for_quota", "planning", "running"):
                msg += f"\n- **额度恢复守望命令**：`python -m agentctl wait {wf.workflow_id} --timeout 0`（后台 0 token 守望，恢复后自动续跑至任务完成或需要决策）"
        elif action == "switch_agent":
            wf = engine.choose_quota_switch_async(
                wf_id,
                target_agent=args.get("target_agent"),
                wait_sec=wait_sec,
            )
            msg = format_workflow_summary_zh(wf)
            if wf.status in ("planning", "running"):
                msg += f"\n- **自动唤醒守望命令**：`python -m agentctl wait {wf.workflow_id}`"
        elif action == "complete_handoff":
            wf = engine.complete_external_handoff_async(
                wf_id,
                str(args.get("result_text") or ""),
                wait_sec=wait_sec,
            )
            msg = format_workflow_summary_zh(wf)
            if wf.status in ("planning", "running"):
                msg += f"\n- **自动唤醒守望命令**：`python -m agentctl wait {wf.workflow_id}`"
        elif action == "fallback_handoff":
            wf = engine.fallback_external_handoff_async(
                wf_id,
                target_agent=args.get("target_agent"),
                wait_sec=wait_sec,
            )
            msg = format_workflow_summary_zh(wf)
            if wf.status in ("planning", "running"):
                msg += f"\n- **自动唤醒守望命令**：`python -m agentctl wait {wf.workflow_id}`"
        elif action == "stop":
            wf = engine.stop_workflow(wf_id)
            msg = format_workflow_summary_zh(wf)
        elif action == "delete":
            ok = engine.wf_store.delete_workflow(wf_id)
            wf = None
            msg = f"已删除工作流 `{wf_id}`。" if ok else f"未找到工作流 `{wf_id}`。"
        else:
            raise ValueError(f"Unknown action: {action}")
        snap = _build_snapshot(store)
        snap["selectedWorkflow"] = wf.to_dict() if wf else None
        return {
            "content": [{"type": "text", "text": msg}],
            "structuredContent": snap,
        }

    if name == "open_gemini_desktop":
        import subprocess as _sp

        exe = _find_gemini_desktop_exe()
        if not exe:
            return {
                "content": [{"type": "text", "text": "未检测到本机 Gemini 桌面版应用。"}],
                "structuredContent": {"ok": False, "message": "未检测到本机 Gemini 桌面版（Gemini.exe）"},
            }
        _sp.Popen([str(exe)], stdin=_sp.DEVNULL, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
        return {
            "content": [{"type": "text", "text": f"已启动本机 Gemini 桌面版：{exe}"}],
            "structuredContent": {"ok": True, "message": "已启动本机 Gemini 桌面版应用！"},
        }

    raise ValueError(f"Unknown tool: {name}")


def _sanitize_str(s: str) -> str:
    return s.encode("utf-8", "replace").decode("utf-8", "replace")


def _send_response(msg_id: Any, result: Any) -> None:
    payload = {"jsonrpc": "2.0", "id": msg_id, "result": result}
    raw = _sanitize_str(json.dumps(payload, ensure_ascii=False))
    sys.stdout.write(raw + "\n")
    sys.stdout.flush()


def _send_error(msg_id: Any, code: int, message: str) -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": code, "message": message},
    }
    raw = _sanitize_str(json.dumps(payload, ensure_ascii=False))
    sys.stdout.write(raw + "\n")
    sys.stdout.flush()


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="Agent Host MCP Server")
    parser.add_argument("--plugin-root", default=str(PLUGIN_ROOT))
    parser.add_argument("--data-dir", default=None)
    parser.parse_args()

    store = RunStore(_default_workspace_runs_dir())
    runner = AgentRunner(store)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if not isinstance(req, dict):
            continue

        method = req.get("method", "")
        msg_id = req.get("id")
        params = req.get("params") or {}

        # Notifications have no id
        if msg_id is None:
            continue

        try:
            if method == "initialize":
                protocol_version = params.get("protocolVersion") or "2024-11-05"
                _send_response(
                    msg_id,
                    {
                        "protocolVersion": protocol_version,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {
                            "name": "agent-host-orchestrator",
                            "version": "1.6.0",
                        },
                    },
                )
            elif method == "ping":
                _send_response(msg_id, {})
            elif method == "tools/list":
                _send_response(msg_id, {"tools": TOOLS})
            elif method == "tools/call":
                t_name = str(params.get("name") or "")
                t_args = params.get("arguments") or {}
                res = handle_tool_call(t_name, t_args, store, runner)
                _send_response(msg_id, res)
            elif method == "resources/list":
                _send_response(
                    msg_id,
                    {
                        "resources": [
                            {
                                "uri": APP_URI,
                                "name": "Agent Host Dashboard",
                                "description": "Codex-Host style multi-agent visual monitor for Antigravity",
                                "mimeType": "text/html;profile=mcp-app",
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                )
            elif method == "resources/read":
                uri = params.get("uri")
                if uri != APP_URI:
                    _send_error(msg_id, -32602, f"Unknown resource URI: {uri}")
                else:
                    html = (
                        APP_HTML_PATH.read_text(encoding="utf-8")
                        if APP_HTML_PATH.is_file()
                        else "<html><body>Agent Host UI not found</body></html>"
                    )
                    _send_response(
                        msg_id,
                        {
                            "contents": [
                                {
                                    "uri": APP_URI,
                                    "mimeType": "text/html;profile=mcp-app",
                                    "text": html,
                                    "_meta": {"ui": {"prefersBorder": False}},
                                }
                            ]
                        },
                    )
            else:
                _send_error(msg_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            _send_response(
                msg_id,
                {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                },
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
