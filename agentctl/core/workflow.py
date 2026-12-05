"""Host-side autonomous task planning & multi-agent workflow engine.

Architecture:
1. Antigravity (Main Agent) only communicates with the user and triggers ONE call
   (or the user launches directly from the Agent Host Sidecar UI with 0 main-agent tokens).
2. Codex (`codex`) acts as the Planner: produces a structured JSON Task Outline (DAG).
3. Host automatically assigns & executes every step by role:
   - Coding / Refactoring / Testing / Review -> `codex`
   - Web Search -> `gemini_app`; Research / Text -> `gemini`.
   - Antigravity participates only through explicit lightweight Host handoffs.
   - Supports automatic fallback, upstream-to-downstream context passing, parallel waves,
     step retries, pause/approve gate, and plain-language Simplified Chinese reporting.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from graphlib import TopologicalSorter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentctl.adapters import get_adapter
from agentctl.adapters.custom import load_custom_adapters
from agentctl.core.quota import (
    clear_quota_state,
    find_gemini_desktop_exe,
    format_countdown_zh,
    is_quota_error,
    load_host_settings,
    host_settings_path,
    parse_quota_reset_info,
    record_quota_exhausted,
    save_host_settings,
    update_quota_mode,
)
from agentctl.core.runner import AgentRunner, kill_process_tree, reply_summary_zh
from agentctl.core.store import RunStore, get_known_runs_roots, global_plugin_dir
from agentctl.models import RunRequest, utc_now_iso

USER_SKIPPED = "已在审批阶段勾选跳过"
WORKFLOWS_DIR_NAME = "_workflows"

DEFAULT_ROLE_ROUTING: dict[str, str] = {
    "planner": "codex",
    "deep_research": "codex",
    "coding_hard": "codex",
    "coding": "gemini_app",
    "testing": "codex",
    "review": "gemini_app",
    "web_search": "gemini_app",
    "research": "gemini",
    "text": "gemini",
}

# antigravity is a bounded handoff participant, never a general CLI worker.
def _antigravity_eligible(category: str, difficulty: str) -> bool:
    return (difficulty in ("normal", "easy") and category in ("web_search", "research", "text", "review")) or (
        category == "coding" and difficulty == "easy"
    )


def _handoff_title(agent: str, category: str) -> str:
    if agent == "antigravity":
        return "✨ 反重力（受控轻量参与）后台交接待命"
    if category == "web_search":
        return "✨ Gemini 应用端（联网搜索）后台交接待命"
    if category == "research":
        return "✨ Gemini 应用端（资料调研 / Deep Research）后台交接待命"
    if category == "review":
        return "✨ Gemini 应用端（代码审查）后台交接待命"
    if category == "text":
        return "✨ Gemini 应用端（文本/文档整理）后台交接待命"
    return "✨ Gemini 应用端（Task 远程电脑编程与验证）后台交接待命"

DIFFICULTY_ZH: dict[str, str] = {
    "hard": "🔥 高难核心",
    "normal": "⚡ 常规",
    "easy": "🌿 轻量",
}

FLEXIBLE_CODING_POOL: tuple[str, ...] = ("gemini", "gemini_app", "kimi", "cursor")


def _custom_coding_agents() -> list[str]:
    try:
        return [
            name
            for name in load_custom_adapters().keys()
            if name not in ("mock", "claude", "codex") and name not in FLEXIBLE_CODING_POOL
        ]
    except Exception:
        return []

CATEGORY_ZH: dict[str, str] = {
    "deep_research": "🔬 深度研究",
    "web_search": "🌐 网页搜索",
    "research": "🔎 资料调研",
    "text": "📝 文本/文档撰写",
    "coding": "💻 编程开发",
    "testing": "🧪 测试验证",
    "review": "🔍 代码审查",
}

WORKFLOW_STATUS_ZH: dict[str, str] = {
    "pending": "等待规划",
    "planning": "Codex 正在规划任务大纲",
    "awaiting_approval": "大纲已生成，等待人工批准",
    "awaiting_quota_decision": "⚠️ Agent 额度已耗尽，等待选择「继续等待」或「切换 Agent」",
    "waiting_for_quota": "⏳ 等待额度恢复中（恢复后自动继续执行）",
    "awaiting_external_handoff": "✨ 等待外部步骤回传（后台待命）",
    "running": "Host 正在全自动执行各子任务",
    "completed": "全流程已自动完成",
    "failed": "部分步骤执行失败",
    "cancelled": "已手动终止",
}

PLAN_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary_zh": {
            "type": "string",
            "description": "一句话通俗简体中文，概括整体任务目标与分工策略。",
        },
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": 8,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "步骤唯一标识，例如 step_1, step_2。",
                    },
                    "title": {
                        "type": "string",
                        "description": "简短清晰的简体中文步骤标题。",
                    },
                    "category": {
                        "type": "string",
                        "enum": [
                            "deep_research",
                            "web_search",
                            "research",
                            "text",
                            "coding",
                            "testing",
                            "review",
                        ],
                    },
                    "difficulty": {
                        "type": "string",
                        "enum": ["hard", "normal", "easy"],
                        "description": "任务难度评级：深度研究、最难核心算法/复杂架构/疑难底层Bug标为 hard，普通编程/UI/测试/脚本/常规检索标为 normal 或 easy。",
                    },
                    "agent": {
                        "type": "string",
                        "enum": ["codex", "gemini", "gemini_app", "antigravity", "cursor", "kimi"],
                        "description": "antigravity 仅用于其他 Agent 不便执行的轻量原生工具联动或文档定稿；禁止重型编码、构建、仿真及长测试循环。",
                    },
                    "sandbox": {
                        "type": "string",
                        "enum": ["read-only", "workspace-write"],
                    },
                    "depends_on": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "prompt": {
                        "type": "string",
                        "description": "发给该子 Agent 的清晰、自包含的简体中文执行指令。",
                    },
                    "acceptance": {
                        "type": "string",
                        "description": "该步骤的完成标准（简体中文）。",
                    },
                },
                "required": [
                    "id",
                    "title",
                    "category",
                    "difficulty",
                    "agent",
                    "sandbox",
                    "depends_on",
                    "prompt",
                    "acceptance",
                ],
            },
        },
    },
    "required": ["summary_zh", "steps"],
}


def routing_config_path() -> Path:
    return global_plugin_dir() / "routing.json"


def load_role_routing(overrides: dict[str, str] | None = None) -> dict[str, str]:
    routing = dict(DEFAULT_ROLE_ROUTING)
    cfg = routing_config_path()
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    if k in routing and isinstance(v, str) and v.strip():
                        routing[k] = v.strip().lower()
        except Exception:
            pass
    if overrides:
        for k, v in overrides.items():
            if isinstance(v, str) and v.strip():
                routing[k] = v.strip().lower()
    return routing


def save_role_routing(routing: dict[str, str]) -> dict[str, str]:
    merged = load_role_routing(routing)
    cfg = routing_config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


def generate_workflow_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(3)
    return f"wf-{stamp}-{suffix}"


@dataclass
class WorkflowStep:
    id: str
    title: str
    category: str
    agent: str
    sandbox: str
    prompt: str
    difficulty: str = "normal"
    acceptance: str = ""
    depends_on: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | running | completed | failed | skipped | cancelled
    task_id: str | None = None
    attempts: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: int | None = None
    summary_zh: str | None = None
    final_response: str | None = None
    error: str | None = None
    routing_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkflowStep":
        valid = {k for k in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in valid})


@dataclass
class WorkflowState:
    workflow_id: str
    goal: str
    cwd: str
    status: str  # pending | planning | awaiting_approval | running | completed | failed | cancelled
    created_at: str
    updated_at: str
    title: str | None = None
    auto_execute: bool = True
    max_parallel: int = 2
    max_retries: int = 1
    default_sandbox: str = "workspace-write"
    planner_agent: str = "codex"
    planner_task_id: str | None = None
    plan_summary_zh: str | None = None
    routing: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ROLE_ROUTING))
    steps: list[dict[str, Any]] = field(default_factory=list)
    worker_pid: int | None = None
    duration_ms: int | None = None
    final_summary_zh: str | None = None
    error: str | None = None
    quota_policy: str = "ask"  # "ask" | "wait" | "switch"
    quota_wait: dict[str, Any] | None = None
    external_handoff: dict[str, Any] | None = None
    approval_mode: str = "complex"  # "complex" | "always" | "never"
    approved_by_user: bool = False
    plan_revision: int = 0
    approved_at: str | None = None
    complexity_reason_zh: str | None = None
    logs: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkflowState":
        valid = {k for k in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in valid})


def _write_workflow_file(path: Path, content: str) -> None:
    """Publish one complete file without opening an existing destination or temp link."""
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _approval_receipt(wf: WorkflowState, step: dict, runs: Path) -> tuple[Path, dict]:
    receipt = dict(workflow_id=wf.workflow_id, runs=str(runs), cwd=wf.cwd,
                   approved_at=wf.approved_at, step_id=step["id"], sandbox=step["sandbox"])
    key = hashlib.sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()
    return host_settings_path().parent / ".handoff-grants" / (key + ".pending"), receipt


def _discard_receipts(wf: WorkflowState, runs: Path) -> None:
    if wf.approved_by_user is True:
        for step in wf.steps:
            if step.get("agent") == "antigravity":
                path, _ = _approval_receipt(wf, step, runs)
                path.unlink(missing_ok=True)
                path.with_suffix(".json").unlink(missing_ok=True)


class WorkflowStore:
    """Manages workflow persistence under `<runs_root>/_workflows/<workflow_id>/`."""

    def __init__(self, run_store: RunStore | None = None) -> None:
        self.run_store = run_store or RunStore()
        self._lock = threading.Lock()

    def workflows_root(self, runs_root: Path | None = None) -> Path:
        base = (runs_root or self.run_store.root) / WORKFLOWS_DIR_NAME
        base.mkdir(parents=True, exist_ok=True)
        return base

    @staticmethod
    def _workflow_path(root: Path, workflow_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", workflow_id):
            raise ValueError("无效的工作流 ID")
        path = root / WORKFLOWS_DIR_NAME / workflow_id
        if path.resolve() != path or (path / "workflow.json").resolve() != path / "workflow.json":
            raise ValueError("工作流目录或状态文件不能通过链接重定向")
        return path

    def resolve_workflow_dir(self, workflow_id: str, *, create: bool = True) -> Path:
        local = self._workflow_path(self.run_store.root, workflow_id)
        if (local / "workflow.json").is_file():
            return local
        for root in get_known_runs_roots(self.run_store.root):
            candidate = self._workflow_path(root, workflow_id)
            if (candidate / "workflow.json").is_file():
                return candidate
        if create:
            local.mkdir(parents=True, exist_ok=True)
        return local

    def approval_receipt(self, wf, step):
        runs = self.resolve_workflow_dir(wf.workflow_id, create=False).parent.parent
        return _approval_receipt(wf, step, runs)

    @contextmanager
    def approval_lock(self, workflow_id: str):
        path = self.resolve_workflow_dir(workflow_id, create=False) / "approval.lock"
        with path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield  # Closing the handle releases the cross-process lock, including on exceptions.

    def save(self, wf: WorkflowState) -> None:
        with self._lock:
            wdir = self.resolve_workflow_dir(wf.workflow_id)
            wdir.mkdir(parents=True, exist_ok=True)
            path = wdir / "workflow.json"
            wf.updated_at = utc_now_iso()
            _write_workflow_file(path, json.dumps(wf.to_dict(), ensure_ascii=False, indent=2))

    def load(self, workflow_id: str) -> WorkflowState:
        wdir = self.resolve_workflow_dir(workflow_id, create=False)
        path = wdir / "workflow.json"
        if not path.is_file():
            raise FileNotFoundError(f"Workflow '{workflow_id}' not found.")
        wf = WorkflowState.from_dict(json.loads(path.read_text(encoding="utf-8")))
        if wf.workflow_id != workflow_id:
            raise ValueError("工作流 ID 与状态目录不一致")
        return wf

    def write_report(self, workflow_id: str, markdown: str) -> Path:
        wdir = self.resolve_workflow_dir(workflow_id)
        report_path = wdir / "report.md"
        _write_workflow_file(report_path, markdown)
        return report_path

    def list_workflows(self, limit: int = 25) -> list[WorkflowState]:
        seen: set[str] = set()
        out: list[WorkflowState] = []
        for root in get_known_runs_roots(self.run_store.root):
            wroot = root / WORKFLOWS_DIR_NAME
            if not wroot.is_dir():
                continue
            for entry in wroot.iterdir():
                wf_file = entry / "workflow.json"
                if entry.is_dir() and wf_file.is_file():
                    try:
                        wf = WorkflowState.from_dict(
                            json.loads(wf_file.read_text(encoding="utf-8"))
                        )
                        if wf.workflow_id == entry.name and wf.workflow_id not in seen:
                            seen.add(wf.workflow_id)
                            out.append(wf)
                    except Exception:
                        continue
        out.sort(key=lambda w: w.created_at, reverse=True)
        return out[:limit]

    def delete_workflow(self, workflow_id: str) -> bool:
        deleted = False
        for root in get_known_runs_roots(self.run_store.root):
            wdir = self._workflow_path(root, workflow_id)
            if (wdir / "workflow.json").is_file():
                wf = WorkflowState.from_dict(json.loads((wdir / "workflow.json").read_text(encoding="utf-8")))
                if wf.workflow_id != workflow_id:
                    raise ValueError("工作流 ID 与状态目录不一致")
                _discard_receipts(wf, root)
                shutil.rmtree(wdir)
                deleted = True
        return deleted


def _extract_json_object(text: str) -> dict[str, Any]:
    """Extract a JSON object from raw planner output (handles fenced code blocks)."""
    cleaned = text.strip()
    if cleaned.startswith("{"):
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    fenced = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", cleaned)
    if fenced:
        obj = json.loads(fenced.group(1))
        if isinstance(obj, dict):
            return obj
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        obj = json.loads(cleaned[start : end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError("Planner output did not contain a valid JSON plan object.")


def _check_agent_ready(agent_name: str, cache: dict[str, bool]) -> bool:
    key = agent_name.strip().lower()
    if key in cache:
        return cache[key]
    if key == "antigravity":
        return True  # Host handoff, not an executable/CLI adapter.
    if key == "gemini_app":
        ok = find_gemini_desktop_exe() is not None
        cache[key] = ok
        return ok
    try:
        report = get_adapter(key).health_check()
        ok = bool(report.available and (report.authenticated is not False))
    except Exception:
        ok = False
    cache[key] = ok
    return ok


def _is_quota_error(err: str | None) -> bool:
    return is_quota_error(err)


def _list_available_backups(
    current_agent: str,
    category: str,
    tried: set[str],
    health_cache: dict[str, bool],
    difficulty: str = "normal",
) -> list[str]:
    customs = _custom_coding_agents()
    pool = (
        ["gemini", "antigravity", "kimi", "codex", *customs, "cursor"]
        if category in ("web_search", "research")
        else ["gemini", "kimi", *customs, "codex", "cursor", "antigravity"]
        if category == "text"
        else ["codex", "gemini", "kimi", "cursor", *customs]
    )
    out: list[str] = []
    for candidate in pool:
        if candidate == "antigravity" and not _antigravity_eligible(category, difficulty):
            continue
        if candidate != current_agent and candidate not in tried and _check_agent_ready(candidate, health_cache):
            if candidate not in out:
                out.append(candidate)
    return out


def _pick_failover_agent(
    current_agent: str,
    category: str,
    tried: set[str],
    health_cache: dict[str, bool],
    difficulty: str = "normal",
) -> str | None:
    backups = _list_available_backups(current_agent, category, tried, health_cache, difficulty)
    return backups[0] if backups else None


def _resolve_step_agent(
    category: str,
    difficulty: str,
    suggested_agent: str,
    routing: dict[str, str],
    health_cache: dict[str, bool],
) -> tuple[str, str | None]:
    """Flexible tiered role routing:
    - deep_research (or hard research) -> codex
    - web_search -> gemini_app (fallback gemini/controlled antigravity/kimi/codex/custom)
    - normal research / text -> gemini; explicit lightweight antigravity handoff allowed
    - coding/testing/review with difficulty=='hard' -> codex (hardest core work only!)
    - coding/testing/review with difficulty=='normal'|'easy' -> flexible pool
      (Antigravity/Gemini CLI, kimi, cursor, plus registered custom agents; claude excluded)
      saving Codex quota unless explicitly pinned.
    """
    cat = category.strip().lower()
    diff = (difficulty or "normal").strip().lower()
    sug = (suggested_agent or "").strip().lower()
    customs = _custom_coding_agents()
    flex_pool = [*FLEXIBLE_CODING_POOL, *customs]

    if sug == "mock" or routing.get(cat) == "mock":
        return "mock", None

    if (sug == "antigravity" or routing.get(cat) == "antigravity") and _antigravity_eligible(cat, diff):
        return "antigravity", "Host 显式指派轻量原生工具联动/文档步骤；后台交接，禁止项目终端命令"

    # 1. Deep Research (explicit `deep_research` or hard `research`) -> Codex
    if cat == "deep_research" or (cat == "research" and diff == "hard"):
        dr_agent = routing.get("deep_research") or "codex"
        if dr_agent == "auto":
            dr_agent = "codex"
        if dr_agent == "antigravity":
            dr_agent = "codex"
        if _check_agent_ready(dr_agent, health_cache):
            note = f"🔬 深度研究任务：按分工规则分配给 {dr_agent}"
            return dr_agent, note
        for fb in ("gemini", "kimi", "cursor", *customs, "codex"):
            if fb != dr_agent and _check_agent_ready(fb, health_cache):
                return fb, f"深度研究主力 {dr_agent} 当前不可用，自动改派给 {fb}"
        return dr_agent, f"警告：{dr_agent} 健康检查未通过，仍尝试执行"

    # 2. Web Search / Regular Research / Text -> Gemini
    if cat in ("web_search", "research", "text"):
        preferred = routing.get(cat) or ("gemini_app" if cat == "web_search" else "gemini")
        if preferred == "auto":
            preferred = "gemini_app" if cat == "web_search" else "gemini"
        if preferred == "antigravity" and not _antigravity_eligible(cat, diff):
            preferred = "gemini"
        if _check_agent_ready(preferred, health_cache):
            note = f"按搜索/文本分工规则分配给 {preferred}" if sug and sug != preferred else None
            return preferred, note
        for fb in _list_available_backups(preferred, cat, {preferred}, health_cache, diff):
            if fb != preferred and _check_agent_ready(fb, health_cache):
                return fb, f"首选 {preferred} 当前不可用，Host 已自动降级改派给 {fb}"
        return preferred, f"警告：{preferred} 健康检查未通过，仍尝试执行"

    # 3. Hardest core coding -> Codex (or configured coding_hard)
    if diff == "hard":
        hard_agent = routing.get("coding_hard") or "codex"
        if hard_agent == "auto":
            hard_agent = "codex"
        if hard_agent == "antigravity":
            hard_agent = "codex"
        if _check_agent_ready(hard_agent, health_cache):
            note = "🔥 高难核心任务：优先分配给 " + hard_agent
            return hard_agent, note
        for fb in ("gemini", "kimi", "cursor", *customs, "codex"):
            if fb != hard_agent and _check_agent_ready(fb, health_cache):
                return fb, f"高难核心主力 {hard_agent} 当前不可用，自动改派给 {fb}"
        return hard_agent, f"警告：{hard_agent} 健康检查未通过，仍尝试执行"

    # 4. Normal / Easy coding, testing, review -> Flexible non-Codex pool
    #    (Antigravity Gemini / Gemini 应用端 Task 远程模式 / Kimi / Cursor / Custom)
    configured = routing.get(cat) or "auto"
    if configured == "antigravity":
        configured = "codex"  # Ineligible categories/difficulties cannot bypass the early guard.
    if configured == "gemini_app":
        if _check_agent_ready("gemini_app", health_cache):
            return "gemini_app", "✨ 按指定策略交由 Gemini 应用端（Task 远程电脑编程与验证，后台待命不弹窗）"
    elif configured != "auto":
        if _check_agent_ready(configured, health_cache):
            note = f"按指定策略分配给 {configured}" if sug and sug != configured else None
            return configured, note
    else:
        if sug == "gemini_app" and _check_agent_ready("gemini_app", health_cache):
            return "gemini_app", "✨ 独立编程与远程沙箱验证：分配给 Gemini 应用端（Task 模式，后台交接不弹窗）"
        if sug in flex_pool and _check_agent_ready(sug, health_cache):
            return sug, f"⚡ 常规/轻量任务：灵活分配给 {sug}（保留 Codex 处理深度研究与最难内容）"
        for candidate in flex_pool:
            if _check_agent_ready(candidate, health_cache):
                note = (
                    f"⚡ 常规/轻量编程已灵活改派给 {candidate}（保留 Codex 额度用于深度研究与最难核心任务）"
                    if sug == "codex"
                    else f"⚡ 常规/轻量任务：灵活分配给 {candidate}"
                )
                return candidate, note

    for fb in ("gemini", "kimi", "cursor", *customs, "codex"):
        if _check_agent_ready(fb, health_cache):
            return fb, f"自动选用可用编程 Agent：{fb}"
    return "codex", "警告：未检测到其他可用编程 Agent，回退至 codex"


def _build_planner_prompt(goal: str, cwd: str, routing: dict[str, str], default_sandbox: str) -> str:
    hard_agent = routing.get("coding_hard", "codex")
    dr_agent = routing.get("deep_research", "codex")
    coding_mode = routing.get("coding", "auto")
    search_agent = routing.get("web_search", "gemini_app")
    text_agent = routing.get("text", "gemini")
    customs = _custom_coding_agents()
    custom_hint = (
        "、或已注册自定义 Agent " + " / ".join(f"**`{c}`**" for c in customs)
        if customs
        else ""
    )
    gemini_app_hint = (
        "、**`gemini_app`**（Gemini 应用端 Task 云电脑模式：常规编程/独立脚本/算法模块/代码审查默认交由其远程云电脑执行并回传；仅当步骤必须直接操作本机软件如本地 HFSS/PyAEDT 求解或本机独占硬件时，再设为 `testing` 或 `codex`）"
        if find_gemini_desktop_exe() is not None
        else ""
    )
    flex_desc = (
        "按任务特点灵活分配给 **`gemini`**（反重力 Gemini 常规开发与改写）"
        + gemini_app_hint
        + "、**`kimi`**（中文理解与快速实现）、**`cursor`**（IDE 级文件编辑与重构）"
        + custom_hint
        + "（不要分配给 `claude`）"
        if coding_mode == "auto"
        else f"分配给 **`{coding_mode}`**"
    )
    return (
        "你是 Antigravity Agent Host 的首席任务规划师（Planner）。\n"
        "请针对用户的任务目标，制定一份简洁、可执行、无冗余的【多 Agent 任务大纲】并严格按 JSON Schema 输出。\n\n"
        f"## 用户任务目标\n{goal}\n\n"
        f"## 工作目录\n{cwd}\n\n"
        "## 团队分工规则（必须严格遵守，节省高端额度）\n"
        f"1. **深度研究（`deep_research`）与最难的核心编程（`coding` + `difficulty=\"hard\"`）**：\n"
        f"   - 深度源码剖析、复杂算法/物理/数学机理推演、多方案深度对比研究与疑难根因深挖 → `category=\"deep_research\"`、`difficulty=\"hard\"`，分配给 **`{dr_agent}`**。\n"
        f"   - 复杂算法实现、高危跨模块架构重构、疑难并发/底层 Bug 攻关 → `category=\"coding\"`、`difficulty=\"hard\"`，分配给 **`{hard_agent}`**。\n"
        f"2. **常规与中低难度编程、UI 调整、脚手架、单元测试、常规代码审查**（`coding`、`testing`、`review`）：将 `difficulty` 标为 `normal` 或 `easy`，不要占用 `{hard_agent}`，也不要使用 `claude`，请{flex_desc}。\n"
        f"3. **网页搜索**（`web_search`）默认分配给 **`{search_agent}`**：检测到 Gemini 桌面应用时使用其联网检索/Deep Research，交付最新准确信息和来源链接；未安装则由 Host 降级至 gemini / antigravity / kimi / codex / 自定义 Agent。资料调研按 research 路由，文本按 **`{text_agent}`**。\n"
        "   **antigravity 受控参与**：仅当其他外部 Agent 不可用或不擅长（需要联网/浏览器/图像原生工具联动，或缺少外部文本 Agent 时的轻量文档定稿），且任务轻量、不影响主上下文，才显式指派 antigravity；在 prompt 中写明选择理由和有限产出。禁止重型编码、构建、仿真、长测试循环；testing/deep_research/hard 不得指派，coding 仅限 easy。Host 生成交接指令等待 complete_handoff，不能自行关闭门禁；终端仍仅允许 agentctl wait。\n"
        "4. 步骤数量控制在 1~6 个之间，切忌过度拆分；没有先后依赖的步骤请将 `depends_on` 设为空数组以便 Host 并行执行。\n"
        "5. 每个步骤的 `prompt` 必须自包含、用简体中文清晰写出具体操作对象和预期产出；如果依赖上游步骤，只需说明如何利用上游结果即可（Host 会自动把上游产出注入上下文）。\n"
        f"6. 只读研究/搜索/审查步骤请将 `sandbox` 设为 `read-only`；需要改写代码或生成文件的步骤请设为 `{default_sandbox if default_sandbox in ('read-only', 'workspace-write') else 'workspace-write'}`。\n"
        "7. 请保持快速规划（最多做 1~2 次轻量目录检查），直接输出符合 JSON Schema 的最终 JSON，不要输出多余闲聊。"
    )


def is_complex_workflow(steps: list[dict[str, Any]]) -> tuple[bool, str]:
    """Judge whether a planned workflow is complex and should pause for user approval."""
    active = [s for s in (steps or []) if isinstance(s, dict) and s.get("status") != "skipped"]
    if not active:
        return False, "无有效执行步骤"
    reasons: list[str] = []
    if any(s.get("sandbox") == "danger-full-access" for s in active):
        reasons.append("包含完全访问权限步骤")
    if len(active) >= 2:
        reasons.append(f"多步骤协同（共 {len(active)} 步）")
    agents = {str(s.get("agent") or "").strip().lower() for s in active if s.get("agent")}
    if len(agents) >= 2:
        reasons.append(f"多 Agent 协同（{' / '.join(sorted(agents))}）")
    if any(str(s.get("difficulty") or "").lower() == "hard" for s in active):
        reasons.append("包含高难度核心步骤")
    if any(str(s.get("category") or "").lower() == "deep_research" for s in active):
        reasons.append("包含深度研究步骤")
    if any(
        str(s.get("agent") or "").lower() == "codex"
        and (
            str(s.get("category") or "").lower() in ("coding", "deep_research")
            or str(s.get("sandbox") or "") != "read-only"
        )
        for s in active
    ):
        reasons.append("涉及 Codex 核心编程/深度规划")
    if any(
        str(s.get("agent") or "").lower() == "antigravity"
        and (
            not _antigravity_eligible(
                str(s.get("category") or "coding"),
                str(s.get("difficulty") or "normal"),
            )
            or str(s.get("sandbox") or "") != "read-only"
        )
        for s in active
    ):
        reasons.append("涉及主 Agent（antigravity）写改或命令参与，需审批授权")
    if reasons:
        return True, "；".join(reasons)
    return False, "单步轻量任务，可免审批直接执行"


def should_require_approval(
    approval_mode: str,
    auto_execute: bool | None,
    steps: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Determine if a workflow should pause at `awaiting_approval` before execution."""
    if auto_execute is False:
        return True, "已显式指定执行前先审批"
    mode = approval_mode if approval_mode in ("complex", "always", "never") else "complex"
    if mode == "always":
        return True, "当前审批策略为「所有任务先审批」"
    if mode == "never":
        if any(s.get("status") != "skipped" and s.get("agent") == "antigravity"
               and (s.get("sandbox") != "read-only" or not _antigravity_eligible(
                   s.get("category", "coding"), s.get("difficulty", "normal"))) for s in steps):
            return True, "主 Agent 的此步骤需要用户明确授权"
        return False, "当前审批策略为「全自动免审批」"
    # mode == "complex"
    return is_complex_workflow(steps)


