"""Windows integration tests; never execute the requested project commands."""

import importlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@unittest.skipUnless(os.name == "nt", "Requires the real Windows cmd /c hook chain")
class GateTests(unittest.TestCase):
    timings = []
    calls = 0

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-host-gate-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "plugin"
        (self.root / "hooks").mkdir(parents=True)
        (self.root / "hooks/autopilot_gate.py").write_bytes((ROOT / "hooks/autopilot_gate.py").read_bytes())
        self.artifacts = Path(self.temp.name) / "artifacts"
        self.artifacts.mkdir()
        self.runs = Path(self.temp.name) / "runs"
        self.runs.mkdir()
        self.settings(True)

    def settings(self, enabled):
        (self.root / "host_settings.json").write_text(json.dumps({
            "autopilot_enabled": enabled, "quota_policy": "wait"}), encoding="utf-8")

    def invoke(self, name="read_file", args=None, event="PreToolUse", root=None, raw=None):
        root = root or self.root
        payload = {"hookEventName": event, "cwd": str(getattr(self, "session", root)),
                   "artifactDirectoryPath": str(self.artifacts),
                   "toolCall": {"id": "test", "name": name, "args": args or {}}}
        env = dict(os.environ, PLUGIN_ROOT=str(root), PYTHONDONTWRITEBYTECODE="1",
                   AGENT_HOST_GATE_RUNS_ROOTS=json.dumps([str(self.runs)]))
        start = time.perf_counter()
        proc = subprocess.run([os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c",
                               "python -B -S hooks/autopilot_gate.py"],
                              input=raw if raw is not None else json.dumps(payload).encode("utf-8"),
                              capture_output=True, cwd=root, env=env, timeout=5)
        self.timings.append((time.perf_counter() - start) * 1000)
        type(self).calls += 1
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout.decode("utf-8"))
        self.assertIsInstance(result, dict)
        self.assertFalse((root / "hooks/__pycache__").exists())
        return result

    def decision(self, expected, name, args=None, **kwargs):
        result = self.invoke(name, args, **kwargs)
        self.assertEqual(result["decision"], expected, (name, args, result))
        if expected == "deny":
            self.assertIn("Autopilot", result["reason"])
            self.assertIn("start_auto_workflow", result["reason"])

    def test_workspace_writes_and_terminal_aliases(self):
        for name in ["edit_file", "write_file", "write_to_file", "replace_file_content",
                     "multi_replace_file_content", "create_file", "delete_file", "apply_patch",
                     "shell", "bash", "exec", "execute_python", "run_command", "send_command_input",
                     "functions.edit_file", "new_unknown_tool"]:
            with self.subTest(name=name):
                self.decision("deny", name, {"TargetFile": str(self.root / "code.py"),
                                             "CommandLine": "python build.py"})

    def test_read_only_planning_and_mcp(self):
        for name in ["read_file", "view_file", "list_dir", "grep_search", "find_by_name",
                     "mcp__orchestrator__inspect_auto_workflow",
                     "mcp__agent-host_orchestrator__check_agents_health",
                     "mcp_agent-host_orchestrator_start_auto_workflow",
                     "ask_question", "update_steps",
                     "update_focus", "manage_task", "search_web", "start_auto_workflow",
                     "dispatch_agent_task", "inspect_auto_workflow"]:
            with self.subTest(name=name):
                self.decision("allow", name)
        for server in ("orchestrator", "agent-host_orchestrator"):
            self.decision("allow", "call_mcp_tool", {
                "ServerName": server, "ToolName": "check_agents_health", "Arguments": {}})
            self.decision("allow", "call_mcp_tool", {
                "ServerName": server, "ToolName": "control_auto_workflow",
                "Arguments": {"action": "get_settings"}})
            self.decision("deny", "call_mcp_tool", {
                "ServerName": server, "ToolName": "control_auto_workflow",
                "Arguments": {"action": "set_settings", "autopilot_enabled": False}})
            self.decision("deny", "call_mcp_tool", {
                "ServerName": server, "ToolName": "control_auto_workflow",
                "Arguments": {"action": "approve", "workflow_id": "wf-1"}})
        self.decision("deny", "call_mcp_tool", {
            "ServerName": "other_mcp", "ToolName": "check_agents_health", "Arguments": {}})

    def test_valid_watcher(self):
        for prefix in ["", f"Set-Location '{self.root}'; ", f'cd "{self.root}"; ',
                       f'Set-Location -LiteralPath "{self.root}"; ', f'cd /d "{self.root}"; ']:
            with self.subTest(prefix=prefix):
                self.decision("allow", "run_command", {"CommandLine": prefix +
                    "python -m agentctl wait wf-1 --timeout 0", "WaitMsBeforeAsync": 500, "IsDaemon": False})
        self.decision("allow", "run_command", {"CommandLine": "python -m agentctl wait wf-1"})
        # Antigravity 2.0 always sends toolSummary and may add NotificationTimeoutSeconds.
        self.decision("allow", "run_command", {
            "CommandLine": f"Set-Location '{self.root}'; python -m agentctl wait wf-1 --timeout 0",
            "WaitMsBeforeAsync": 500,
            "IsDaemon": False,
            "toolSummary": "启动后台守望，等待工作流完成",
            "NotificationTimeoutSeconds": 30,
        })
        self.decision("allow", "run_command", {
            "CommandLine": "python -m agentctl wait wf-1",
            "ToolSummary": "后台守望",
            "NotificationTimeoutSeconds": 5,
        })
        # Exact installed path from the request, read-only access to real settings.
        self.decision("allow", "run_command", {"CommandLine":
            f"Set-Location '{ROOT}'; python -m agentctl wait wf-1 --timeout 0"}, root=ROOT)

    def test_command_injection_and_self_disable(self):
        base = "python -m agentctl wait wf-1"
        commands = ["python build.py", base + "; python evil.py", base + " && python evil.py",
                    base + " || python evil.py", base + " | python evil.py", base + " & python evil.py",
                    base + " $(python evil.py)", base + " `python evil.py`", base + " > code.py",
                    base + "\npython evil.py", base + "\rpython evil.py", base + " %EVIL%",
                    base + " !EVIL!", base + " ^& python evil.py", base + ";",
                    'python -m agentctl wait "wf-1; python evil.py"',
                    "python -m agentctl settings set --autopilot off",
                    "python -c 'evil()'", "python -m agentctl.evil wait wf-1",
                    f"cd '{self.artifacts}'; " + base, base + f"; cd '{self.root}'",
                    "python -m agentctl wait ../outside", 'python -m agentctl wait "wf-1',
                    'python -m agentctl wait "wf-1"evil', base + " --timeout $(evil)"]
        for command in commands:
            with self.subTest(command=command):
                self.decision("deny", "run_command", {"CommandLine": command})
        self.decision("deny", "run_command", {"CommandLine": base, "Env": {"PYTHONPATH": "evil"}})
        self.decision("deny", "run_command", {"CommandLine": base, "Cwd": str(self.artifacts)})

    def test_approved_workspace_paths(self):
        self.work = self.artifacts
        self.handoff_state(work=self.artifacts)
        self.session = self.artifacts
        for key in ["TargetFile", "path", "file_path", "AbsolutePath", "FileName"]:
            self.decision("allow", "write_file", {key: str(self.artifacts / "说明.md"), "Content": "ok"})
        for path in [self.artifacts / "../evil.py", Path(str(self.artifacts) + "-other") / "x.md",
                     self.artifacts, self.artifacts / "x.md:evil", self.artifacts / "bad. /x",
                     Path("C:relative.md"), Path(r"\\?\C:\evil.md")]:
            with self.subTest(path=str(path)):
                self.decision("deny", "write_file", {"path": str(path)})
        self.decision("deny", "write_file", {})
        self.decision("deny", "write_file", {"path": str(self.artifacts / "ok.md"),
                                               "destinationPath": str(self.root / "evil.py")})
        self.decision("deny", "apply_patch", {"path": str(self.artifacts / "ok.md"), "patch": "evil"})
        self.decision("deny", "edit_file", {"path": str(self.artifacts / "ok.md"),
                                             "edits": [{"file_path": str(self.root / "evil.py")}]})
        self.decision("deny", "write_file", {"path": str(self.artifacts / "NUL.md")})
        self.decision("allow", "multi_replace_file_content", {
            "TargetFile": str(self.artifacts / "ok.md"),
            "ReplacementChunks": [{"TargetContent": "before", "ReplacementContent": "after"}]})
        self.decision("allow", "write_file", {"path": "../artifacts/relative.md"})

    def test_hardlink_and_junction_escape(self):
        self.handoff_state(work=self.artifacts)
        self.session = self.artifacts
        outside = self.root / "outside.md"
        outside.write_text("unchanged", encoding="utf-8")
        hardlink = self.artifacts / "hard.md"
        os.link(outside, hardlink)
        self.decision("deny", "write_file", {"path": str(hardlink)})
        junction = self.artifacts / "escape"
        proc = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(self.root)],
                              capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        try:
            self.decision("deny", "write_file", {"path": str(junction / "outside.md")})
        finally:
            os.rmdir(junction)  # Remove just the temporary junction, never its target.
        self.assertEqual(outside.read_text(encoding="utf-8"), "unchanged")

    def handoff_state(self, *, work=None, agent="antigravity", category="text", difficulty="normal"):
        """Create an isolated workflow grant under the temp runs root."""
        self.work = work or Path(self.temp.name) / "work"
        self.work.mkdir(exist_ok=True)
        wfid = "wf-gate-test"
        wfdir = self.runs / "_workflows" / wfid
        wfdir.mkdir(parents=True, exist_ok=True)
        state = {
            "workflow_id": wfid,
            "status": "awaiting_external_handoff",
            "cwd": str(self.work),
            "external_handoff": {"agent": agent, "step_id": "step_1", "cwd": str(self.work)},
            "steps": [{
                "id": "step_1", "agent": agent, "status": "awaiting_handoff",
                "category": category, "difficulty": difficulty,
            }],
        }
        state["approved_by_user"] = True
        state["approved_at"] = "test"
        state["external_handoff"].update(approved_by_user=True, sandbox="workspace-write")
        state["steps"][0]["sandbox"] = "workspace-write"
        receipts = self.root / ".handoff-grants"
        receipts.mkdir(exist_ok=True)
        (receipts / "test.json").write_text(json.dumps(dict(
            workflow_id=wfid, approved_at="test", runs=str(self.runs), cwd=str(self.work),
            step_id="step_1", sandbox="workspace-write")), encoding="utf-8")
        self.state_path = wfdir / "workflow.json"
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        return state

    def save_handoff_state(self, state):
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def test_antigravity_handoff_write_authorization(self):
        state = self.handoff_state()
        self.session = self.work
        # Controlled lightweight writes inside the workflow cwd are allowed, even
        # when Antigravity attaches toolSummary to the tool call.
        self.decision("allow", "write_file", {
            "TargetFile": str(self.work / "notes" / "result.md"),
            "Content": "ok", "toolSummary": "写入轻量结果"})
        self.decision("allow", "multi_replace_file_content", {
            "TargetFile": str(self.work / "notes.md"),
            "ReplacementChunks": [{"TargetContent": "a", "ReplacementContent": "b"}],
            "toolSummary": "小幅修改"})
        # Out-of-bounds, gate/settings, workflow state and ineligible steps stay denied.
        self.decision("deny", "write_file", {
            "TargetFile": str(self.work / ".." / "outside.md"), "Content": "x"})
        self.decision("deny", "write_file", {
            "TargetFile": str(self.root / "host_settings.json"), "Content": "{}"})
        self.decision("deny", "write_file", {
            "TargetFile": str(self.work / "host_settings.json"), "Content": "{}"})
        self.decision("deny", "write_file", {
            "TargetFile": str(self.state_path), "Content": "{}"})
        state["approved_by_user"] = False
        state["steps"][0]["category"] = "testing"
        state["steps"][0]["difficulty"] = "hard"
        self.save_handoff_state(state)
        self.decision("deny", "write_file", {"TargetFile": str(self.work / "blocked.md"), "Content": "x"})
        state["approved_by_user"] = True
        state["steps"][0]["category"] = "text"
        state["steps"][0]["difficulty"] = "normal"
        state["external_handoff"]["agent"] = "gemini_app"
        self.save_handoff_state(state)
        self.decision("deny", "write_file", {"TargetFile": str(self.work / "blocked2.md"), "Content": "x"})
        state["external_handoff"]["agent"] = "antigravity"
        self.save_handoff_state(state)
        # Terminal remains limited to the exact watcher form, even during handoff.
        self.decision("deny", "run_command", {"CommandLine": "python build.py", "cwd": str(self.root)})
        self.decision("deny", "run_command", {
            "CommandLine": "python -m agentctl wait wf-gate-test", "cwd": str(self.work)})
        self.decision("deny", "run_command", {
            "CommandLine": "python -m agentctl settings set --autopilot off", "cwd": str(self.root)})
        self.decision("deny", "run_command", {
            "CommandLine": "python -m agentctl run --agent gemini", "cwd": str(self.root)})
        self.decision("deny", "invoke_subagent", {"TypeName": "self", "Prompt": "直接编码"})
        # Read-only search and the permitted native sub-agents remain allowed.
        self.decision("allow", "search_web", {"query": "latest docs"})
        for type_name in ("browser", "image-generator", "research"):
            with self.subTest(type_name=type_name):
                self.decision("allow", "invoke_subagent", {"TypeName": type_name, "Prompt": "受控轻量任务"})
        self.decision("allow", "run_command", {
            "CommandLine": f"Set-Location '{self.root}'; python -m agentctl wait wf-gate-test --timeout 0", "cwd": str(self.root),
            "toolSummary": "守望 antigravity 交接工作流",
            "NotificationTimeoutSeconds": 30})
        # Once no active antigravity handoff remains, writes are denied again.
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        state["status"] = "completed"
        state["steps"][0]["status"] = "completed"
        self.save_handoff_state(state)
        self.decision("deny", "write_file", {"TargetFile": str(self.work / "after.md"), "Content": "x"})

    def test_disabled_allows(self):
        self.settings(False)
        for name in ["edit_file", "write_file", "write_to_file", "replace_file_content", "delete_file",
                     "read_file", "call_mcp_tool", "shell", "apply_patch", "run_command", "unknown"]:
            self.decision("allow", name, {"CommandLine": "python build.py; python evil.py"})
        self.assertEqual(self.invoke(event="SessionStart"), {})

    def test_session_start_camel_case(self):
        result = self.invoke(event="SessionStart")
        self.assertEqual(set(result), {"injectSteps"})
        self.assertEqual(len(result["injectSteps"]), 1)
        message = result["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("start_auto_workflow", message)

    def test_missing_corrupt_and_non_boolean_settings(self):
        settings = self.root / "host_settings.json"
        settings.unlink()
        self.decision("deny", "edit_file")
        for content in ['{broken', '[]', '{}', '{"autopilot_enabled": "false"}',
                        '{"autopilot_enabled": 0}', '{"autopilot_enabled": null}']:
            settings.write_text(content, encoding="utf-8")
            self.decision("deny", "run_command", {"CommandLine": "python build.py"})
        self.decision("deny", "read_file", raw=b"{broken")
        self.decision("deny", "read_file", raw=b"[]")

    def test_script_path_fallback(self):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        env.pop("PLUGIN_ROOT", None)
        result = subprocess.run(["cmd.exe", "/d", "/c", "python -B -S hooks/autopilot_gate.py"],
                                cwd=self.root, env=env, input=b'{"hookEventName":"SessionStart"}',
                                capture_output=True, timeout=5)
        self.assertIn("injectSteps", json.loads(result.stdout))

    def test_manifest_and_existing_imports(self):
        config = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        gate = config["agent-host-autopilot-gate"]
        self.assertEqual(gate["PreToolUse"][0]["matcher"], "*")
        for handler in gate["SessionStart"] + gate["PreToolUse"][0]["hooks"]:
            self.assertEqual(handler["command"], "python -B -S hooks/autopilot_gate.py")
        count = 0
        for path in (ROOT / "agentctl").rglob("*.py"):
            compile(path.read_bytes(), str(path), "exec")
            module = ".".join(path.relative_to(ROOT).with_suffix("").parts)
            importlib.import_module(module.removesuffix(".__init__"))
            count += 1
        print(f"Imported and syntax-checked {count} agentctl modules")
        from agentctl.core.quota import DEFAULT_HOST_SETTINGS, load_host_settings
        self.assertIs(DEFAULT_HOST_SETTINGS["autopilot_enabled"], True)
        self.assertEqual(DEFAULT_HOST_SETTINGS["approval_mode"], "complex")
        settings = load_host_settings()
        self.assertIsInstance(settings["autopilot_enabled"], bool)
        self.assertIn(settings["quota_policy"], ("ask", "wait", "switch"))
        self.assertIn(settings["approval_mode"], ("complex", "always", "never"))

    def test_documentation_is_consistent(self):
        for relative in ["rules/AGENTS.md", "skills/agent-host/SKILL.md"]:
            text = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn("Users\\lenovo", text)
            self.assertNotIn("????", text)
            self.assertIn("PreToolUse", text)
            self.assertIn("运行时硬门禁", text)
            self.assertNotIn("participate in regular coding when appropriate", text)
            self.assertNotIn("handling lightweight/regular coding", text)

    @classmethod
    def tearDownClass(cls):
        print(f"cmd /c hook calls: {cls.calls}; milliseconds: "
              f"median={statistics.median(cls.timings):.2f}, max={max(cls.timings):.2f}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
