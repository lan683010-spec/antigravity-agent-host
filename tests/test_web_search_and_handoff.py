"""End-to-end Gemini web-search handoff & Antigravity gate tests.

All run data is written under a temporary runs root; the real `.agent-runs`
and the registered production runs roots are never touched.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import warnings

# Host workers are intentionally detached; dropping the Popen handle while the
# short-lived worker exits is expected and does not indicate a leaked child.
warnings.filterwarnings("ignore", category=ResourceWarning,
                        message="subprocess .* is still running")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentctl.core.quota import find_gemini_desktop_exe
from agentctl.core.store import RunStore
from agentctl.core.workflow import (
    WorkflowEngine,
    WorkflowStep,
    _antigravity_eligible,
    _handoff_title,
    _resolve_step_agent,
    load_role_routing,
)

ENV_KEYS = ("AGENTCTL_RUNS_DIR", "AGENTCTL_RUNS_ROOTS_FILE",
            "AGENT_HOST_GATE_RUNS_ROOTS", "PYTHONDONTWRITEBYTECODE")


class WebSearchAndHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-host-e2e-")
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.runs = base / "runs"
        self.runs.mkdir()
        self.index = base / "runs_roots.json"
        self.work = base / "work"
        self.work.mkdir()
        self.artifacts = base / "artifacts"
        self.artifacts.mkdir()
        self._saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        os.environ["AGENTCTL_RUNS_DIR"] = str(self.runs)
        os.environ["AGENTCTL_RUNS_ROOTS_FILE"] = str(self.index)
        os.environ["AGENT_HOST_GATE_RUNS_ROOTS"] = json.dumps([str(self.runs)])
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        self.engine = WorkflowEngine(RunStore(self.runs))

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def create_handoff_workflow(self, agent: str, category: str, difficulty: str = "normal"):
        wf = self.engine.create_workflow(
            goal="验证外部 Agent 交接与后续自动续跑",
            cwd=str(self.work),
            auto_execute=True,
        )
        step = WorkflowStep(
            id="step_1",
            title="待交接子任务",
            category=category,
            difficulty=difficulty,
            agent=agent,
            sandbox="read-only",
            prompt="请完成分配的子任务并给出结论。",
            acceptance="返回可复核的结论。",
        )
        wf.steps = [step.to_dict()]
        wf.status = "running"
        self.engine.wf_store.save(wf)
        self.engine._execute_single_step(wf.workflow_id, "step_1")
        return self.engine.wf_store.load(wf.workflow_id)

    def gate(self, plugin: Path, name: str, args: dict) -> dict:
        payload = {
            "hookEventName": "PreToolUse",
            "cwd": str(self.work),
            "artifactDirectoryPath": str(self.artifacts),
            "toolCall": {"id": "e2e", "name": name, "args": args},
        }
        env = dict(
            os.environ,
            PLUGIN_ROOT=str(plugin),
            PYTHONDONTWRITEBYTECODE="1",
            AGENT_HOST_GATE_RUNS_ROOTS=json.dumps([str(self.runs)]),
        )
        proc = subprocess.run(
            [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c",
             "python -B -S hooks/autopilot_gate.py"],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            cwd=plugin,
            env=env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.decode("utf-8"))

    def make_gate_plugin(self) -> Path:
        plugin = Path(self.temp.name) / "gate-plugin"
        (plugin / "hooks").mkdir(parents=True)
        (plugin / "hooks/autopilot_gate.py").write_bytes(
            (ROOT / "hooks/autopilot_gate.py").read_bytes()
        )
        (plugin / "host_settings.json").write_text(
            json.dumps({"autopilot_enabled": True, "quota_policy": "wait"}, ensure_ascii=False),
            encoding="utf-8",
        )
        return plugin

    def test_real_desktop_detection_and_web_search_routing(self):
        exe = find_gemini_desktop_exe()
        self.assertIsNotNone(exe, "Gemini.exe should be detected on this machine")
        assert exe is not None
        self.assertTrue(exe.is_file())
        self.assertEqual(exe.name.lower(), "gemini.exe")
        agent, note = _resolve_step_agent(
            "web_search", "normal", "gemini", load_role_routing(), {}
        )
        self.assertEqual(agent, "gemini_app")
        self.assertIn("gemini_app", note or "")
        self.assertIn("联网搜索", _handoff_title("gemini_app", "web_search"))
        self.assertIn("资料调研", _handoff_title("gemini_app", "research"))
        self.assertIn("编程", _handoff_title("gemini_app", "coding"))
        self.assertIn("审查", _handoff_title("gemini_app", "review"))
        self.assertIn("文本", _handoff_title("gemini_app", "text"))
        self.assertIn("反重力", _handoff_title("antigravity", "text"))

    def test_web_search_handoff_complete_async(self):
        wf = self.create_handoff_workflow("gemini_app", "web_search")
        self.assertEqual(wf.status, "awaiting_external_handoff")
        self.assertIsNone(wf.worker_pid)
        handoff = wf.external_handoff or {}
        self.assertEqual(handoff.get("agent"), "gemini_app")
        self.assertEqual(handoff.get("category"), "web_search")
        prompt_file = Path(handoff["prompt_file"])
        self.assertTrue(prompt_file.is_file())
        body = prompt_file.read_text(encoding="utf-8")
        self.assertIn("联网搜索", body)
        self.assertIn("来源链接", body)
        self.assertNotIn("Task 模式（远程电脑沙箱）", body)

        returned = "检索结论：已核对官方文档；来源：https://example.com/docs（2026-12-05）"
        self.engine.complete_external_handoff_async(wf.workflow_id, returned)
        final = self.engine.wait_for_workflow(wf.workflow_id, wait_sec=30)
        self.assertEqual(final.status, "completed")
        self.assertIsNone(final.external_handoff)
        step = next(s for s in final.steps if s["id"] == "step_1")
        self.assertEqual(step["status"], "completed")
        self.assertEqual(step["final_response"], returned)
        report = self.runs / "_workflows" / wf.workflow_id / "report.md"
        self.assertTrue(report.is_file())
        self.assertIn("completed", report.read_text(encoding="utf-8"))

    def test_web_search_fallback_async(self):
        wf = self.create_handoff_workflow("gemini_app", "web_search")
        self.engine.fallback_external_handoff_async(wf.workflow_id, target_agent="mock")
        final = self.engine.wait_for_workflow(wf.workflow_id, wait_sec=60)
        self.assertEqual(final.status, "completed")
        step = next(s for s in final.steps if s["id"] == "step_1")
        self.assertEqual(step["agent"], "mock")
        self.assertEqual(step["status"], "completed")
        self.assertIn("备用 Agent", step.get("routing_note") or "")
        self.assertIn("[MOCK:run]", step.get("final_response") or "")

    def test_antigravity_controlled_participation(self):
        self.assertTrue(_antigravity_eligible("text", "normal"))
        self.assertTrue(_antigravity_eligible("web_search", "easy"))
        self.assertTrue(_antigravity_eligible("coding", "easy"))
        self.assertFalse(_antigravity_eligible("coding", "normal"))
        self.assertFalse(_antigravity_eligible("testing", "easy"))
        self.assertFalse(_antigravity_eligible("deep_research", "easy"))

        wf = self.create_handoff_workflow("antigravity", "text")
        self.assertEqual(wf.status, "awaiting_external_handoff")
        handoff = wf.external_handoff or {}
        self.assertEqual(handoff.get("agent"), "antigravity")
        body = Path(handoff["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("反重力受控轻量步骤", body)
        self.assertIn("不得修改插件", body)
        self.assertIn("禁止项目终端命令", body)

        rejected = self.create_handoff_workflow("antigravity", "testing", "hard")
        step = next(s for s in rejected.steps if s["id"] == "step_1")
        self.assertEqual(step["status"], "failed")
        self.assertIn("反重力", step.get("error") or "")
        self.assertIsNone(rejected.external_handoff)

    def test_antigravity_gate_authorization_is_workflow_bound(self):
        wf = self.create_handoff_workflow("antigravity", "text")
        plugin = self.make_gate_plugin()
        allowed = self.gate(plugin, "write_file", {
            "TargetFile": str(self.work / "gate-ok.md"),
            "Content": "轻量结果",
            "toolSummary": "写入受控轻量结果",
        })
        self.assertEqual(allowed["decision"], "deny")
        workflow_json = self.runs / "_workflows" / wf.workflow_id / "workflow.json"
        self.assertEqual(
            self.gate(plugin, "write_file", {"TargetFile": str(workflow_json), "Content": "{}"})["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate(plugin, "write_file", {
                "TargetFile": str(self.work / ".." / "outside.md"), "Content": "x"})["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate(plugin, "run_command", {"CommandLine": "python build.py"})["decision"],
            "deny",
        )
        self.assertEqual(
            self.gate(plugin, "invoke_subagent", {"TypeName": "self"})["decision"],
            "deny",
        )
        watcher = self.gate(plugin, "run_command", {
            "CommandLine": f"Set-Location '{plugin}'; python -m agentctl wait {wf.workflow_id} --timeout 0", "cwd": str(plugin),
            "toolSummary": "守望 antigravity 交接",
            "NotificationTimeoutSeconds": 30,
        })
        self.assertEqual(watcher["decision"], "allow")

        self.engine.complete_external_handoff_async(wf.workflow_id, "受控轻量步骤已完成")
        final = self.engine.wait_for_workflow(wf.workflow_id, wait_sec=30)
        self.assertEqual(final.status, "completed")
        after = self.gate(plugin, "write_file", {
            "TargetFile": str(self.work / "gate-after.md"), "Content": "x"})
        self.assertEqual(after["decision"], "deny")

    def test_routing_and_docs_are_consistent(self):
        routing_file = ROOT / "routing.json"
        routing = json.loads(routing_file.read_text(encoding="utf-8")) if routing_file.is_file() else load_role_routing()
        self.assertIn(routing["web_search"], ("gemini_app", "gemini"))
        self.assertEqual(routing["research"], "gemini")
        self.assertEqual(routing["text"], "gemini")
        self.assertIn(routing["coding"], ("auto", "gemini_app", "gemini", "kimi", "cursor", "codex"))
        self.assertIn(routing["review"], ("auto", "gemini_app", "gemini", "kimi", "cursor", "codex"))
        for relative in ("rules/AGENTS.md", "skills/agent-host/SKILL.md"):
            text = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn("gemini_app", text)
            self.assertIn("antigravity", text)
            self.assertIn("web_search", text)
            self.assertNotIn("Users\\lenovo", text)
            self.assertNotIn("????", text)
        for relative in ("sidecars/agent_host_board/index.html", "bin/app.html"):
            html = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn("跟随默认策略", html)
            self.assertIn("handoffTitle", html)
            self.assertNotIn("等待 Gemini 应用端回传", html)
            self.assertNotIn("改用本地 CLI 执行", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