def normalize_planned_steps(
    raw_steps: list[dict[str, Any]],
    routing: dict[str, str],
    default_sandbox: str,
    health_cache: dict[str, bool] | None = None,
    *,
    preserve_explicit_agent: bool = True,
) -> list[dict[str, Any]]:
    """Normalize structured steps (from Main Agent or Codex planner) into WorkflowStep dicts."""
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("任务分工方案中至少需要包含 1 个有效步骤。")
    hc = health_cache if health_cache is not None else {}
    known_explicit = {
        "codex", "gemini", "gemini_app", "antigravity", "kimi", "cursor", "mock",
        *_custom_coding_agents(),
    }
    valid_ids: set[str] = set()
    for idx, item in enumerate(raw_steps, 1):
        if not isinstance(item, dict):
            raise ValueError("每个步骤必须是对象")
        sid = str(item.get("id", f"step_{idx}")).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", sid) or sid in valid_ids:
            raise ValueError(f"无效或重复的步骤 ID：{sid}")
        valid_ids.add(sid)

    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_steps, 1):
        sid = str(item.get("id", f"step_{idx}")).strip()
        category = str(item.get("category") or "coding").strip().lower()
        if category not in CATEGORY_ZH:
            category = "coding"
        difficulty = str(item.get("difficulty") or "normal").strip().lower()
        if difficulty not in ("hard", "normal", "easy"):
            difficulty = "normal"
        suggested = str(item.get("agent") or "auto").strip().lower()
        if preserve_explicit_agent and suggested != "auto" and suggested not in known_explicit:
            raise ValueError(f"未知的 Agent：{suggested}")
        explicit_note = str(item.get("routing_note") or "").strip() or None
        if preserve_explicit_agent and suggested in known_explicit and suggested != "auto":
            assigned_agent = suggested
            if explicit_note:
                routing_note = explicit_note
            elif suggested == "antigravity":
                routing_note = "由主 Agent（antigravity）直接参与执行（复杂/写改步骤须经用户审批后放行）"
            elif suggested == "codex":
                routing_note = "分配给 Codex（深度研究 / 复杂规划 / 核心复杂代码）"
            elif suggested == "gemini_app":
                routing_note = "分配给 Gemini 应用端（资料调研 / Task 远程电脑编程与验证，后台静默交接）"
            else:
                routing_note = f"按主控分工方案分配给 {suggested}"
        else:
            assigned_agent, resolved_note = _resolve_step_agent(
                category, difficulty, suggested, routing, hc
            )
            routing_note = explicit_note or resolved_note

        deps = item.get("depends_on", [])
        if not isinstance(deps, list) or any(not isinstance(d, str) or d not in valid_ids for d in deps):
            raise ValueError(f"步骤 {sid} 有无效依赖")
        sandbox = item.get("sandbox", default_sandbox)
        if sandbox not in ("read-only", "workspace-write", "danger-full-access"):
            raise ValueError(f"步骤 {sid} 沙箱无效")
        if default_sandbox == "read-only":
            sandbox = "read-only"
        if "skipped" in item and not isinstance(item["skipped"], bool):
            raise ValueError(f"步骤 {sid} 的 skipped 必须是布尔值")
        status = "skipped" if item.get("skipped") is True or item.get("status") == "skipped" else "pending"
        step = WorkflowStep(
            id=sid,
            title=str(item.get("title") or f"步骤 {idx}").strip(),
            category=category,
            difficulty=difficulty,
            agent=assigned_agent,
            sandbox=sandbox,
            prompt=str(item.get("prompt") or "").strip(),
            acceptance=str(item.get("acceptance") or "").strip(),
            depends_on=deps,
            status=status,
            error=USER_SKIPPED if status == "skipped" else None,
            routing_note=routing_note,
        )
        normalized.append(step.to_dict())
    tuple(TopologicalSorter({s["id"]: s["depends_on"] for s in normalized}).static_order())
    if not any(s["status"] == "pending" for s in normalized):
        raise ValueError("至少保留一个待执行步骤")
    return normalized


