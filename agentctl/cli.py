"""Command-line interface for agentctl."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from time import monotonic, sleep
from typing import Callable, Sequence

from agentctl.adapters import get_adapter, list_adapters
from agentctl.adapters.custom import save_custom_adapter
from agentctl.core.quota import (
    clear_quota_state,
    collect_live_quotas,
    format_countdown_zh,
    load_host_settings,
    load_quota_states,
    save_host_settings,
)
from agentctl.core.runner import STATUS_ZH, AgentRunner, reply_summary_zh
from agentctl.core.store import RunStore
from agentctl.core.workflow import (
    WORKFLOW_STATUS_ZH,
    WorkflowEngine,
    WorkflowState,
    WorkflowStore,
    format_workflow_summary_zh,
)
from agentctl.models import NormalizedEvent, RunRequest, TaskMeta


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _resolve_prompt(prompt: str | None, prompt_file: str | None) -> str:
    if prompt_file:
        text = Path(prompt_file).read_text(encoding="utf-8")
        if prompt:
            return f"{prompt}\n\n{text}"
        return text
    if prompt == "-":
        return sys.stdin.read()
    if not prompt:
        raise ValueError("Provide --prompt <text> or --prompt-file <path>.")
    return prompt


def _format_event_progress(ev: NormalizedEvent) -> str | None:
    if ev.kind == "init":
        if ev.subtype == "dispatch":
            return f"[dispatch] {ev.text or ''}"
        return f"[init] session={ev.session_id or '?'} model={ev.model or '?'}"
    if ev.kind == "thinking":
        snippet = (ev.text or "").replace("\n", " ").strip()[:90]
        return f"[thinking] {snippet}" if snippet else None
    if ev.kind == "tool_call":
        detail = f": {ev.text}" if ev.text else ""
        sub = f" ({ev.subtype})" if ev.subtype else ""
        return f"[tool]{sub} {ev.tool_name or 'unknown'}{detail}"
    if ev.kind == "error":
        return f"[error] {ev.text or 'unknown error'}"
    if ev.kind == "result":
        return "[result] completed"
    return None


def _cmd_doctor(args: argparse.Namespace) -> int:
    if args.agent:
        adapters = [get_adapter(args.agent)]
    else:
        adapters = list_adapters(include_mock=args.include_mock)

    reports = [adapter.health_check() for adapter in adapters]
    if args.json:
        print(json.dumps([r.to_dict() for r in reports], ensure_ascii=False, indent=2))
    else:
        for r in reports:
            avail = "OK" if r.available else "MISSING"
            auth = "OK" if r.authenticated else "NOT_LOGGED_IN"
            print(f"- {r.agent:<8} install={avail:<7} auth={auth:<13} version={r.version or '-'}")
            if r.auth_detail:
                first_line = r.auth_detail.splitlines()[0]
                print(f"    auth_detail: {first_line}")
            if r.executable:
                print(f"    executable : {r.executable}")
            if r.error:
                print(f"    error      : {r.error}")
    return 0 if any(r.available for r in reports) else 1


def _cmd_run(args: argparse.Namespace, runner: AgentRunner) -> int:
    prompt = _resolve_prompt(args.prompt, args.prompt_file)
    request = RunRequest(
        agent=args.agent,
        prompt=prompt,
        cwd=args.cwd,
        sandbox=args.sandbox,
        model=args.model,
        timeout_sec=args.timeout,
        use_worktree=args.worktree,
        worktree_base=args.worktree_base,
        output_schema=args.output_schema,
        extra_args=args.extra_arg or [],
        title=args.title,
        dispatcher=args.dispatcher,
    )

    if args.async_run:
        meta = runner.start_task_async(request, wait_sec=args.wait)
    else:
        def _on_event(ev: NormalizedEvent) -> None:
            if args.json or args.quiet:
                return
            line = _format_event_progress(ev)
            if line:
                print(line, file=sys.stderr, flush=True)

        meta = runner.run_task(request, on_event=_on_event)

    if args.json:
        print(json.dumps(meta.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"task_id    : {meta.task_id}")
        print(f"agent      : {meta.agent}")
        print(f"status     : {meta.status}")
        print(f"session_id : {meta.session_id or '-'}")
        print(f"duration_ms: {meta.duration_ms}")
        if meta.worktree_path:
            print(f"worktree   : {meta.worktree_path} ({meta.worktree_branch})")
        if meta.error:
            print(f"error      : {meta.error}")
        if meta.final_response:
            print("\n--- FINAL RESPONSE ---")
            print(meta.final_response)
    return 0 if meta.status in ("completed", "running") else 1


def _cmd_resume(args: argparse.Namespace, runner: AgentRunner) -> int:
    prompt = _resolve_prompt(args.prompt, args.prompt_file)

    if args.async_run:
        meta = runner.resume_task_async(
            args.task_id,
            prompt,
            timeout_sec=args.timeout,
            model=args.model,
            extra_args=args.extra_arg or [],
            wait_sec=args.wait,
        )
    else:
        def _on_event(ev: NormalizedEvent) -> None:
            if args.json or args.quiet:
                return
            line = _format_event_progress(ev)
            if line:
                print(line, file=sys.stderr, flush=True)

        meta = runner.resume_task(
            args.task_id,
            prompt,
            timeout_sec=args.timeout,
            model=args.model,
            extra_args=args.extra_arg or [],
            on_event=_on_event,
        )

    if args.json:
        print(json.dumps(meta.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"task_id    : {meta.task_id}")
        print(f"agent      : {meta.agent}")
        print(f"status     : {meta.status}")
        print(f"turns      : {len(meta.turns)}")
        print(f"duration_ms: {meta.duration_ms}")
        if meta.error:
            print(f"error      : {meta.error}")
        if meta.final_response:
            print("\n--- FINAL RESPONSE ---")
            print(meta.final_response)
    return 0 if meta.status in ("completed", "running") else 1


def _cmd_list(args: argparse.Namespace, store: RunStore) -> int:
    tasks = store.list_tasks(limit=args.limit)
    if args.json:
        print(json.dumps([t.to_dict() for t in tasks], ensure_ascii=False, indent=2))
        return 0
    if not tasks:
        print("No tasks recorded yet.")
        return 0
    for t in tasks:
        snippet = t.prompt.replace("\n", " ")[:60]
        print(
            f"{t.task_id}  agent={t.agent:<6}  status={t.status:<9}  "
            f"turns={len(t.turns)}  prompt={snippet!r}"
        )
    return 0


def _cmd_status(args: argparse.Namespace, store: RunStore) -> int:
    meta = store.load_meta(args.task_id)
    print(json.dumps(meta.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _wait_summary_zh(target: TaskMeta | WorkflowState) -> str:
    status = target.status
    if isinstance(target, WorkflowState):
        title = target.title or target.goal[:60]
        identity = f"工作流 {target.workflow_id}（{title}）"
        label = WORKFLOW_STATUS_ZH.get(status, status)
        step_details = [
            f"{step.get('title') or step.get('id', '步骤')}：{step.get('error') or step.get('summary_zh')}"
            for step in target.steps
            if step.get("error") or step.get("summary_zh")
        ]
        if status == "awaiting_approval":
            detail = target.plan_summary_zh or target.final_summary_zh
        elif status == "awaiting_quota_decision" and target.quota_wait:
            qw = target.quota_wait
            rem = None
            epoch = qw.get("resume_at_epoch")
            if isinstance(epoch, (int, float)):
                import time as _t
                rem = max(0, int(epoch - _t.time()))
            cd = format_countdown_zh(rem)
            backups = " / ".join(qw.get("available_backups") or []) or "无"
            detail = (
                f"⚠️ Agent {qw.get('agent')} 额度已耗尽（预计恢复：{qw.get('resume_at') or '未提供'}，"
                f"剩余 {cd}）。请决定：继续等待恢复后自动续跑，或切换备用 Agent（{backups}）。"
            )
        elif status == "awaiting_external_handoff" and target.external_handoff:
            eh = target.external_handoff
            detail = (
                f"✨ 步骤 [{eh.get('step_id')}] {eh.get('step_title')} 已在后台准备就绪，等待交由 Gemini 应用端（Task 远程电脑模式）执行并验证（未自动弹窗）。"
                f"指令文件：{eh.get('prompt_file')}。"
            )
        else:
            detail = (target.error or "；".join(step_details) or target.final_summary_zh
                      or target.plan_summary_zh)
    else:
        identity = f"任务 {target.task_id}（Agent {target.agent}）"
        label = STATUS_ZH.get(status, status)
        detail = target.error or target.result_summary_zh or reply_summary_zh(target.final_response)
    summary = " ".join(detail.split()) if detail else "暂无结果摘要。"
    if len(summary) > 500:
        summary = summary[:500] + "…"
    return f"{identity}：{label}（{status}）\n{summary}"


def _cmd_wait(args: argparse.Namespace, store: RunStore) -> int:
    target_id = args.target_id

    def report_error(status: str, message: str, **details: str) -> int:
        if args.json:
            print(json.dumps({"target_id": target_id, "status": status, "error": message,
                              **details}, ensure_ascii=False, indent=2))
        else:
            print(message, file=sys.stderr)
        return 1

    if not math.isfinite(args.interval) or args.interval <= 0:
        return report_error("invalid_argument", "--interval 必须为大于 0 的有限秒数。")
    if not math.isfinite(args.timeout) or args.timeout < 0:
        return report_error("invalid_argument", "--timeout 必须为大于或等于 0 的有限秒数。")

    deadline = None if args.timeout == 0 else monotonic() + args.timeout
    target_type = "workflow"
    active_statuses = ("planning", "running", "waiting_for_quota")
    load: Callable[[str], TaskMeta | WorkflowState] = WorkflowStore(store).load
    try:
        try:
            target = load(target_id)
        except FileNotFoundError:
            if target_id.startswith("wf-"):
                raise
            target_type = "task"
            active_statuses = ("pending", "running")
            load = store.load_meta
            target = load(target_id)

        while target.status in active_statuses:
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return report_error(
                        "wait_timeout",
                        f"等待超时：{target_id} 在 {args.timeout:g} 秒内未结束（{target.status}），原任务继续运行。",
                        target_type=target_type,
                        target_status=target.status,
                    )
                sleep(min(args.interval, remaining))
            else:
                sleep(args.interval)
            target = load(target_id)
    except FileNotFoundError:
        return report_error("not_found", f"找不到任务或工作流 ID：{target_id}。")

    if args.json:
        print(json.dumps(target.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(_wait_summary_zh(target))
    return 0 if target.status in (
        "completed",
        "awaiting_approval",
        "awaiting_quota_decision",
        "awaiting_external_handoff",
    ) else 1


def _cmd_delete(args: argparse.Namespace, store: RunStore) -> int:
    deleted = [args.task_id] if store.delete_task(args.task_id) else []
    print(json.dumps({"deleted": deleted}, ensure_ascii=False) if args.json
          else f"已删除 {len(deleted)} 个任务。")
    return 0


def _cmd_clean(args: argparse.Namespace, store: RunStore) -> int:
    deleted = store.clean_tasks(agent=args.agent)
    print(json.dumps({"deleted": deleted}, ensure_ascii=False) if args.json
          else f"已清理 {len(deleted)} 个陈旧任务，保留运行中的任务。")
    return 0


def _cmd_logs(args: argparse.Namespace, store: RunStore) -> int:
    path = store.raw_log_path(args.task_id) if args.raw else store.events_log_path(args.task_id)
    if not path.is_file():
        print(f"Log file not found: {path}", file=sys.stderr)
        return 1
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if args.tail and args.tail > 0:
        lines = lines[-args.tail :]
    for line in lines:
        print(line)
    return 0


def _cmd_diff(args: argparse.Namespace, store: RunStore) -> int:
    path = store.diff_path(args.task_id)
    if not path.is_file():
        print("No git diff recorded for this task.")
        return 0
    content = path.read_text(encoding="utf-8", errors="replace").strip()
    print(content if content else "(clean working tree — no git changes)")
    return 0


def _cmd_stop(args: argparse.Namespace, runner: AgentRunner) -> int:
    meta = runner.stop_task(args.task_id)
    if args.json:
        print(json.dumps(meta.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"Task {meta.task_id} status: {meta.status}")
    return 0


def _cmd_register_adapter(args: argparse.Namespace) -> int:
    spec = json.loads(args.spec_json)
    adapter = save_custom_adapter(spec)
    print(json.dumps({"registered": adapter.name, "description": adapter.description}, ensure_ascii=False))
    return 0


def _cmd_autopilot(args: argparse.Namespace, store: RunStore) -> int:
    goal = _resolve_prompt(args.goal, args.goal_file)
    engine = WorkflowEngine(store)
    routing_overrides = {}
    if getattr(args, "coding_hard_agent", None):
        routing_overrides["coding_hard"] = args.coding_hard_agent
    if getattr(args, "deep_research_agent", None):
        routing_overrides["deep_research"] = args.deep_research_agent
    if args.coding_agent:
        routing_overrides["coding"] = args.coding_agent
        routing_overrides["testing"] = args.coding_agent
        routing_overrides["review"] = args.coding_agent
    if args.research_agent:
        routing_overrides["web_search"] = args.research_agent
        routing_overrides["research"] = args.research_agent
        routing_overrides["text"] = args.research_agent
    if args.planner_agent:
        routing_overrides["planner"] = args.planner_agent

    planned_steps = None
    if getattr(args, "plan_file", None):
        planned_steps = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
    elif getattr(args, "plan_json", None):
        planned_steps = json.loads(args.plan_json)

    wf = engine.start_workflow_async(
        goal=goal,
        cwd=args.cwd,
        title=args.title,
        auto_execute=False if args.plan_only else None,
        default_sandbox=args.sandbox,
        max_parallel=args.max_parallel,
        max_retries=args.max_retries,
        routing_overrides=routing_overrides or None,
        quota_policy=getattr(args, "quota_policy", None),
        approval_mode=getattr(args, "approval_mode", None),
        planned_steps=planned_steps,
        plan_summary_zh=getattr(args, "plan_summary", None),
        wait_sec=args.wait,
    )
    if args.json:
        print(json.dumps(wf.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_workflow_summary_zh(wf))
    return 0 if wf.status != "failed" else 1


def _cmd_workflow(args: argparse.Namespace, store: RunStore) -> int:
    engine = WorkflowEngine(store)
    action = args.wf_action
    if action == "list":
        wfs = engine.wf_store.list_workflows(limit=args.limit)
        if args.json:
            print(json.dumps([w.to_dict() for w in wfs], ensure_ascii=False, indent=2))
        else:
            for w in wfs:
                print(f"{w.workflow_id}  status={w.status:<24} steps={len(w.steps)}  title={w.title or ''}")
        return 0

    wf_id = args.workflow_id
    if action == "status":
        wf = engine.wf_store.load(wf_id)
    elif action == "approve":
        wf = engine.approve_and_execute_async(wf_id, wait_sec=args.wait)
    elif action == "update-plan":
        steps_val = json.loads(args.steps_json) if getattr(args, "steps_json", None) else None
        updates_val = json.loads(args.updates_json) if getattr(args, "updates_json", None) else None
        wf = engine.update_plan_steps(
            wf_id,
            steps=steps_val,
            step_updates=updates_val,
            plan_summary_zh=getattr(args, "summary", None),
            approve_after_update=bool(getattr(args, "approve", False)),
            expected_revision=args.expected_revision,
            wait_sec=args.wait,
        )
    elif action == "retry":
        wf = engine.retry_failed_async(wf_id, wait_sec=args.wait)
    elif action == "wait-quota":
        wf = engine.choose_quota_wait_async(wf_id, wait_sec=args.wait)
    elif action == "switch-agent":
        wf = engine.choose_quota_switch_async(wf_id, target_agent=args.agent, wait_sec=args.wait)
    elif action == "complete-handoff":
        res_text = _resolve_prompt(args.result, args.result_file) if (args.result or args.result_file) else ""
        wf = engine.complete_external_handoff_async(wf_id, res_text, wait_sec=args.wait)
    elif action == "fallback-handoff":
        wf = engine.fallback_external_handoff_async(wf_id, target_agent=args.agent, wait_sec=args.wait)
    elif action == "stop":
        wf = engine.stop_workflow(wf_id)
    elif action == "delete":
        ok = engine.wf_store.delete_workflow(wf_id)
        if args.json:
            print(json.dumps({"deleted": wf_id if ok else None}, ensure_ascii=False))
        else:
            print(f"已删除工作流 {wf_id}" if ok else f"未找到工作流 {wf_id}")
        return 0
    else:
        raise ValueError(f"Unknown workflow action: {action}")

    if args.json:
        print(json.dumps(wf.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_workflow_summary_zh(wf))
    return 0


def _cmd_settings(args: argparse.Namespace) -> int:
    if args.settings_action == "get":
        cfg = load_host_settings()
    else:
        patch: dict[str, object] = {}
        if args.autopilot is not None:
            patch["autopilot_enabled"] = args.autopilot == "on"
        if args.quota_policy is not None:
            patch["quota_policy"] = args.quota_policy
        if args.probe_interval is not None:
            patch["probe_interval_sec"] = args.probe_interval
        if getattr(args, "compact", None) is not None:
            patch["compact_sidebar"] = args.compact == "on"
        if getattr(args, "approval_mode", None) is not None:
            patch["approval_mode"] = args.approval_mode
        cfg = save_host_settings(patch)
    if args.json:
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
    else:
        ap = "开启" if cfg.get("autopilot_enabled", True) else "关闭"
        cp = "精简贴边" if cfg.get("compact_sidebar", True) else "完整视图"
        print(
            f"Host Autopilot: {ap} | 审批策略: {cfg.get('approval_mode', 'complex')} | "
            f"右侧栏模式: {cp} | 额度为0策略: {cfg.get('quota_policy')} | 探测间隔: {cfg.get('probe_interval_sec')}s"
        )
    return 0


def _cmd_quota(args: argparse.Namespace) -> int:
    if args.quota_action == "live":
        live = collect_live_quotas()
        if args.json:
            print(json.dumps(live, ensure_ascii=False, indent=2))
        else:
            cx = live.get("codex") or {}
            p = cx.get("primary") or {}
            s = cx.get("secondary") or {}
            if cx.get("has_telemetry"):
                print(
                    f"- codex ({cx.get('plan_type') or '-'}): "
                    f"5h 剩余 {p.get('remaining_percent', '-')}% ({p.get('countdown_zh', '-')}) | "
                    f"7d 剩余 {s.get('remaining_percent', '-')}% ({s.get('countdown_zh', '-')})"
                )
            else:
                print("- codex: 暂无本地额度记录")
        return 0
    if args.quota_action == "clear":
        clear_quota_state(args.agent)
    states = load_quota_states()
    if args.json:
        print(json.dumps(states, ensure_ascii=False, indent=2))
    else:
        if not states:
            print("当前没有额度耗尽记录，所有 Agent 状态正常。")
        else:
            for ag, info in states.items():
                print(
                    f"- {ag}: mode={info.get('mode')} resume_at={info.get('resume_at') or '-'} "
                    f"countdown={info.get('countdown_zh')}"
                )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentctl",
        description="Unified multi-agent CLI orchestrator (Codex, Cursor, Claude, Kimi Code, Gemini, and custom agents).",
    )
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=None,
        help="Override task store directory (default: <workspace>/.agent-runs)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check installed agents and login status")
    p_doc.add_argument("--agent", help="Check only a single agent")
    p_doc.add_argument("--include-mock", action="store_true", help="Include offline mock adapter")
    p_doc.add_argument("--json", action="store_true", help="Output JSON")

    p_run = sub.add_parser("run", help="Dispatch a new task to an agent")
    p_run.add_argument("--agent", required=True, help="Agent name (codex, cursor, claude, kimi, gemini, mock, or custom)")
    p_run.add_argument("--cwd", default=".", help="Working directory for the agent")
    p_run.add_argument("--prompt", help="Task prompt (use '-' to read from stdin)")
    p_run.add_argument("--prompt-file", help="Read task prompt from a UTF-8 file")
    p_run.add_argument("--title", help="Short human-readable task title")
    p_run.add_argument("--dispatcher", help="Dispatcher identity label")
    p_run.add_argument(
        "--sandbox",
        choices=["read-only", "workspace-write", "danger-full-access"],
        default="workspace-write",
        help="Execution sandbox level (default: workspace-write)",
    )
    p_run.add_argument("--model", help="Override agent model")
    p_run.add_argument("--timeout", type=int, default=600, help="Timeout in seconds (default: 600)")
    p_run.add_argument("--worktree", action="store_true", help="Run in an isolated git worktree")
    p_run.add_argument("--worktree-base", help="Base git ref for --worktree")
    p_run.add_argument("--output-schema", help="JSON schema file for final output (Codex)")
    p_run.add_argument("--extra-arg", action="append", help="Extra raw CLI flag passed to agent")
    p_run.add_argument("--async", dest="async_run", action="store_true", help="Spawn in background immediately")
    p_run.add_argument("--wait", type=float, default=0.0, help="Wait up to N seconds when --async is set")
    p_run.add_argument("--quiet", action="store_true", help="Suppress stderr progress lines")
    p_run.add_argument("--json", action="store_true", help="Output full TaskMeta as JSON")

    p_res = sub.add_parser("resume", help="Continue a previous task in the same agent session")
    p_res.add_argument("task_id", help="Task ID returned by `agentctl run`")
    p_res.add_argument("--prompt", help="Follow-up prompt (use '-' to read from stdin)")
    p_res.add_argument("--prompt-file", help="Read follow-up prompt from a UTF-8 file")
    p_res.add_argument("--model", help="Override model for this turn")
    p_res.add_argument("--timeout", type=int, default=600, help="Timeout in seconds (default: 600)")
    p_res.add_argument("--extra-arg", action="append", help="Extra raw CLI flag passed to agent")
    p_res.add_argument("--async", dest="async_run", action="store_true", help="Spawn in background immediately")
    p_res.add_argument("--wait", type=float, default=0.0, help="Wait up to N seconds when --async is set")
    p_res.add_argument("--quiet", action="store_true", help="Suppress stderr progress lines")
    p_res.add_argument("--json", action="store_true", help="Output full TaskMeta as JSON")

    p_ls = sub.add_parser("list", help="List recent tasks")
    p_ls.add_argument("--limit", type=int, default=20)
    p_ls.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", help="Inspect full metadata of a task")
    p_st.add_argument("task_id")
    p_st.add_argument("--json", action="store_true")

    p_wait = sub.add_parser("wait", help="Wait silently for a task or workflow to finish")
    p_wait.add_argument("target_id", help="Task or workflow ID")
    p_wait.add_argument("--interval", type=float, default=2.0, help="Polling interval in seconds (default: 2.0)")
    p_wait.add_argument(
        "--timeout",
        type=float,
        default=1800,
        help="Wait timeout in seconds (default: 1800; 0 = unlimited for quota wait)",
    )
    p_wait.add_argument("--json", action="store_true", help="Output the final record or wait error as JSON")

    p_delete = sub.add_parser("delete", help="Permanently delete a task")
    p_delete.add_argument("task_id")
    p_delete.add_argument("--json", action="store_true")

    p_clean = sub.add_parser("clean", help="Delete all finished tasks across workspaces")
    p_clean.add_argument("--agent", help="Only clean tasks belonging to this agent")
    p_clean.add_argument("--json", action="store_true")

    p_log = sub.add_parser("logs", help="View normalized or raw JSONL logs of a task")
    p_log.add_argument("task_id")
    p_log.add_argument("--raw", action="store_true", help="Show raw agent stdout JSONL")
    p_log.add_argument("--tail", type=int, default=50, help="Number of trailing lines (0 = all)")

    p_diff = sub.add_parser("diff", help="View git diff snapshot captured after a task")
    p_diff.add_argument("task_id")

    p_stop = sub.add_parser("stop", help="Terminate a currently running task")
    p_stop.add_argument("task_id")
    p_stop.add_argument("--json", action="store_true")

    p_reg = sub.add_parser("register-adapter", help="Register a custom CLI agent adapter via JSON spec")
    p_reg.add_argument("--spec-json", required=True, help="JSON specification string")

    p_auto = sub.add_parser("autopilot", help="Auto-plan with Codex and auto-execute across Codex & Gemini")
    p_auto.add_argument("--goal", help="High-level task goal (use '-' for stdin)")
    p_auto.add_argument("--goal-file", help="Read goal from UTF-8 file")
    p_auto.add_argument("--cwd", default=".", help="Working directory")
    p_auto.add_argument("--title", help="Short workflow title")
    p_auto.add_argument(
        "--sandbox",
        choices=["read-only", "workspace-write", "danger-full-access"],
        default="workspace-write",
    )
    p_auto.add_argument("--plan-only", action="store_true", help="Stop after Codex outline for approval")
    p_auto.add_argument("--max-parallel", type=int, default=2)
    p_auto.add_argument("--max-retries", type=int, default=1)
    p_auto.add_argument("--planner-agent", help="Override planner agent (default: codex)")
    p_auto.add_argument("--coding-hard-agent", help="Override hard coding agent (default: codex)")
    p_auto.add_argument("--deep-research-agent", help="Override deep research agent (default: codex)")
    p_auto.add_argument("--coding-agent", help="Override regular coding agent (default: auto)")
    p_auto.add_argument("--research-agent", help="Override web_search/research/text agent; omit to follow role routing (default: web_search→gemini_app, research/text→gemini)")
    p_auto.add_argument("--quota-policy", choices=["ask", "wait", "switch"], help="Quota=0 handling policy")
    p_auto.add_argument("--approval-mode", choices=["complex", "always", "never"], help="Approval strategy override")
    p_auto.add_argument("--plan-json", help="Pre-planned steps JSON array")
    p_auto.add_argument("--plan-file", help="Path to JSON file containing pre-planned steps array")
    p_auto.add_argument("--plan-summary", help="Optional Chinese summary for pre-planned steps")
    p_auto.add_argument("--wait", type=float, default=2.0, help="Wait up to N seconds before returning")
    p_auto.add_argument("--json", action="store_true")

    p_wf = sub.add_parser("workflow", help="Manage autonomous workflows")
    p_wf.add_argument(
        "wf_action",
        choices=[
            "list",
            "status",
            "approve",
            "update-plan",
            "retry",
            "wait-quota",
            "switch-agent",
            "complete-handoff",
            "fallback-handoff",
            "stop",
            "delete",
        ],
    )
    p_wf.add_argument("workflow_id", nargs="?", help="Target workflow ID")
    p_wf.add_argument("--agent", help="Target backup/local agent for switch-agent or fallback-handoff")
    p_wf.add_argument("--result", help="Returned result text for complete-handoff (use '-' for stdin)")
    p_wf.add_argument("--result-file", help="Read returned result text from a UTF-8 file")
    p_wf.add_argument("--steps-json", help="Full replacement steps JSON array for update-plan")
    p_wf.add_argument("--updates-json", help="Partial step_updates JSON array for update-plan")
    p_wf.add_argument("--summary", help="Optional updated plan summary for update-plan")
    p_wf.add_argument("--expected-revision", type=int, help="Reject stale plan edits")
    p_wf.add_argument("--approve", action="store_true", help="Approve and execute immediately after update-plan")
    p_wf.add_argument("--limit", type=int, default=20)
    p_wf.add_argument("--wait", type=float, default=1.0)
    p_wf.add_argument("--json", action="store_true")

    p_set = sub.add_parser("settings", help="Read or update Host Autopilot & quota settings")
    p_set.add_argument("settings_action", choices=["get", "set"])
    p_set.add_argument("--autopilot", choices=["on", "off"], help="Enable or disable Host Autopilot mode")
    p_set.add_argument("--compact", choices=["on", "off"], help="Enable or disable compact right-sidebar dock mode")
    p_set.add_argument("--approval-mode", choices=["complex", "always", "never"], help="Default approval strategy")
    p_set.add_argument("--quota-policy", choices=["ask", "wait", "switch"], help="Default quota=0 policy")
    p_set.add_argument("--probe-interval", type=int, help="Fallback probe interval in seconds when reset time is unknown")
    p_set.add_argument("--json", action="store_true")

    p_quota = sub.add_parser("quota", help="Inspect live quotas or clear recorded agent quota countdowns")
    p_quota.add_argument("quota_action", choices=["status", "live", "clear"])
    p_quota.add_argument("--agent", help="Optional agent name to clear")
    p_quota.add_argument("--json", action="store_true")

    p_wk = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_wk.add_argument("spec_file", type=Path)

    p_wfwk = sub.add_parser("_workflow_worker", help=argparse.SUPPRESS)
    p_wfwk.add_argument("workflow_id")
    p_wfwk.add_argument("--mode", choices=["full", "execute", "quota_wait"], default="full")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    store = RunStore(args.runs_dir)
    runner = AgentRunner(store)

    try:
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "run":
            return _cmd_run(args, runner)
        if args.command == "resume":
            return _cmd_resume(args, runner)
        if args.command == "list":
            return _cmd_list(args, store)
        if args.command == "status":
            return _cmd_status(args, store)
        if args.command == "wait":
            return _cmd_wait(args, store)
        if args.command == "delete":
            return _cmd_delete(args, store)
        if args.command == "clean":
            return _cmd_clean(args, store)
        if args.command == "logs":
            return _cmd_logs(args, store)
        if args.command == "diff":
            return _cmd_diff(args, store)
        if args.command == "stop":
            return _cmd_stop(args, runner)
        if args.command == "register-adapter":
            return _cmd_register_adapter(args)
        if args.command == "autopilot":
            return _cmd_autopilot(args, store)
        if args.command == "workflow":
            return _cmd_workflow(args, store)
        if args.command == "settings":
            return _cmd_settings(args)
        if args.command == "quota":
            return _cmd_quota(args)
        if args.command == "_worker":
            runner.run_worker_spec(args.spec_file)
            return 0
        if args.command == "_workflow_worker":
            WorkflowEngine(store).run_workflow_worker(args.workflow_id, mode=args.mode)
            return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
