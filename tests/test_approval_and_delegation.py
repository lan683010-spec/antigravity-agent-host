"""Automated tests for Main-Agent delegation, complex-task approval, update_plan, and Option-A gate authorization."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROBE = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe") + " /d /c "

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentctl.core import quota as qmod
from agentctl.core.runner import AgentRunner
from agentctl.core.store import RunStore
from agentctl.core.workflow import (
    WorkflowEngine,
    is_complex_workflow,
    should_require_approval,
)
from bin.agent_host_mcp import handle_tool_call


class ApprovalAndDelegationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-host-approval-")
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.runs = base / "runs"
        self.runs.mkdir()
        self.work = base / "work"
        self.work.mkdir()
        self.artifacts = base / "artifacts"
        self.artifacts.mkdir()
        self.plugin = base / "plugin"
        (self.plugin / "hooks").mkdir(parents=True)
        (self.plugin / "hooks/autopilot_gate.py").write_bytes(
            (ROOT / "hooks/autopilot_gate.py").read_bytes()
        )
        (self.plugin / "host_settings.json").write_text(
            json.dumps({"autopilot_enabled": True, "approval_mode": "complex", "quota_policy": "ask"}),
            encoding="utf-8",
        )
        self._orig_settings_fn = qmod.host_settings_path
        self._orig_quota_fn = qmod.quota_state_path
        qmod.host_settings_path = lambda: self.plugin / "host_settings.json"
        qmod.quota_state_path = lambda: self.plugin / "quota_state.json"
        registry = patch.dict(os.environ, AGENTCTL_RUNS_ROOTS_FILE=str(base / "index.json"),
                              AGENTCTL_RUNS_DIR=str(self.runs), PYTHONDONTWRITEBYTECODE="1")
        registry.start()
        self.addCleanup(registry.stop)
        settings_path = patch("agentctl.core.workflow.host_settings_path", return_value=self.plugin / "host_settings.json")
        settings_path.start()
        self.addCleanup(settings_path.stop)
        self.store = RunStore(self.runs)
        self.runner = AgentRunner(self.store)
        self.engine = WorkflowEngine(self.store)

    def tearDown(self):
        qmod.host_settings_path = self._orig_settings_fn
        qmod.quota_state_path = self._orig_quota_fn

    def gate(self, name: str, args: dict, *, cwd: Path | None = None) -> dict:
        payload = {
            "hookEventName": "PreToolUse",
            "cwd": str(cwd or self.work),
            "artifactDirectoryPath": str(self.artifacts),
            "toolCall": {"id": "ap-test", "name": name, "args": args},
        }
        env = dict(
            os.environ,
            PLUGIN_ROOT=str(self.plugin),
            PYTHONDONTWRITEBYTECODE="1",
            AGENT_HOST_GATE_RUNS_ROOTS=json.dumps([str(self.runs)]),
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-S", "hooks/autopilot_gate.py"],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            cwd=self.plugin,
            env=env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.decode("utf-8"))

    def test_model_cannot_commit_approval_or_change_policy(self):
        for args in ({"action": "approve"}, {"action": "set_settings", "autopilot_enabled": False},
                     {"action": "update_plan", "approve_after_update": True}):
            with self.subTest(args=args), self.assertRaises(PermissionError):
                handle_tool_call("control_auto_workflow", args, self.store, self.runner)
            self.assertEqual(self.gate("control_auto_workflow", args)["decision"], "deny")
        for name in ("panel_workflow_control", "mcp__orchestrator__panel_workflow_control"):
            self.assertEqual(self.gate(name, {"action": "approve"})["decision"], "deny")
        self.assertEqual(self.gate("call_mcp_tool", {
            "ServerName": "orchestrator", "ToolName": "panel_workflow_control",
            "Arguments": {"action": "approve"},
        })["decision"], "deny")
        self.assertEqual(self.gate("write_file", {"path": str(self.artifacts / "note.md")})["decision"], "deny")

    def test_plan_validation_and_revision_conflict(self):
        for steps in ([], [{"id": "a"}, {"id": "a"}], [{"id": "../a"}],
                      [{"id": "a", "depends_on": ["a"]}], [{"id": "a", "depends_on": ["missing"]}]):
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                self.engine.create_workflow(goal="审核", cwd=str(self.work), planned_steps=steps)
        wf = self.engine.create_workflow(goal="审核", cwd=str(self.work), approval_mode="always",
                                         default_sandbox="read-only", planned_steps=[{"id": "s", "agent": "mock"}])
        wid = wf.workflow_id
        for change in ({"id": "unknown", "title": "x"}, {"id": "s", "sandbox": "workspace-write"}):
            with self.assertRaises(ValueError):
                self.engine.update_plan_steps(wid, step_updates=[change])
        self.engine.update_plan_steps(wid, expected_revision=0, plan_summary_zh="新方案")
        with self.assertRaises(ValueError):
            self.engine.update_plan_steps(wid, expected_revision=0, plan_summary_zh="旧方案", approve_after_update=True)
        with self.assertRaises(RuntimeError):
            self.engine.retry_failed_async(wid)
        self.assertEqual(self.engine.run_workflow_worker(wid, mode="execute").status, "awaiting_approval")
        with self.assertRaises(ValueError):
            self.engine.wf_store.delete_workflow("../outside")

    def test_complexity_and_approval_mode_detection(self):
        simple = [{"id": "s1", "title": "查文档", "category": "research", "difficulty": "easy", "agent": "gemini", "sandbox": "read-only"}]
        self.assertFalse(is_complex_workflow(simple)[0])
        self.assertFalse(should_require_approval("complex", None, simple)[0])
        self.assertTrue(should_require_approval("always", None, simple)[0])
        self.assertTrue(should_require_approval("complex", False, simple)[0])

        multi = [
            {"id": "s1", "title": "深度研究", "category": "deep_research", "difficulty": "hard", "agent": "codex", "sandbox": "read-only"},
            {"id": "s2", "title": "普通编程", "category": "coding", "difficulty": "normal", "agent": "gemini_app", "sandbox": "workspace-write"},
        ]
        self.assertTrue(is_complex_workflow(multi)[0])
        self.assertTrue(should_require_approval("complex", None, multi)[0])
        self.assertFalse(should_require_approval("never", None, multi)[0])

        agy_coding = [{"id": "s1", "title": "主控改代码", "category": "coding", "difficulty": "normal", "agent": "antigravity", "sandbox": "workspace-write"}]
        self.assertTrue(is_complex_workflow(agy_coding)[0])
        self.assertTrue(should_require_approval("never", None, agy_coding)[0])

    def test_planned_steps_pauses_complex_and_update_plan_in_place(self):
        steps = [
            {
                "id": "step_1",
                "title": "深度机理调研",
                "category": "deep_research",
                "difficulty": "hard",
                "agent": "codex",
                "sandbox": "read-only",
                "depends_on": [],
                "prompt": "深度分析核心算法方案",
                "acceptance": "给出方案对比",
            },
            {
                "id": "step_2",
                "title": "普通模块编码与验证",
                "category": "coding",
                "difficulty": "normal",
                "agent": "gemini_app",
                "sandbox": "workspace-write",
                "depends_on": ["step_1"],
                "prompt": "实现模块并跑通单测",
                "acceptance": "测试全部通过",
            },
        ]
        wf = self.engine.start_workflow_async(
            goal="完成复杂调研加编码任务",
            cwd=str(self.work),
            planned_steps=steps,
            plan_summary_zh="主控评估为复杂任务：先 Codex 深度研究，再交由 Gemini 应用端实现验证。",
        )
        self.assertEqual(wf.status, "awaiting_approval")
        self.assertEqual(wf.planner_agent, "antigravity")
        self.assertFalse(wf.approved_by_user)
        self.assertIn("任务分工审批单", wf.final_summary_zh or "")
        self.assertIn("step_1", wf.final_summary_zh or "")

        # Edit plan in place: skip step_1, reassign step_2 to mock, approve & execute!
        spawned = []
        self.engine._spawn_worker = lambda wid, mode="full": spawned.append((wid, mode))
        wf_upd = self.engine.update_plan_steps(
            wf.workflow_id,
            step_updates=[
                {"id": "step_1", "skipped": True},
                {"id": "step_2", "agent": "mock", "sandbox": "read-only"},
            ],
            approve_after_update=True,
        )
        self.assertTrue(wf_upd.approved_by_user)
        self.assertEqual(wf_upd.status, "running")
        self.assertEqual(spawned, [(wf.workflow_id, "execute")])
        # step_1 was user-skipped at approval, so step_2 should still execute and workflow should complete!
        wf_done = self.engine.run_workflow_worker(wf.workflow_id, mode="execute")
        self.assertEqual(wf_done.status, "completed")
        self.assertEqual(wf_done.steps[0]["status"], "skipped")
        self.assertEqual(wf_done.steps[1]["status"], "completed")

    def test_option_a_approval_scoped_gate_authorization_and_revocation(self):
        # Before approval: write & terminal are denied
        self.assertEqual(
            self.gate("write_file", {"TargetFile": str(self.work / "app.py"), "Content": "x"})["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate("run_command", {"CommandLine": PROBE + "if exist app.py echo present", "cwd": str(self.work)})["decision"],
            "deny",
        )

        # Create complex workflow with antigravity normal coding step -> pauses awaiting_approval
        wf = self.engine.start_workflow_async(
            goal="主控参与编码与验证",
            cwd=str(self.work),
            planned_steps=[
                {
                    "id": "step_1",
                    "title": "主控实现并跑单测",
                    "category": "coding",
                    "difficulty": "normal",
                    "agent": "antigravity",
                    "sandbox": "workspace-write",
                    "depends_on": [],
                    "prompt": "实现功能并运行单元测试验证",
                    "acceptance": "测试全部通过",
                }
            ],
        )
        self.assertEqual(wf.status, "awaiting_approval")
        # Still denied while awaiting approval!
        self.assertEqual(
            self.gate("write_file", {"TargetFile": str(self.work / "app.py"), "Content": "x"})["decision"],
            "deny",
        )

        # User approves -> step enters awaiting_external_handoff with approved_by_user=True
        self.engine._spawn_worker = lambda wid, mode="full": None
        self.engine.approve_and_execute_async(wf.workflow_id)
        wf_handoff = self.engine.run_workflow_worker(wf.workflow_id, mode="execute")
        self.assertEqual(wf_handoff.status, "awaiting_external_handoff")
        self.assertTrue(wf_handoff.approved_by_user)
        self.assertTrue((wf_handoff.external_handoff or {}).get("approved_by_user"))

        # Now scoped workspace write AND workspace verification command are ALLOWED!
        self.assertEqual(
            self.gate("write_file", {"TargetFile": str(self.work / "app.py"), "Content": "print(1)"})["decision"],
            "allow",
        )
        self.assertEqual(
            self.gate("run_command", {"CommandLine": PROBE + "if exist app.py echo present", "cwd": str(self.work)})["decision"],
            "allow",
        )
        self.assertEqual(self.gate("view_file", {"AbsolutePath": str(self.work / "app.py")})["decision"], "allow")
        self.assertEqual(self.gate("view_file", {"AbsolutePath": str(self.plugin / "hooks.json")})["decision"], "deny")
        for command in ("python -m unittest", "Set-Location ..", "pwsh -EncodedCommand",
                        "$env:HOME", "cmd", "Get-Location; Get-Location"):
            with self.subTest(command=command):
                self.assertEqual(self.gate("run_command", {"CommandLine": command})["decision"], "deny")
        for key in ("env", "environment", "shell", "script"):
            self.assertEqual(self.gate("run_command", {
                "CommandLine": PROBE + "cd", key: {}
            })["decision"], "deny")
        for key in ("workflow.json", "hooks.json"):
            self.assertEqual(self.gate("write_file", {"TargetFile": str(self.work / key)})["decision"], "deny")
        # Out-of-bounds paths, plugin dir, settings/gate tampering STAY DENIED!
        self.assertEqual(
            self.gate("write_file", {"TargetFile": str(self.plugin / "host_settings.json"), "Content": "{}"})["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate("write_file", {"TargetFile": str(self.work / ".." / "escape.py"), "Content": "x"})["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate("run_command", {"CommandLine": "python -m agentctl settings set --autopilot off", "cwd": str(self.work)})["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate("run_command", {"CommandLine": f"type {self.plugin}\\host_settings.json", "cwd": str(self.work)})["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate("run_command", {"CommandLine": PROBE + "if exist app.py echo present", "cwd": str(self.plugin)})["decision"],
            "deny",
        )

        # Check each independent source of authority, including a forged state with both booleans.
        state_path = self.runs / "_workflows" / wf.workflow_id / "workflow.json"
        original = state_path.read_text(encoding="utf-8")
        for level in ("workflow", "handoff"):
            data = json.loads(original)
            (data if level == "workflow" else data["external_handoff"])["approved_by_user"] = False
            state_path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(self.gate("write_file", {"path": str(self.work / "app.py")})["decision"], "deny")
        state_path.write_text(original, encoding="utf-8")
        receipt = next((self.plugin / ".handoff-grants").glob("*.json"))
        held = receipt.with_suffix(".held")
        receipt.rename(held)
        self.assertEqual(self.gate("write_file", {"path": str(self.work / "app.py")})["decision"], "deny")
        held.rename(receipt)

        # Complete handoff -> authorization IMMEDIATELY revoked!
        self.engine.complete_external_handoff_async(wf.workflow_id, "已完成实现且全部测试通过")
        self.assertEqual(self.gate("write_file", {"TargetFile": str(self.work / "late.py")})["decision"], "deny")
        wf_final = self.engine.run_workflow_worker(wf.workflow_id, mode="execute")
        self.assertEqual(wf_final.status, "completed")
        self.assertEqual(
            self.gate("write_file", {"TargetFile": str(self.work / "after.py"), "Content": "x"})["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate("run_command", {"CommandLine": PROBE + "if exist app.py echo present", "cwd": str(self.work)})["decision"],
            "deny",
        )

    def test_approved_read_only_handoff_and_duplicate_completion(self):
        wf = self.engine.create_workflow(goal="只读核查", cwd=str(self.work), approval_mode="always",
            planned_steps=[{"agent": "antigravity", "category": "text", "sandbox": "read-only"}])
        with patch.object(self.engine, "_spawn_worker"), patch(
                "agentctl.core.workflow._list_available_backups", return_value=[]):
            self.engine.approve_and_execute_async(wf.workflow_id)
            self.engine.run_workflow_worker(wf.workflow_id)
            path = {"TargetFile": str(self.work / "note.txt")}
            self.assertEqual(self.gate("view_file", path)["decision"], "allow")
            self.assertEqual(self.gate("write_file", path)["decision"], "deny")
            self.assertEqual(self.gate("run_command", {"CommandLine": PROBE + "cd"})["decision"], "deny")
            self.engine.complete_external_handoff_async(wf.workflow_id, "完成")
            with self.assertRaises(RuntimeError):
                self.engine.complete_external_handoff_async(wf.workflow_id, "重复")

    def test_planner_dag_and_duplicate_approval(self):
        wf = self.engine.create_workflow(goal="规划", cwd=str(self.work), routing_overrides={"planner": "mock"})
        plan = {"steps": [{"id": "one", "agent": "mock"}, {"id": "two", "agent": "mock", "depends_on": ["one"]}]}
        response = SimpleNamespace(task_id="planner", status="completed", final_response=json.dumps(plan))
        with patch.object(self.engine.runner, "run_task", return_value=response), patch(
                "agentctl.core.workflow._resolve_step_agent", return_value=("mock", "mock planner")):
            wf = self.engine.run_workflow_worker(wf.workflow_id)
        self.assertEqual(wf.status, "awaiting_approval")
        self.assertEqual(wf.steps[1]["depends_on"], ["one"])

        def approve(_):
            try:
                return self.engine.approve_and_execute_async(wf.workflow_id).status
            except RuntimeError:
                return "rejected"

        with patch.object(self.engine, "_spawn_worker") as spawn, ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(approve, range(2)), ["running", "rejected"])
            spawn.assert_called_once_with(wf.workflow_id, mode="execute")

    def test_initial_skip_and_lightweight_execution(self):
        wf = self.engine.create_workflow(goal="跳过可选步骤", cwd=str(self.work), planned_steps=[
            {"id": "optional", "agent": "mock", "skipped": True},
            {"id": "work", "agent": "mock", "category": "text", "depends_on": ["optional"]},
        ])
        self.assertTrue(wf.auto_execute)
        self.assertFalse(wf.approved_by_user)
        done = self.engine.run_workflow_worker(wf.workflow_id)
        self.assertEqual(done.status, "completed")
        self.assertEqual([s["status"] for s in done.steps], ["skipped", "completed"])

    def test_shared_panel_explanations_and_draft_lifecycle(self):
        import re
        pages = [(ROOT / path).read_text(encoding="utf-8") for path in (
            "bin/app.html", "sidecars/agent_host_board/index.html")]
        def explanation(page):
            start = page.index("// Keep the self-contained")
            return re.split(r"  (?:const|let) state = ", page[start:], maxsplit=1)[0]
        self.assertEqual(explanation(pages[0]), explanation(pages[1]))
        for page in pages:
            helpers = page[page.index("  function getApprovalDraft"):page.index("  function renderApprovalCard")]
            script = helpers + """
                const assert = require('node:assert/strict');
                const state = {approvalDrafts: Object.create(null), workflows: []};
                const wf = {workflow_id: 'wf', status: 'awaiting_approval', plan_revision: 1,
                    steps: [{id: '__proto__', agent: 'mock', sandbox: 'read-only'}]};
                state.workflows = [wf];
                const draft = getApprovalDraft(wf);
                draft.__proto__.agent = 'codex';
                pruneApprovalDrafts();
                assert.equal(getApprovalDraft(wf).__proto__.agent, 'codex');
                wf.plan_revision++;
                pruneApprovalDrafts();
                assert.equal(getApprovalDraft(wf).__proto__.agent, 'mock');
                wf.status = 'completed';
                pruneApprovalDrafts();
                assert.equal(state.approvalDrafts.wf, undefined);
            """
            subprocess.run(["node", "-"], input=script, text=True, check=True, capture_output=True)

    def test_mcp_approval_mode_settings_and_update_plan(self):
        res_set = handle_tool_call(
            "panel_workflow_control",
            {"action": "set_settings", "approval_mode": "always"},
            self.store,
            self.runner,
        )
        self.assertEqual(res_set["structuredContent"]["hostSettings"]["approval_mode"], "always")
        res_start = handle_tool_call(
            "start_auto_workflow",
            {
                "goal": "单步测试",
                "cwd": str(self.work),
                "planned_steps": [
                    {
                        "id": "s1",
                        "title": "资料检索",
                        "category": "research",
                        "difficulty": "easy",
                        "agent": "gemini",
                        "sandbox": "read-only",
                        "depends_on": [],
                        "prompt": "检索文档",
                        "acceptance": "返回摘要",
                    }
                ],
            },
            self.store,
            self.runner,
        )
        wf_data = res_start["structuredContent"]["selectedWorkflow"]
        self.assertEqual(wf_data["status"], "awaiting_approval")

        res_upd = handle_tool_call(
            "control_auto_workflow",
            {
                "action": "update_plan",
                "workflow_id": wf_data["workflow_id"],
                "step_updates": [{"id": "s1", "agent": "kimi"}],
                "approve_after_update": False,
            },
            self.store,
            self.runner,
        )
        self.assertEqual(res_upd["structuredContent"]["selectedWorkflow"]["steps"][0]["agent"], "kimi")


if __name__ == "__main__":
    unittest.main(verbosity=2)