def format_workflow_summary_zh(wf: WorkflowState) -> str:
    status_label = WORKFLOW_STATUS_ZH.get(wf.status, wf.status)
    if wf.status == "awaiting_external_handoff" and wf.external_handoff:
        status_label = _handoff_title(wf.external_handoff.get("agent", "gemini_app"), wf.external_handoff.get("category", "coding"))
    lines = [
        f"### 🤖 自动规划工作流报告：`{wf.workflow_id}`",
        f"- **任务标题**：{wf.title or wf.goal[:60]}",
        f"- **当前状态**：{status_label}（`{wf.status}`）",
        f"- **分工策略**：规划=`{wf.planner_agent}` · 深度研究=`{wf.routing.get('deep_research', 'codex')}` · 高难核心编程=`{wf.routing.get('coding_hard', 'codex')}` · 常规编程=`{'灵活(反重力Gemini/gemini_app/kimi/cursor)' if wf.routing.get('coding', 'auto') == 'auto' else wf.routing.get('coding')}` · 网页搜索=`{wf.routing.get('web_search', 'gemini_app')}` · 资料调研/文本=`{wf.routing.get('research', 'gemini')}`/`{wf.routing.get('text', 'gemini')}`",
        f"- **工作目录**：`{wf.cwd}`",
    ]
    if wf.duration_ms is not None:
        lines.append(f"- **总耗时**：{wf.duration_ms / 1000:.1f} 秒")

    if wf.quota_wait and wf.status in ("awaiting_quota_decision", "waiting_for_quota"):
        qw = wf.quota_wait
        epoch = qw.get("resume_at_epoch")
        rem_sec = max(0, int(epoch - time.time())) if isinstance(epoch, (int, float)) else None
        cd_text = format_countdown_zh(rem_sec)
        backups = qw.get("available_backups") or []
        lines.append("\n#### ⚠️ Agent 额度为 0 提示")
        lines.append(
            f"- **额度耗尽 Agent**：`{qw.get('agent')}`（阶段：{qw.get('step_title') or qw.get('phase')}）"
        )
        lines.append(
            f"- **预计恢复时间**：{qw.get('resume_at') or '未提供精确时间'} | **剩余倒计时**：`{cd_text}`"
        )
        if backups:
            lines.append(f"- **可切换备用 Agent**：{', '.join(f'`{b}`' for b in backups)}（推荐：`{qw.get('suggested_backup') or backups[0]}`）")
        if wf.status == "awaiting_quota_decision":
            lines.append("- **请选择**：①「继续等待额度恢复后自动续跑」或 ②「立即切换其他 Agent 继续完成」")
        else:
            lines.append("- **当前模式**：已开启「继续等待模式」，额度恢复后将自动续跑直至任务彻底完成（或遇到新问题需要决策）。")

    if wf.external_handoff and wf.status == "awaiting_external_handoff":
        eh = wf.external_handoff
        fb_list = eh.get("available_local_fallbacks") or []
        lines.append("\n#### " + _handoff_title(eh.get("agent", "gemini_app"), eh.get("category", "coding")))
        lines.append(f"- **待执行步骤**：`{eh.get('step_id')}` — {eh.get('step_title')}")
        lines.append(f"- **已生成指令文件**：`{eh.get('prompt_file')}`（后台静默就绪，未自动弹出窗口）")
        lines.append(
            "- **操作方式**：复制交接指令，按指令完成联网搜索/资料调研、Task 编程验证或反重力受控轻量步骤；使用 complete_handoff 回传结果后自动续跑，或使用 fallback_handoff 改用备用 Agent"
            + (f"（可用：{', '.join(fb_list)}）" if fb_list else "")
            + "。"
        )

    if wf.plan_summary_zh:
        planner_title = "主 Agent 分工总览" if wf.planner_agent == "antigravity" else f"{wf.planner_agent} 任务大纲总览"
        lines.append(f"\n#### 📋 {planner_title}\n{wf.plan_summary_zh}")

    if wf.status == "awaiting_approval":
        active_steps = [s for s in wf.steps if s.get("status") != "skipped"]
        codex_steps = [s.get("id") for s in active_steps if s.get("agent") == "codex"]
        gapp_steps = [s.get("id") for s in active_steps if s.get("agent") == "gemini_app"]
        agy_steps = [s.get("id") for s in active_steps if s.get("agent") == "antigravity"]
        lines.append("\n#### 🛡️ 任务分工审批单（待你确认）")
        if wf.complexity_reason_zh:
            lines.append(f"- **触发审批原因**：{wf.complexity_reason_zh}")
        if codex_steps:
            lines.append(f"- **预计消耗 Codex 额度步骤**：{', '.join(f'`{x}`' for x in codex_steps)}")
        if gapp_steps:
            lines.append(f"- **Gemini 应用端后台交接步骤**：{', '.join(f'`{x}`' for x in gapp_steps)}（后台静默就绪，不弹窗）")
        if agy_steps:
            lines.append(f"- **主 Agent（antigravity）参与步骤**：{', '.join(f'`{x}`' for x in agy_steps)}（批准后仅在该步期间按需放行，完成后自动恢复锁定）")
        lines.append(
            "- **操作方式**：在用户面板点击批准启动；或说明修改意见（如把某步换 Agent / 跳过 / 补充要求）；也可在右侧精简栏下拉调整分工后点 **「✅ 批准并执行」**。"
        )

    if wf.steps:
        lines.append("\n#### 🧩 子任务分配与执行进展")
        for idx, raw_step in enumerate(wf.steps, 1):
            st = WorkflowStep.from_dict(raw_step)
            cat_label = CATEGORY_ZH.get(st.category, st.category)
            diff_label = DIFFICULTY_ZH.get(st.difficulty, st.difficulty)
            icon = {
                "completed": "✅",
                "running": "⏳",
                "quota_paused": "⏸️",
                "awaiting_handoff": "✨",
                "failed": "❌",
                "cancelled": "⏹️",
                "skipped": "⏭️",
            }.get(st.status, "⬜")
            dur = f"（{st.duration_ms / 1000:.1f}s）" if st.duration_ms is not None else ""
            dep = f" | 依赖: {', '.join(st.depends_on)}" if st.depends_on else ""
            lines.append(
                f"{idx}. {icon} **{st.title}** [`{st.id}`] — {cat_label} · {diff_label} → 分配给 **`{st.agent}`**{dur}{dep}"
            )
            if st.routing_note:
                lines.append(f"   - *路由说明*：{st.routing_note}")
            if st.task_id:
                lines.append(f"   - *关联子任务*：`{st.task_id}`")
            if st.summary_zh:
                snippet = st.summary_zh.replace("\n", " ").strip()
                lines.append(f"   - *中文结果*：{snippet[:260]}{'…' if len(snippet) > 260 else ''}")
            elif st.error:
                lines.append(f"   - *失败原因*：{st.error[:240]}")

    if wf.error:
        lines.append(f"\n#### ⚠️ 异常说明\n{wf.error}")

    return "\n".join(lines)


class WorkflowEngine:
    """Autonomous multi-agent planner & executor hosted directly inside Agent Host."""

    def __init__(self, run_store: RunStore | None = None) -> None:
        self.run_store = run_store or RunStore()
        self.runner = AgentRunner(self.run_store)
        self.wf_store = WorkflowStore(self.run_store)

    def _log(self, wf: WorkflowState, message: str) -> None:
        wf.logs.append({"timestamp": utc_now_iso(), "message": message})
        if len(wf.logs) > 200:
            wf.logs = wf.logs[-200:]
        self.wf_store.save(wf)

    def create_workflow(
        self,
        *,
        goal: str,
        cwd: str,
        title: str | None = None,
        auto_execute: bool | None = True,
        default_sandbox: str = "workspace-write",
        max_parallel: int = 2,
        max_retries: int = 1,
        routing_overrides: dict[str, str] | None = None,
        quota_policy: str | None = None,
        approval_mode: str | None = None,
        planned_steps: list[dict[str, Any]] | None = None,
        plan_summary_zh: str | None = None,
    ) -> WorkflowState:
        if default_sandbox not in ("read-only", "workspace-write", "danger-full-access"):
            raise ValueError("无效的默认沙箱")
        cwd_path = Path(cwd).expanduser().resolve()
        if not cwd_path.is_dir():
            raise FileNotFoundError(f"Working directory does not exist: {cwd_path}")

        routing = load_role_routing(routing_overrides)
        host_cfg = load_host_settings()
        eff_policy = quota_policy if quota_policy in ("ask", "wait", "switch") else str(host_cfg.get("quota_policy") or "ask")
        eff_approval = (
            approval_mode
            if approval_mode in ("complex", "always", "never")
            else str(host_cfg.get("approval_mode") or "complex")
        )
        now = utc_now_iso()
        wf = WorkflowState(
            workflow_id=generate_workflow_id(),
            goal=goal.strip(),
            cwd=str(cwd_path),
            status="pending",
            created_at=now,
            updated_at=now,
            title=(title or goal.strip().splitlines()[0][:50]),
            auto_execute=True if auto_execute is None else bool(auto_execute),
            max_parallel=max(1, min(int(max_parallel), 4)),
            max_retries=max(0, min(int(max_retries), 3)),
            default_sandbox=default_sandbox,
            planner_agent="antigravity" if planned_steps is not None else routing.get("planner", "codex"),
            plan_summary_zh=(plan_summary_zh.strip() if isinstance(plan_summary_zh, str) and plan_summary_zh.strip() else None),
            routing=routing,
            quota_policy=eff_policy,
            approval_mode=eff_approval,
        )
        if planned_steps is not None:
            wf.steps = normalize_planned_steps(
                planned_steps,
                routing,
                default_sandbox,
                preserve_explicit_agent=True,
            )
            if not wf.plan_summary_zh:
                wf.plan_summary_zh = f"主 Agent 已完成任务评估与分工，共 {len(wf.steps)} 步。"
            need_approval, reason = should_require_approval(eff_approval, auto_execute, wf.steps)
            wf.complexity_reason_zh = reason
            if need_approval:
                wf.auto_execute = False
                wf.status = "awaiting_approval"
                wf.logs.append({
                    "timestamp": utc_now_iso(),
                    "message": f"🛡️ 已生成任务分工审批单（{reason}），正在等待你审批或调整分工。",
                })
            else:
                wf.auto_execute = True
                wf.logs.append({
                    "timestamp": utc_now_iso(),
                    "message": f"⚡ 根据审批策略（{reason}），直接进入执行阶段。",
                })
            wf.final_summary_zh = format_workflow_summary_zh(wf)
            self.wf_store.save(wf)
            self.wf_store.write_report(wf.workflow_id, wf.final_summary_zh)
            return wf

        self.wf_store.save(wf)
        return wf

    def start_workflow_async(
        self,
        *,
        goal: str,
        cwd: str,
        title: str | None = None,
        auto_execute: bool | None = None,
        default_sandbox: str = "workspace-write",
        max_parallel: int = 2,
        max_retries: int = 1,
        routing_overrides: dict[str, str] | None = None,
        quota_policy: str | None = None,
        approval_mode: str | None = None,
        planned_steps: list[dict[str, Any]] | None = None,
        plan_summary_zh: str | None = None,
        wait_sec: float = 0.0,
    ) -> WorkflowState:
        wf = self.create_workflow(
            goal=goal,
            cwd=cwd,
            title=title,
            auto_execute=auto_execute,
            default_sandbox=default_sandbox,
            max_parallel=max_parallel,
            max_retries=max_retries,
            routing_overrides=routing_overrides,
            quota_policy=quota_policy,
            approval_mode=approval_mode,
            planned_steps=planned_steps,
            plan_summary_zh=plan_summary_zh,
        )
        if wf.status == "awaiting_approval":
            return wf
        worker_mode = "execute" if wf.steps else "full"
        self._spawn_worker(wf.workflow_id, mode=worker_mode)
        if wait_sec > 0:
            return self.wait_for_workflow(wf.workflow_id, wait_sec=wait_sec)
        return self.wf_store.load(wf.workflow_id)

    def update_plan_steps(
        self,
        workflow_id: str,
        *,
        steps: list[dict[str, Any]] | None = None,
        step_updates: list[dict[str, Any]] | None = None,
        plan_summary_zh: str | None = None,
        approve_after_update: bool = False,
        expected_revision: int | None = None,
        wait_sec: float = 0.0,
    ) -> WorkflowState:
        with self.wf_store.approval_lock(workflow_id):
            wf = self.wf_store.load(workflow_id)
            if wf.status != "awaiting_approval":
                raise RuntimeError("仅可修改待审批的分工方案")
            if expected_revision is not None and expected_revision != wf.plan_revision:
                raise ValueError("分工已更新，请重新核对最新审批单")
            self._edit_plan(wf, steps, step_updates, plan_summary_zh)
            wf.plan_revision += 1
            if approve_after_update:
                self._approve_plan(wf)
            else:
                wf.final_summary_zh = format_workflow_summary_zh(wf)
                self.wf_store.save(wf)
                self.wf_store.write_report(workflow_id, wf.final_summary_zh)
        if approve_after_update and wait_sec > 0:
            return self.wait_for_workflow(workflow_id, wait_sec=wait_sec)
        return wf

    def _edit_plan(self, wf: WorkflowState, steps: list[dict] | None,
                   step_updates: list[dict] | None, plan_summary_zh: str | None) -> None:
        if steps is not None and step_updates is not None:
            raise ValueError("不能同时提交完整方案与局部调整")
        if steps is not None:
            wf.steps = normalize_planned_steps(
                steps,
                wf.routing,
                wf.default_sandbox,
                preserve_explicit_agent=True,
            )
        elif step_updates:
            known_agents = {
                "codex", "gemini", "gemini_app", "antigravity", "kimi", "cursor", "mock",
                *_custom_coding_agents(),
            }
            by_id = {str(s.get("id")): s for s in wf.steps}
            if not isinstance(step_updates, list):
                raise ValueError("step_updates 必须是数组")
            patched_ids = set()
            for patch in step_updates:
                if not isinstance(patch, dict):
                    raise ValueError("步骤调整必须是对象")
                sid = str(patch.get("id") or "").strip()
                target = by_id.get(sid)
                if not target:
                    raise ValueError(f"未知步骤：{sid}")
                if sid in patched_ids:
                    raise ValueError(f"重复修改步骤：{sid}")
                patched_ids.add(sid)
                allowed_keys = {"id", "agent", "sandbox", "difficulty", "category", "title",
                                "prompt", "acceptance", "skipped", "routing_note"}
                if patch.keys() - allowed_keys or not patch.keys() - {"id"}:
                    raise ValueError(f"步骤 {sid} 存在无效修改字段")
                for key in patch.keys() - {"skipped"}:
                    if not isinstance(patch[key], str):
                        raise ValueError(f"{key} 必须是字符串")
                if "skipped" in patch and not isinstance(patch["skipped"], bool):
                    raise ValueError("skipped 必须是布尔值")
                if ("difficulty" in patch and patch["difficulty"] not in ("hard", "normal", "easy")
                        or "category" in patch and patch["category"] not in CATEGORY_ZH):
                    raise ValueError("无效的难度或类别")
                if "agent" in patch and isinstance(patch["agent"], str) and patch["agent"].strip():
                    ag = patch["agent"].strip().lower()
                    if ag not in known_agents:
                        raise ValueError(f"未知的 Agent：{ag}")
                    old_ag = target.get("agent")
                    target["agent"] = ag
                    if ag != old_ag:
                        target["routing_note"] = f"✏️ 审批修订：由 {old_ag} 调整为 {ag}"
                if "sandbox" in patch:
                    if patch["sandbox"] not in ("read-only", "workspace-write", "danger-full-access"):
                        raise ValueError("无效的沙箱权限")
                    if wf.default_sandbox == "read-only" and patch["sandbox"] != "read-only":
                        raise ValueError("只读工作流不能提升步骤权限")
                    target["sandbox"] = patch["sandbox"]
                if "difficulty" in patch and patch["difficulty"] in ("hard", "normal", "easy"):
                    target["difficulty"] = patch["difficulty"]
                if "category" in patch and patch["category"] in CATEGORY_ZH:
                    target["category"] = patch["category"]
                if "title" in patch and isinstance(patch["title"], str) and patch["title"].strip():
                    target["title"] = patch["title"].strip()
                if "prompt" in patch and isinstance(patch["prompt"], str) and patch["prompt"].strip():
                    target["prompt"] = patch["prompt"].strip()
                if "acceptance" in patch and isinstance(patch["acceptance"], str):
                    target["acceptance"] = patch["acceptance"].strip()
                if "skipped" in patch and isinstance(patch["skipped"], bool):
                    target["status"] = "skipped" if patch["skipped"] else "pending"
                    target["error"] = USER_SKIPPED if patch["skipped"] else None
                if "routing_note" in patch and isinstance(patch["routing_note"], str):
                    target["routing_note"] = patch["routing_note"].strip() or None
        elif plan_summary_zh is None:
            raise ValueError("请提供 steps、step_updates 或 plan_summary_zh。")

        if isinstance(plan_summary_zh, str) and plan_summary_zh.strip():
            wf.plan_summary_zh = plan_summary_zh.strip()

        _, reason = is_complex_workflow(wf.steps)
        wf.complexity_reason_zh = reason
        wf.approved_by_user = False
        wf.approved_at = None
        wf.status = "awaiting_approval"
        wf.auto_execute = False
        wf.error = None
        wf.logs.append({"timestamp": utc_now_iso(), "message": "✏️ 已按审批意见更新任务分工方案。"})

    def approve_and_execute_async(self, workflow_id: str, *, wait_sec: float = 0.0) -> WorkflowState:
        with self.wf_store.approval_lock(workflow_id):
            wf = self.wf_store.load(workflow_id)
            self._approve_plan(wf)
        if wait_sec > 0:
            return self.wait_for_workflow(workflow_id, wait_sec=wait_sec)
        return wf

    def _approve_plan(self, wf: WorkflowState) -> None:
        if wf.status != "awaiting_approval":
            raise RuntimeError("仅可批准待审批的工作流")
        if not wf.steps:
            raise RuntimeError("工作流尚未生成任何步骤，无法启动执行。")
        active_steps = [s for s in wf.steps if s.get("status") != "skipped"]
        if not active_steps:
            raise RuntimeError("所有步骤都已被跳过，请至少保留一个待执行步骤后再批准。")
        wf.approved_by_user = True
        wf.approved_at = utc_now_iso()
        wf.auto_execute = True
        wf.status = "running"
        wf.error = None
        issued = []
        try:
            for step in active_steps:
                if step["agent"] == "antigravity":
                    path, receipt = self.wf_store.approval_receipt(wf, step)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _write_workflow_file(path, json.dumps(receipt))
                    issued.append(path)
            wf.logs.append({"timestamp": wf.approved_at, "message": "✅ 用户已批准任务分工方案。"})
            wf.final_summary_zh = format_workflow_summary_zh(wf)
            self.wf_store.save(wf)
            self.wf_store.write_report(wf.workflow_id, wf.final_summary_zh)
            self._spawn_worker(wf.workflow_id, mode="execute")
        except OSError:
            for path in issued:
                path.unlink(missing_ok=True)
            wf.status = "awaiting_approval"
            wf.approved_by_user = wf.auto_execute = False
            wf.approved_at = None
            wf.final_summary_zh = format_workflow_summary_zh(wf)
            self.wf_store.save(wf)
            self.wf_store.write_report(wf.workflow_id, wf.final_summary_zh)
            raise

    def _revoke_handoff(self, wf):
        handoff = wf.external_handoff
        if handoff and handoff.get("agent") == "antigravity" and handoff.get("sandbox"):
            path, _ = self.wf_store.approval_receipt(wf, {"id": handoff["step_id"], "sandbox": handoff["sandbox"]})
            path.with_suffix(".json").unlink(missing_ok=True)

    def retry_failed_async(self, workflow_id: str, *, wait_sec: float = 0.0) -> WorkflowState:
        wf = self.wf_store.load(workflow_id)
        if wf.status not in ("failed", "cancelled"):
            raise RuntimeError("仅可重试失败或已取消的工作流")
        reset_any = False
        for s in wf.steps:
            if s.get("error") == USER_SKIPPED:
                continue
            if s.get("status") in ("failed", "cancelled", "skipped", "running", "quota_paused", "awaiting_handoff"):
                s["status"] = "pending"
                s["error"] = None
                reset_any = True
        wf.quota_wait = None
        wf.external_handoff = None
        if not wf.auto_execute and not wf.approved_by_user and wf.steps:
            wf.status = "awaiting_approval"
            wf.plan_revision += 1
            wf.final_summary_zh = format_workflow_summary_zh(wf)
            self.wf_store.save(wf)
            return wf
        if not reset_any and wf.status in (
            "failed",
            "cancelled",
            "awaiting_quota_decision",
            "waiting_for_quota",
            "awaiting_external_handoff",
        ):
            wf.status = "pending"
            wf.error = None
            self.wf_store.save(wf)
            self._spawn_worker(workflow_id, mode="full")
        else:
            wf.status = "running"
            wf.error = None
            self.wf_store.save(wf)
            self._spawn_worker(workflow_id, mode="execute")
        if wait_sec > 0:
            return self.wait_for_workflow(workflow_id, wait_sec=wait_sec)
        return self.wf_store.load(workflow_id)

    def complete_external_handoff_async(
        self,
        workflow_id: str,
        result_text: str,
        *,
        wait_sec: float = 0.0,
    ) -> WorkflowState:
        """Accept a Gemini/Antigravity handoff result and resume remaining steps."""
        with self.wf_store.approval_lock(workflow_id):
            wf = self.wf_store.load(workflow_id)
            if wf.status != "awaiting_external_handoff" or not wf.external_handoff:
                raise RuntimeError("当前工作流未处于外部交接等待状态。")
            eh = wf.external_handoff
            step_id = eh.get("step_id")
            clean_res = (result_text or "").strip()
            if not clean_res:
                raise ValueError("请提供实际交接结果，不能用空回传标记完成。")
            for s in wf.steps:
                if s.get("id") == step_id and s.get("status") == "awaiting_handoff":
                    s["status"] = "completed"
                    s["finished_at"] = utc_now_iso()
                    s["final_response"] = clean_res
                    s["summary_zh"] = reply_summary_zh(clean_res) if len(clean_res) > 300 else clean_res
                    s["error"] = None
                    break
            else:
                raise RuntimeError("交接步骤与当前工作流状态不一致。")
            self._revoke_handoff(wf)
            wf.external_handoff = None
            wf.error = None
            wf.status = "running"
            self._log(wf, f"✅ 已收到 {eh.get('agent')} 步骤 [{step_id}] 回传结果，Host 自动续跑后续步骤。")
            wf.final_summary_zh = format_workflow_summary_zh(wf)
            self.wf_store.save(wf)
            self._spawn_worker(workflow_id, mode="execute")
        if wait_sec > 0:
            return self.wait_for_workflow(workflow_id, wait_sec=wait_sec)
        return self.wf_store.load(workflow_id)

    def fallback_external_handoff_async(
        self,
        workflow_id: str,
        *,
        target_agent: str | None = None,
        wait_sec: float = 0.0,
    ) -> WorkflowState:
        """Reassign a pending handoff to an eligible local or Antigravity participant."""
        with self.wf_store.approval_lock(workflow_id):
            wf = self.wf_store.load(workflow_id)
            if wf.status != "awaiting_external_handoff" or not wf.external_handoff:
                raise RuntimeError("当前工作流未处于外部交接等待状态。")
            eh = wf.external_handoff
            step_id = eh.get("step_id")
            fallbacks = list(eh.get("available_local_fallbacks") or [])
            chosen = (target_agent or (fallbacks[0] if fallbacks else "gemini")).strip().lower()
            if chosen in ("gemini_app", eh.get("agent")):
                raise ValueError("请选择不同的备用 Agent。")
            for s in wf.steps:
                if s.get("id") == step_id and s.get("status") == "awaiting_handoff":
                    if chosen == "antigravity" and not _antigravity_eligible(s["category"], s.get("difficulty", "normal")):
                        raise ValueError("反重力不能承接重型编码、构建、仿真或测试步骤。")
                    s["agent"] = chosen
                    s["status"] = "pending"
                    s["error"] = None
                    s["routing_note"] = f"🔀 已从 {eh.get('agent')} 交接切换至备用 Agent（{chosen}）执行"
                    break
            else:
                raise RuntimeError("交接步骤与当前工作流状态不一致。")
            self._revoke_handoff(wf)
            wf.external_handoff = None
            wf.error = None
            wf.status = "running"
            self._log(wf, f"🔀 步骤 [{step_id}] 已改由本地 {chosen} 执行，Host 立即续跑。")
            self.wf_store.save(wf)
            self._spawn_worker(workflow_id, mode="execute")
        if wait_sec > 0:
            return self.wait_for_workflow(workflow_id, wait_sec=wait_sec)
        return self.wf_store.load(workflow_id)

    def choose_quota_wait_async(self, workflow_id: str, *, wait_sec: float = 0.0) -> WorkflowState:
        """User chose '继续等待额度恢复后自动续跑'."""
        wf = self.wf_store.load(workflow_id)
        if wf.status not in ("awaiting_quota_decision", "waiting_for_quota") or not wf.quota_wait:
            raise RuntimeError("当前工作流未处于额度等待决策状态。")
        if wf.worker_pid:
            try:
                kill_process_tree(wf.worker_pid)
            except Exception:
                pass
            wf.worker_pid = None
        agent = str(wf.quota_wait.get("agent") or wf.planner_agent)
        wf.status = "waiting_for_quota"
        wf.quota_policy = "wait"
        save_host_settings({"quota_policy": "wait"})
        wf.quota_wait["decision"] = "wait"
        wf.error = None
        update_quota_mode(agent, "waiting", workflow_id=wf.workflow_id)
        self._log(
            wf,
            f"⏳ 你已选择「继续等待」：Host 已记住全局自动等待策略，后续再遇额度耗尽将直接静默等待并自动续跑，不再重复询问。",
        )
        wf.final_summary_zh = format_workflow_summary_zh(wf)
        self.wf_store.save(wf)
        self._spawn_worker(workflow_id, mode="quota_wait")
        if wait_sec > 0:
            return self.wait_for_workflow(workflow_id, wait_sec=wait_sec)
        return self.wf_store.load(workflow_id)

    def choose_quota_switch_async(
        self,
        workflow_id: str,
        *,
        target_agent: str | None = None,
        wait_sec: float = 0.0,
    ) -> WorkflowState:
        """User chose '切换 Agent 立即继续完成任务'."""
        wf = self.wf_store.load(workflow_id)
        if wf.status not in ("awaiting_quota_decision", "waiting_for_quota") or not wf.quota_wait:
            raise RuntimeError("当前工作流未处于额度等待决策状态。")
        qw = wf.quota_wait
        old_agent = str(qw.get("agent") or "")
        phase = str(qw.get("phase") or "step")
        step_id = qw.get("step_id")
        backups = list(qw.get("available_backups") or [])
        chosen = (target_agent or qw.get("suggested_backup") or (backups[0] if backups else "")).strip().lower()
        if not chosen or chosen == old_agent:
            health_cache: dict[str, bool] = {}
            chosen = _pick_failover_agent(old_agent, str(qw.get("category") or "coding"), {old_agent}, health_cache) or ""
        if not chosen:
            raise RuntimeError(f"没有检测到除 {old_agent} 以外的可用备用 Agent。")

        # Terminate any active quota waiter worker before spawning execution
        if wf.worker_pid:
            try:
                kill_process_tree(wf.worker_pid)
            except Exception:
                pass
            wf.worker_pid = None

        if old_agent:
            update_quota_mode(old_agent, "exhausted", workflow_id=wf.workflow_id)
        wf.quota_wait = None
        wf.error = None
        if phase == "planning":
            wf.planner_agent = chosen
            wf.status = "planning"
            self._log(wf, f"🔀 你已选择切换 Agent：规划阶段由 {old_agent} 切换为 {chosen}，立即继续生成大纲。")
            self.wf_store.save(wf)
            self._spawn_worker(workflow_id, mode="full")
        else:
            for s in wf.steps:
                if s.get("id") == step_id or s.get("status") == "quota_paused":
                    s["agent"] = chosen
                    s["status"] = "pending"
                    s["error"] = None
                    s["routing_note"] = f"🔀 {old_agent} 额度耗尽，按你的选择切换至 {chosen} 继续执行"
            wf.status = "running"
            self._log(wf, f"🔀 你已选择切换 Agent：步骤 [{step_id}] 由 {old_agent} 切换为 {chosen}，立即继续执行。")
            self.wf_store.save(wf)
            self._spawn_worker(workflow_id, mode="execute")

        if wait_sec > 0:
            return self.wait_for_workflow(workflow_id, wait_sec=wait_sec)
        return self.wf_store.load(workflow_id)

    def stop_workflow(self, workflow_id: str) -> WorkflowState:
        with self.wf_store.approval_lock(workflow_id):
            wf = self.wf_store.load(workflow_id)
            _discard_receipts(wf, self.wf_store.resolve_workflow_dir(workflow_id).parent.parent)
            if wf.approved_by_user:
                wf.approved_by_user = wf.auto_execute = False
                wf.approved_at = None
            wf.status = "cancelled"
            wf.error = "已由用户或主控手动终止"
            wf.quota_wait = None
            wf.external_handoff = None
            if wf.planner_task_id:
                try:
                    self.runner.stop_task(wf.planner_task_id)
                except Exception:
                    pass
            for s in wf.steps:
                if s.get("status") in ("running", "quota_paused", "awaiting_handoff"):
                    if s.get("task_id"):
                        try:
                            self.runner.stop_task(str(s["task_id"]))
                        except Exception:
                            pass
                    s["status"] = "cancelled"
            if wf.worker_pid:
                try:
                    kill_process_tree(wf.worker_pid)
                except Exception:
                    pass
                wf.worker_pid = None
            wf.final_summary_zh = format_workflow_summary_zh(wf)
            self.wf_store.save(wf)
            return wf

    def wait_for_workflow(self, workflow_id: str, *, wait_sec: float = 15.0) -> WorkflowState:
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            wf = self.wf_store.load(workflow_id)
            if wf.status in (
                "completed",
                "failed",
                "cancelled",
                "awaiting_approval",
                "awaiting_quota_decision",
                "awaiting_external_handoff",
            ):
                return wf
            time.sleep(0.5)
        return self.wf_store.load(workflow_id)

    def _spawn_worker(self, workflow_id: str, *, mode: str = "full") -> None:
        package_parent = str(Path(__file__).resolve().parent.parent.parent)
        env = {
            **os.environ,
            "PYTHONPATH": package_parent
            + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
        }
        creationflags = 0
        if os.name == "nt":
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "agentctl",
                "--runs-dir",
                str(self.run_store.root),
                "_workflow_worker",
                workflow_id,
                "--mode",
                mode,
            ],
            cwd=package_parent,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=creationflags,
            close_fds=True,
        )
        threading.Thread(target=process.wait, daemon=True).start()

    def _pause_for_quota(
        self,
        wf: WorkflowState,
        *,
        agent: str,
        error_text: str,
        phase: str,
        category: str,
        step_id: str | None = None,
        step_title: str | None = None,
        task_id: str | None = None,
        health_cache: dict[str, bool],
    ) -> WorkflowState:
        """Record quota=0 event, compute countdown, and either pause for decision or enter wait mode."""
        global_policy = str(load_host_settings().get("quota_policy") or "ask")
        policy = "wait" if (wf.quota_policy == "wait" or global_policy == "wait") else (wf.quota_policy or global_policy)
        qinfo = parse_quota_reset_info(error_text)
        backups = _list_available_backups(agent, category, {agent}, health_cache)
        suggested = backups[0] if backups else None
        mode = "waiting" if policy == "wait" else "awaiting_decision"
        record_quota_exhausted(
            agent,
            error_text,
            workflow_id=wf.workflow_id,
            step_id=step_id,
            task_id=task_id,
            mode=mode,
        )
        wf.quota_wait = {
            "agent": agent,
            "phase": phase,
            "step_id": step_id,
            "step_title": step_title or ("任务大纲规划" if phase == "planning" else step_id),
            "category": category,
            "error": str(error_text or "")[:400],
            "has_exact_time": qinfo["has_exact_time"],
            "resume_at": qinfo["resume_at"],
            "resume_at_epoch": qinfo["resume_at_epoch"],
            "source_hint": qinfo["source_hint"],
            "suggested_backup": suggested,
            "available_backups": backups,
            "detected_at": utc_now_iso(),
            "decision": "wait" if policy == "wait" else None,
        }
        cd_str = format_countdown_zh(qinfo["remaining_sec"])
        if policy == "wait":
            wf.status = "waiting_for_quota"
            self._log(
                wf,
                f"⏳ {agent} 额度为 0（预计恢复倒计时：{cd_str}），当前已处于「继续等待模式」，将自动等待恢复后续跑。",
            )
        else:
            wf.status = "awaiting_quota_decision"
            self._log(
                wf,
                f"⚠️ {agent} 额度已耗尽（恢复倒计时：{cd_str}）。工作流已暂停，请决定：① 继续等待恢复后自动续跑，或 ② 切换为备用 Agent（推荐：{suggested or '无'}）。",
            )
        wf.final_summary_zh = format_workflow_summary_zh(wf)
        self.wf_store.save(wf)
        self.wf_store.write_report(wf.workflow_id, wf.final_summary_zh)
        return wf

    def _run_quota_wait_loop(self, wf: WorkflowState) -> WorkflowState:
        """Sleep interruptibly until quota reset time (or probe interval), then prepare to resume."""
        qw = wf.quota_wait or {}
        agent = str(qw.get("agent") or wf.planner_agent)
        probe_sec = int(load_host_settings().get("probe_interval_sec") or 300)
        epoch = qw.get("resume_at_epoch")
        if isinstance(epoch, (int, float)):
            # Add a small buffer after the reported reset timestamp so the quota window is open
            raw_rem = float(epoch) - time.time()
            buffer_sec = 10.0 if raw_rem > 30 else 1.0
            target_epoch = float(epoch) + buffer_sec
            rem = max(0, int(target_epoch - time.time()))
            self._log(
                wf,
                f"⏳ 后台守望中：等待 {agent} 额度恢复至 {qw.get('resume_at')}（当前剩余 {format_countdown_zh(rem)}）...",
            )
        else:
            target_epoch = time.time() + probe_sec
            self._log(
                wf,
                f"⏳ 后台守望中：{agent} 未返回精确恢复时间，将在 {probe_sec} 秒后自动重新尝试执行...",
            )

        my_pid = os.getpid()
        while time.time() < target_epoch:
            fresh = self.wf_store.load(wf.workflow_id)
            if fresh.status != "waiting_for_quota" or (fresh.worker_pid and fresh.worker_pid != my_pid):
                # User cancelled, switched agent, or another worker took over mid-wait
                return fresh
            time.sleep(min(2.0, max(0.2, target_epoch - time.time())))

        wf = self.wf_store.load(wf.workflow_id)
        if wf.status != "waiting_for_quota" or (wf.worker_pid and wf.worker_pid != my_pid):
            return wf

        clear_quota_state(agent)
        phase = str((wf.quota_wait or {}).get("phase") or "step")
        step_id = (wf.quota_wait or {}).get("step_id")
        wf.quota_wait = None
        if phase == "planning":
            wf.status = "planning"
            self._log(wf, f"🔔 预计恢复时间已到！Host 正在自动重新启动 {agent} 进行大纲规划...")
        else:
            for s in wf.steps:
                if s.get("id") == step_id or s.get("status") == "quota_paused":
                    s["status"] = "pending"
                    s["error"] = None
            wf.status = "running"
            self._log(wf, f"🔔 预计恢复时间已到！Host 正在自动唤醒 {agent} 继续执行步骤 [{step_id}] 及后续全部任务...")
        self.wf_store.save(wf)
        return wf

    def run_workflow_worker(self, workflow_id: str, *, mode: str = "full") -> WorkflowState:
        start_perf = time.perf_counter()
        my_pid = os.getpid()
        wf = self.wf_store.load(workflow_id)
        if wf.status == "awaiting_approval":
            return wf
        wf.worker_pid = my_pid
        self.wf_store.save(wf)

        try:
            while True:
                wf = self.wf_store.load(workflow_id)
                if wf.worker_pid and wf.worker_pid != my_pid:
                    return wf
                if wf.status == "cancelled":
                    return self._finalize(wf, start_perf)

                if wf.status == "waiting_for_quota" or mode == "quota_wait":
                    mode = "full"
                    if wf.status == "waiting_for_quota":
                        wf = self._run_quota_wait_loop(wf)
                        if wf.worker_pid and wf.worker_pid != my_pid:
                            return wf
                        if wf.status in ("cancelled", "awaiting_quota_decision"):
                            return self._finalize(wf, start_perf)

                if not wf.steps:
                    wf = self._run_planning_phase(wf)
                    if wf.status == "waiting_for_quota":
                        continue
                    if wf.status in ("failed", "cancelled", "awaiting_quota_decision"):
                        return self._finalize(wf, start_perf)
                    need_approval, reason = should_require_approval(
                        wf.approval_mode,
                        False if not wf.auto_execute else None,
                        wf.steps,
                    )
                    wf.complexity_reason_zh = reason
                    if need_approval and not wf.approved_by_user:
                        wf.status = "awaiting_approval"
                        wf.auto_execute = False
                        wf.worker_pid = None
                        wf.final_summary_zh = format_workflow_summary_zh(wf)
                        self._log(wf, f"🛡️ 任务大纲规划完成（{reason}），正在等待你审批或调整分工后启动执行。")
                        self.wf_store.save(wf)
                        self.wf_store.write_report(wf.workflow_id, wf.final_summary_zh)
                        return wf

                wf = self._run_execution_phase(wf)
                if wf.status == "awaiting_external_handoff":
                    return wf  # Already published; a user may have resumed it by now.
                if wf.status == "waiting_for_quota":
                    continue
                return self._finalize(wf, start_perf)
        except Exception as exc:
            wf = self.wf_store.load(workflow_id)
            wf.status = "failed"
            wf.error = str(exc)
            self._log(wf, f"工作流引擎异常：{exc}")
            return self._finalize(wf, start_perf)

    def _run_planning_phase(self, wf: WorkflowState) -> WorkflowState:
        wf.status = "planning"
        self._log(wf, f"开始阶段 1：调用 {wf.planner_agent} 分析目标并制定任务大纲与 Agent 分工...")

        wdir = self.wf_store.resolve_workflow_dir(wf.workflow_id)
        schema_path = wdir / "plan_schema.json"
        dynamic_schema = json.loads(json.dumps(PLAN_OUTPUT_SCHEMA))
        agent_enum = list(dynamic_schema["properties"]["steps"]["items"]["properties"]["agent"]["enum"])
        for custom_name in _custom_coding_agents():
            if custom_name not in agent_enum:
                agent_enum.append(custom_name)
        dynamic_schema["properties"]["steps"]["items"]["properties"]["agent"]["enum"] = agent_enum
        _write_workflow_file(schema_path, json.dumps(dynamic_schema, ensure_ascii=False, indent=2))

        health_cache: dict[str, bool] = {}
        planner_agent = wf.planner_agent
        if planner_agent != "mock" and not _check_agent_ready(planner_agent, health_cache):
            for fb in ("codex", "gemini", "cursor", "kimi", *_custom_coding_agents()):
                if _check_agent_ready(fb, health_cache):
                    self._log(wf, f"规划 Agent {planner_agent} 不可用，自动改用 {fb} 进行规划。")
                    planner_agent = fb
                    wf.planner_agent = fb
                    break

        planner_prompt = _build_planner_prompt(
            wf.goal, wf.cwd, wf.routing, wf.default_sandbox
        )
        req = RunRequest(
            agent=planner_agent,
            prompt=planner_prompt,
            cwd=wf.cwd,
            sandbox="read-only",
            timeout_sec=300,
            output_schema=str(schema_path) if planner_agent == "codex" else None,
            title=f"[规划大纲] {wf.title or wf.goal[:36]}",
            dispatcher=f"Agent Host Autopilot ({wf.workflow_id})",
        )

        plan_meta = self.runner.run_task(req)
        wf = self.wf_store.load(wf.workflow_id)
        wf.planner_task_id = plan_meta.task_id
        if wf.status == "cancelled":
            return wf

        if (plan_meta.status != "completed" or not plan_meta.final_response) and _is_quota_error(plan_meta.error):
            global_policy = str(load_host_settings().get("quota_policy") or "ask")
            policy = "wait" if (wf.quota_policy == "wait" or global_policy == "wait") else (wf.quota_policy or global_policy)
            if policy in ("ask", "wait"):
                return self._pause_for_quota(
                    wf,
                    agent=planner_agent,
                    error_text=plan_meta.error or "Usage limit reached",
                    phase="planning",
                    category="coding",
                    task_id=plan_meta.task_id,
                    health_cache=health_cache,
                )
            backup_planner = _pick_failover_agent(planner_agent, "coding", {planner_agent}, health_cache)
            if backup_planner:
                self._log(
                    wf,
                    f"⚠️ 规划 Agent {planner_agent} 触发额度上限，Host 自动切换至 {backup_planner} 生成任务大纲...",
                )
                wf.planner_agent = backup_planner
                req_fb = RunRequest(
                    agent=backup_planner,
                    prompt=planner_prompt,
                    cwd=wf.cwd,
                    sandbox="read-only",
                    timeout_sec=300,
                    output_schema=str(schema_path) if backup_planner == "codex" else None,
                    title=f"[规划大纲·自动降级] {wf.title or wf.goal[:32]}",
                    dispatcher=f"Agent Host Autopilot ({wf.workflow_id})",
                )
                plan_meta = self.runner.run_task(req_fb)
                wf = self.wf_store.load(wf.workflow_id)
                wf.planner_task_id = plan_meta.task_id
                if wf.status == "cancelled":
                    return wf

        if plan_meta.status != "completed" or not plan_meta.final_response:
            wf.status = "failed"
            wf.error = f"规划阶段失败（{planner_agent}）：{plan_meta.error or '未返回大纲内容'}"
            self._log(wf, wf.error)
            return wf

        plan_data = _extract_json_object(plan_meta.final_response)
        raw_steps = plan_data.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ValueError("规划师返回的大纲中没有包含有效步骤列表。")

        wf.plan_summary_zh = str(plan_data.get("summary_zh") or "").strip() or "已生成多 Agent 协同大纲。"
        wf.steps = normalize_planned_steps(raw_steps, wf.routing, wf.default_sandbox, health_cache,
                                           preserve_explicit_agent=False)
        self._log(
            wf,
            f"大纲规划完成，共拆分 {len(wf.steps)} 个子任务：{', '.join(s['title'] + '(' + s['agent'] + ')' for s in wf.steps)}",
        )
        return wf

    def _build_step_prompt(self, wf: WorkflowState, step: WorkflowStep) -> str:
        sections = [
            f"你正在参与 Agent Host 自动协同工作流 `{wf.workflow_id}`。",
            f"【整体任务目标】\n{wf.goal}",
            f"【当前分配给你的子任务：{step.title}（{CATEGORY_ZH.get(step.category, step.category)}）】\n{step.prompt}",
        ]
        if step.acceptance:
            sections.append(f"【完成验收标准】\n{step.acceptance}")

        if step.depends_on:
            dep_blocks: list[str] = []
            step_map = {s["id"]: s for s in wf.steps}
            for dep_id in step.depends_on:
                dep = step_map.get(dep_id)
                if not dep:
                    continue
                content = (dep.get("final_response") or dep.get("summary_zh") or "").strip()
                if len(content) > 3000:
                    content = content[:3000] + "\n…（上游输出过长已截断）"
                if content:
                    dep_blocks.append(
                        f"--- 上游步骤 `{dep_id}`（{dep.get('title')}，由 {dep.get('agent')} 完成）---\n{content}"
                    )
            if dep_blocks:
                sections.append("【上游步骤产出（供你直接复用）】\n" + "\n\n".join(dep_blocks))

        if step.category == "deep_research":
            sections.append(
                "【深度研究输出要求】\n"
                "请进行深入严谨的技术/源码/机理分析，列出关键证据、公式或代码依据与多方案权衡，并用简体中文输出结构化深度研究结论。"
            )
        elif step.category in ("web_search", "research"):
            sections.append(
                "【联网检索与文本输出提示】\n"
                "请优先使用内置网页搜索/网页抓取工具获取最新准确信息，给出清晰来源要点，并用简体中文输出结构化结论。"
            )
        return "\n\n".join(sections)

    def _execute_single_step(self, workflow_id: str, step_id: str) -> WorkflowState | None:
        wf = self.wf_store.load(workflow_id)
        if wf.status == "cancelled":
            return

        step_dict = next((s for s in wf.steps if s["id"] == step_id), None)
        if step_dict is None:
            return
        step = WorkflowStep.from_dict(step_dict)

        # Handoffs are persisted, silent, and never launch a desktop window.
        if step.agent in ("gemini_app", "antigravity"):
            if step.agent == "antigravity":
                receipt_path, receipt = self.wf_store.approval_receipt(wf, step_dict)
                is_approved_grant = (wf.approved_by_user is True and receipt_path.is_file()
                                     and json.loads(receipt_path.read_text(encoding="utf-8")) == receipt)
                if not is_approved_grant and not _antigravity_eligible(step.category, step.difficulty):
                    step.status = "failed"
                    step.error = "反重力仅可受控参与轻量任务；复杂或非轻量步骤需先经用户审批授权。"
                    self._update_step(workflow_id, step)
                    return
                if is_approved_grant:
                    header = (
                        "【反重力已获用户审批授权步骤：由 Agent Host 按审批方案指派】\n"
                        "本步骤已经用户明确审批通过：允许在本工作流 cwd 内执行该步骤所需的文件读写"
                        + ("与必要项目验证命令" if step.sandbox != "read-only" else "（当前步骤为只读模式，不修改文件）")
                        + "。\n"
                        "严格禁止越出工作流 cwd、禁止修改插件目录、host_settings.json、hooks.json、workflow.json 或自行关闭 Autopilot。\n"
                        "完成后必须立即调用 control_auto_workflow(action=\"complete_handoff\", workflow_id=\""
                        + wf.workflow_id + "\", result_text=\"实际结果与验证证据\") 回传续跑，系统将自动回收临时授权；不适合时使用 fallback_handoff。\n\n"
                    )
                else:
                    header = (
                        "【反重力受控轻量步骤：由 Agent Host 显式指派】\n"
                        "仅因其他 Agent 不便执行，使用原生联网/浏览器/图像工具联动或轻量文档定稿；保持主上下文简洁。\n"
                        "当前只允许只读核查，不得修改插件、Host 设置或工作流状态。"
                        "禁止项目终端命令、构建、仿真、长测试循环及 self 编码子 Agent；不得自行关闭 Autopilot。\n"
                        "完成后调用 control_auto_workflow(action=\"complete_handoff\", workflow_id=\""
                        + wf.workflow_id + "\", result_text=\"实际结果与证据\") 回传续跑；不适合时使用 fallback_handoff。\n\n"
                    )
            elif step.category in ("web_search", "research"):
                header = (
                    "【Gemini 应用端联网搜索 / 资料调研交接指令】\n"
                    "请使用 Gemini 应用端联网检索 / Deep Research 获取最新准确信息，核对发布日期与适用范围。\n"
                    "优先引用权威原始来源，逐项附可访问的来源链接；区分已确认事实、推断和不确定信息。\n"
                    "用简体中文返回检索结论、来源链接和日期、关键证据与局限，供下游步骤直接复用。\n\n"
                )
            elif step.category == "text":
                header = (
                    "【Gemini 应用端文本 / 文档整理交接指令】\n"
                    "请根据下方目标完成文本撰写、改写或结构化整理，保持术语准确、事实可核对。\n"
                    "用简体中文返回最终文档正文或可直接采用的整理结果，并注明必要的来源或假设。\n\n"
                )
            else:
                header = (
                    "【请在 Gemini 应用端 Task 模式（远程电脑沙箱）中执行以下编程与验证任务】\n"
                    "完成后请输出：1) 最终验证通过的代码；2) 远程运行测试结果与关键结论（简体中文）。\n\n"
                )
            full_prompt = header + self._build_step_prompt(wf, step)
            wdir = self.wf_store.resolve_workflow_dir(wf.workflow_id)
            if not re.fullmatch(r"[A-Za-z0-9_-]+", step.id):
                raise ValueError("Invalid handoff step id")
            prompt_file = wdir / f"handoff_{step.id}.md"
            _write_workflow_file(prompt_file, full_prompt)
            step.status = "awaiting_handoff"
            step.started_at = step.started_at or utc_now_iso()
            step.error = None
            hc: dict[str, bool] = {}
            fallbacks = _list_available_backups(step.agent, step.category, {step.agent}, hc, step.difficulty)
            with self.wf_store.approval_lock(workflow_id):
                fresh_wf = self.wf_store.load(workflow_id)
                if fresh_wf.status != "running":
                    return fresh_wf
                fresh_wf.steps = [step.to_dict() if item["id"] == step.id else item for item in fresh_wf.steps]
                fresh_wf.worker_pid = None
                fresh_wf.status = "awaiting_external_handoff"
                fresh_wf.external_handoff = {
                    "agent": step.agent,
                    "category": step.category,
                    "sandbox": step.sandbox,
                    "approved_by_user": step.agent == "antigravity" and is_approved_grant,
                    "cwd": wf.cwd,
                    "step_id": step.id,
                    "step_title": step.title,
                    "prompt_text": full_prompt,
                    "prompt_file": str(prompt_file),
                    "available_local_fallbacks": fallbacks,
                    "created_at": utc_now_iso(),
                }
                if step.agent == "antigravity" and is_approved_grant:
                    receipt_path.replace(receipt_path.with_suffix(".json"))
                fresh_wf.logs.append({"timestamp": utc_now_iso(), "message":
                    f"{_handoff_title(step.agent, step.category)}：步骤 [{step.id}] 指令已就绪，等待回传或切换。"})
                fresh_wf.final_summary_zh = format_workflow_summary_zh(fresh_wf)
                self.wf_store.save(fresh_wf)
                self.wf_store.write_report(fresh_wf.workflow_id, fresh_wf.final_summary_zh)
                return fresh_wf

        max_attempts = wf.max_retries + 1
        tried_agents: set[str] = set()
        health_cache: dict[str, bool] = {}
        for attempt in range(1, max_attempts + 1):
            wf = self.wf_store.load(workflow_id)
            if wf.status == "cancelled":
                step.status = "cancelled"
                self._update_step(workflow_id, step)
                return

            tried_agents.add(step.agent)
            step.status = "running"
            step.attempts = attempt
            step.started_at = utc_now_iso()
            step.error = None
            self._update_step(workflow_id, step)
            self._log(
                self.wf_store.load(workflow_id),
                f"开始执行 [{step.id}] {step.title} → 派发给 {step.agent}（第 {attempt}/{max_attempts} 次尝试）",
            )

            full_prompt = self._build_step_prompt(wf, step)
            req = RunRequest(
                agent=step.agent,
                prompt=full_prompt,
                cwd=wf.cwd,
                sandbox=step.sandbox,  # type: ignore[arg-type]
                timeout_sec=600,
                title=f"[{wf.workflow_id[:12]}:{step.id}] {step.title}",
                dispatcher=f"Agent Host Autopilot ({wf.workflow_id})",
            )
            meta = self.runner.run_task(req)
            step.task_id = meta.task_id
            step.duration_ms = meta.duration_ms
            step.finished_at = utc_now_iso()
            step.final_response = meta.final_response
            step.summary_zh = reply_summary_zh(meta.final_response) if meta.final_response else meta.result_summary_zh

            if meta.status == "completed":
                step.status = "completed"
                step.error = None
                self._update_step(workflow_id, step)
                self._log(
                    self.wf_store.load(workflow_id),
                    f"✅ 步骤 [{step.id}] {step.title}（{step.agent}）已完成，耗时 {(meta.duration_ms or 0) / 1000:.1f}s",
                )
                return

            step.error = meta.error or f"子任务结束状态为 {meta.status}"
            if meta.status == "cancelled":
                step.status = "cancelled"
                self._update_step(workflow_id, step)
                return

            if _is_quota_error(step.error):
                fresh_wf = self.wf_store.load(workflow_id)
                global_policy = str(load_host_settings().get("quota_policy") or "ask")
                policy = "wait" if (fresh_wf.quota_policy == "wait" or global_policy == "wait") else (fresh_wf.quota_policy or global_policy)
                if policy in ("ask", "wait"):
                    step.status = "quota_paused"
                    self._update_step(workflow_id, step)
                    fresh_wf = self.wf_store.load(workflow_id)
                    self._pause_for_quota(
                        fresh_wf,
                        agent=step.agent,
                        error_text=step.error,
                        phase="step",
                        category=step.category,
                        step_id=step.id,
                        step_title=step.title,
                        task_id=step.task_id,
                        health_cache=health_cache,
                    )
                    return
                if attempt < max_attempts:
                    backup = _pick_failover_agent(step.agent, step.category, tried_agents, health_cache, step.difficulty)
                    if backup:
                        old_agent = step.agent
                        step.agent = backup
                        step.routing_note = f"{old_agent} 触发额度上限，Host 已自动切换至备用 Agent：{backup}"
                        self._update_step(workflow_id, step)
                        self._log(
                            self.wf_store.load(workflow_id),
                            f"⚠️ 步骤 [{step.id}] {old_agent} 触发额度上限，Host 自动故障转移至 {backup} 继续执行...",
                        )
                        if backup == "antigravity":
                            return self._execute_single_step(workflow_id, step_id)
                        continue

            if attempt < max_attempts:
                self._log(
                    self.wf_store.load(workflow_id),
                    f"⚠️ 步骤 [{step.id}] 第 {attempt} 次执行失败（{step.error[:120]}），Host 正在自动重试...",
                )
            else:
                step.status = "failed"
                self._update_step(workflow_id, step)
                self._log(
                    self.wf_store.load(workflow_id),
                    f"❌ 步骤 [{step.id}] {step.title} 最终失败：{step.error[:180]}",
                )

    def _update_step(self, workflow_id: str, step: WorkflowStep) -> None:
        wf = self.wf_store.load(workflow_id)
        for idx, existing in enumerate(wf.steps):
            if existing.get("id") == step.id:
                wf.steps[idx] = step.to_dict()
                break
        self.wf_store.save(wf)

    def _run_execution_phase(self, wf: WorkflowState) -> WorkflowState:
        wf.status = "running"
        self._log(
            wf,
            f"开始阶段 2：Host 全自动调度执行（最大并行数={wf.max_parallel}，失败自动重试={wf.max_retries}次）...",
        )

        while True:
            wf = self.wf_store.load(wf.workflow_id)
            if wf.status in ("cancelled", "awaiting_quota_decision", "waiting_for_quota", "awaiting_external_handoff"):
                return wf

            step_map = {s["id"]: s for s in wf.steps}
            pending = [s for s in wf.steps if s.get("status") == "pending"]
            if not pending:
                break

            # Mark steps whose upstream dependency failed/cancelled as skipped
            progressed_skip = False
            for s in pending:
                deps = s.get("depends_on") or []
                if any(step_map[d].get("status") in ("failed", "cancelled", "skipped")
                       and step_map[d].get("error") != USER_SKIPPED for d in deps):
                    s["status"] = "skipped"
                    s["error"] = "由于上游依赖步骤失败，已自动跳过"
                    progressed_skip = True
            if progressed_skip:
                self.wf_store.save(wf)
                continue

            ready = [
                s["id"]
                for s in pending
                if all(step_map[d].get("status") == "completed" or step_map[d].get("error") == USER_SKIPPED
                       for d in (s.get("depends_on") or []))
            ]
            if not ready:
                if any(s.get("status") in ("quota_paused", "awaiting_handoff") for s in wf.steps):
                    return self.wf_store.load(wf.workflow_id)
                wf.status = "failed"
                wf.error = "检测到循环依赖或无法满足的步骤依赖关系，已停止执行。"
                self._log(wf, wf.error)
                return wf

            # external_handoff is a single slot: never let parallel handoffs
            # overwrite each other's authorization and pending result.
            handoffs = [sid for sid in ready if step_map[sid].get("agent") in ("gemini_app", "antigravity")]
            wave = handoffs[:1] if handoffs else ready[: wf.max_parallel]
            if len(wave) == 1:
                handoff_state = self._execute_single_step(wf.workflow_id, wave[0])
                if handoff_state is not None:
                    return handoff_state
            else:
                self._log(wf, f"并行执行波次：{', '.join(wave)}")
                with ThreadPoolExecutor(max_workers=len(wave)) as pool:
                    futs = [pool.submit(self._execute_single_step, wf.workflow_id, sid) for sid in wave]
                    for fut in as_completed(futs):
                        fut.result()

        wf = self.wf_store.load(wf.workflow_id)
        if wf.status not in ("cancelled", "awaiting_quota_decision", "waiting_for_quota", "awaiting_external_handoff"):
            if any(s.get("status") in ("quota_paused", "awaiting_handoff") for s in wf.steps):
                return wf
            any_failed = any(
                s.get("status") == "failed"
                or (s.get("status") == "skipped" and s.get("error") != USER_SKIPPED)
                for s in wf.steps
            )
            wf.status = "failed" if any_failed else "completed"
            self.wf_store.save(wf)
        return wf

    def _finalize(self, wf: WorkflowState, start_perf: float) -> WorkflowState:
        final_status = wf.status
        wf = self.wf_store.load(wf.workflow_id)
        if final_status in (
            "completed",
            "failed",
            "cancelled",
            "awaiting_quota_decision",
            "awaiting_external_handoff",
        ):
            wf.status = final_status
        wf.worker_pid = None
        wf.duration_ms = int((time.perf_counter() - start_perf) * 1000)
        wf.final_summary_zh = format_workflow_summary_zh(wf)
        self.wf_store.save(wf)
        self.wf_store.write_report(wf.workflow_id, wf.final_summary_zh)
        return wf
