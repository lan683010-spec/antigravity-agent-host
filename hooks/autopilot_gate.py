"""Native Antigravity gate. No project imports, subprocesses, or persistent state."""

import json
import os
import re
import sys


REASON = (
    "当前 Agent Host Autopilot 硬门禁已开启（host_settings.json: autopilot_enabled=true），"
    "禁止主 Agent 未经审批直接修改工作区文件或执行终端命令；必须先评估难易度与分工并通过 start_auto_workflow"
    "（或 control_auto_workflow / dispatch_agent_task）交由 Agent Host 执行。"
    "仅允许修改 Host 活跃 antigravity 交接授权目录内的文件（经用户审批授权的步骤同时放行工作流 cwd 内的安全验证命令），"
    "以及运行 python -m agentctl wait <id> 守望命令；不得自行关闭或修改门禁。"
    "若确实需要主 Agent 直接操作，请先在 Agent Host 侧边栏关闭右上角 Autopilot 开关。"
)
READ_ONLY = {
    "read_file", "view_file", "view_file_outline", "view_code_item", "list_dir",
    "list_directory", "grep_search", "find_by_name", "search_web", "web_search",
    "read_url_content", "view_content_chunk", "ask_question", "notify_user",
    "update_steps", "update_focus", "manage_task", "task_boundary",
    "command_status", "list_resources", "read_resource", "send_message",
}
HOST_TOOLS = {
    "start_auto_workflow", "control_auto_workflow", "inspect_auto_workflow",
    "dispatch_agent_task", "inspect_agent_task", "resume_agent_task",
    "check_agents_health", "delete_agent_task", "stop_agent_task", "open_agent_host",
}
# Only known single-target write schemas may use a workspace grant.
WRITE_TOOLS = {
    "write_file", "write_to_file", "edit_file", "replace_file_content",
    "multi_replace_file_content", "create_file", "delete_file",
}
PATH_KEYS = {"path", "filepath", "filename", "targetfile", "targetpath",
             "absolutepath", "absolutefilepath", "directorypath", "absolutedirectorypath", "file"}


def deny(detail=""):
    return {"decision": "deny", "reason": REASON + (" " + detail if detail else "")}


def absolute_path(value, cwd=None):
    if not isinstance(value, str) or not value or any(c in value for c in '\x00\r\n*?'):
        raise ValueError("invalid path")
    # Reject Windows device namespaces, ADS, drive-relative paths and ambiguous
    # trailing dots/spaces; resolve() follows existing symlinks and junctions.
    if value.startswith(("\\\\", "//")) or ":" in value[2:]:
        raise ValueError("unsafe Windows path")
    if any(p not in (".", "..") and p.endswith((".", " "))
           for p in re.split(r"[\\/]", value) if p):
        raise ValueError("ambiguous path")
    if any(re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", p)
           for p in re.split(r"[\\/]", value)):
        raise ValueError("Windows device name")
    drive, tail = os.path.splitdrive(value)
    if drive and not os.path.isabs(value):
        raise ValueError("drive-relative path")
    if os.name == "nt" and not drive and tail.startswith(("\\", "/")):
        raise ValueError("root-relative path")
    if not os.path.isabs(value):
        if not cwd or not os.path.isabs(cwd):
            raise ValueError("missing absolute cwd")
        value = os.path.join(cwd, value)
    return os.path.normcase(os.path.realpath(value))


def within(path, directory):
    try:
        return os.path.commonpath((path, directory)) == directory
    except ValueError:  # Different drives cannot contain each other.
        return False


def write_targets(args, payload):
    paths = []
    def nested_destination(value):
        if isinstance(value, dict):
            return any(k.replace("_", "").lower() in PATH_KEYS or
                       any(w in k.lower() for w in ("path", "file", "command", "patch")) or
                       nested_destination(v) for k, v in value.items())
        if isinstance(value, list):
            return any(nested_destination(v) for v in value)
        return False

    for key, value in args.items():
        normalized = key.replace("_", "").lower()
        if normalized in PATH_KEYS:
            paths.append(absolute_path(value, payload.get("cwd")))
        elif any(word in normalized for word in ("path", "file", "patch", "command")):
            return []  # Unknown additional destination or executable payload.
        elif nested_destination(value):
            return []
    return paths


def safe_write_paths(paths, base, root, protected=()):
    if not paths:
        return False
    for path in paths:
        if path == base or not within(path, base):
            return False
        if within(path, root):
            return False
        if (os.path.basename(path).lower() in ("host_settings.json", "hooks.json", "workflow.json", "runs_roots.json")
                or ".agent-runs" in path.lower().split(os.sep)):
            return False
        if any(within(path, folder) for folder in protected):
            return False
        if os.path.exists(path) and (not os.path.isfile(path) or os.stat(path).st_nlink > 1):
            return False
    return True


def registered_runs_roots(root):
    # Test override replaces (never adds to) production roots. Only the hook
    # process environment is trusted; tool arguments cannot set this variable.
    override = os.environ.get("AGENT_HOST_GATE_RUNS_ROOTS")
    if override is not None:
        roots = json.loads(override)
    else:
        try:
            with open(os.path.join(root, "runs_roots.json"), encoding="utf-8-sig") as stream:
                roots = json.load(stream)
        except FileNotFoundError:
            roots = []
        if isinstance(roots, list):
            roots = [os.path.join(root, ".agent-runs"), *roots]
    if not isinstance(roots, list):
        raise ValueError("invalid runs roots")
    return list(dict.fromkeys(absolute_path(item) for item in roots))


def active_antigravity_grants(root):
    """Only Host-issued, active receipts in the protected plugin can confer authority."""
    roots = registered_runs_roots(root)
    grants = []
    folder = os.path.join(root, ".handoff-grants")
    if not os.path.isdir(folder) or absolute_path(folder) != folder:
        return grants, roots
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                    continue
                with open(entry.path, encoding="utf-8") as stream:
                    receipt = json.load(stream)
                workflow_id = receipt["workflow_id"]
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", workflow_id):
                    continue
                runs = absolute_path(receipt["runs"])
                if runs != os.path.normcase(receipt["runs"]) or runs not in roots:
                    continue
                path = os.path.join(runs, "_workflows", workflow_id, "workflow.json")
                if absolute_path(path) != os.path.normcase(path) or os.stat(path).st_nlink != 1:
                    continue
                with open(path, encoding="utf-8-sig") as stream:
                    state = json.load(stream)
                handoff = state.get("external_handoff") or {}
                if (state.get("status") != "awaiting_external_handoff"
                        or state.get("workflow_id") != workflow_id
                        or state.get("approved_by_user") is not True
                        or state.get("approved_at") != receipt["approved_at"]
                        or handoff.get("approved_by_user") is not True
                        or handoff.get("agent") != "antigravity"
                        or handoff.get("step_id") != receipt["step_id"]):
                    continue
                step = next((s for s in state["steps"] if s["id"] == receipt["step_id"]), {})
                sandbox = receipt["sandbox"]
                if (step.get("status") != "awaiting_handoff" or step.get("agent") != "antigravity"
                        or sandbox not in ("read-only", "workspace-write", "danger-full-access")
                        or not (sandbox == step.get("sandbox") == handoff.get("sandbox"))):
                    continue
                base = absolute_path(receipt["cwd"])
                if base == os.path.normcase(receipt["cwd"]) == absolute_path(state["cwd"]) == absolute_path(handoff["cwd"]):
                    grants.append({"cwd": base, "sandbox": sandbox})
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
    return grants, roots


def handoff_write(args, payload, root):
    paths = write_targets(args, payload)
    grants, roots = active_antigravity_grants(root)
    cwd = absolute_path(payload.get("cwd"))
    return any(grant["sandbox"] != "read-only" and within(cwd, grant["cwd"])
               and safe_write_paths(paths, grant["cwd"], root, roots) for grant in grants)


COMMAND_KEYS = {"commandline", "cwd", "waitmsbeforeasync", "isdaemon", "toolsummary",
                "notificationtimeoutseconds", "safetoautorun"}


def approved_handoff_command(args, payload, root):
    """A preflight hook cannot confine interpreters, builds or repository test code."""
    normalized = {k.lower(): v for k, v in args.items()}
    if len(normalized) != len(args) or normalized.keys() - COMMAND_KEYS:
        return False
    cwd = absolute_path(normalized.get("cwd", payload.get("cwd")))
    session = absolute_path(payload.get("cwd"))
    command = normalized.get("commandline")
    if not isinstance(command, str):
        return False
    # Pin a system executable. Unqualified commands can resolve to a workspace
    # script in some shells. /d disables cmd AutoRun, and the grammar is closed.
    shell = os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe")
    prefix = shell + " /d /c "
    if not command.startswith(prefix):
        return False
    probe = command[len(prefix):]
    if probe == "cd":
        target = cwd
    else:
        match = re.fullmatch(r"if exist ([A-Za-z0-9_][A-Za-z0-9_./-]*) echo present", probe)
        if not match:
            return False
        target = absolute_path(match[1], cwd)
    grants, roots = active_antigravity_grants(root)
    if any(within(path, folder) for path in (target, cwd) for folder in [root, *roots]):
        return False
    return any(grant["sandbox"] != "read-only"
               and all(within(path, grant["cwd"]) for path in (cwd, session, target))
               for grant in grants)


def command_tokens(command):
    """Small allowlist grammar, deliberately NOT a general shell interpreter.

    Semicolons split outside quotes only. No expansions, redirects, pipelines,
    escapes, newlines, command substitution, or concatenated quoted tokens.
    """
    if not isinstance(command, str) or any(c in command for c in '&|$`<>^%!?(){}\r\n\x00'):
        raise ValueError("shell operator")
    segments, tokens, i = [], [], 0
    while i < len(command):
        char = command[i]
        if char in " \t":
            i += 1
            continue
        if char == ";":
            if not tokens:
                raise ValueError("empty command")
            segments.append(tokens)
            tokens = []
            i += 1
            continue
        if char in "\"'":
            end = command.find(char, i + 1)
            if end < 0 or (end + 1 < len(command) and command[end + 1] not in " \t;"):
                raise ValueError("invalid quoting")
            tokens.append(command[i + 1:end])
            i = end + 1
        else:
            end = i
            while end < len(command) and command[end] not in " \t;":
                if command[end] in "\"'":
                    raise ValueError("embedded quote")
                end += 1
            tokens.append(command[i:end])
            i = end
    if not tokens:
        raise ValueError("empty command")
    return segments + [tokens]


def watch_command(args, payload, root):
    # Other terminal tools / argument aliases are denied by the caller. Reject
    # environment overrides that could redirect Python imports or its executable.
    # Antigravity 2.0 always attaches toolSummary and may add
    # NotificationTimeoutSeconds; both are metadata and never alter the command.
    normalized = {k.lower(): v for k, v in args.items()}
    if len(normalized) != len(args) or normalized.keys() - COMMAND_KEYS:
        return False
    segments = command_tokens(normalized.get("commandline"))
    cwd = absolute_path(normalized.get("cwd", payload.get("cwd")))
    # A failed directory change must never start Python in an untrusted cwd.
    if cwd != root:
        return False
    for tokens in segments[:-1]:
        verb = tokens[0].lower()
        rest = tokens[1:]
        if verb == "set-location" and rest and rest[0].lower() in ("-path", "-literalpath"):
            rest = rest[1:]
        elif verb == "cd" and rest and rest[0].lower() == "/d":
            rest = rest[1:]
        if verb not in ("set-location", "cd") or len(rest) != 1:
            return False
        if any(ch in rest[0] for ch in "[]") or not os.path.isabs(rest[0]):
            return False
        cwd = absolute_path(rest[0], str(cwd))
        if cwd != root:
            return False
    tokens = segments[-1]
    if cwd != root or tokens[:4] != ["python", "-m", "agentctl", "wait"]:
        return False
    # settings set --autopilot off is intentionally NOT allowed: it would let
    # the main agent disable its own gate. Controls use the Host MCP/UI instead.
    if len(tokens) not in (5, 7) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", tokens[4]):
        return False
    return len(tokens) == 5 or (tokens[5] == "--timeout" and
                               re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", tokens[6]) is not None)


def evaluate(payload):
    root = absolute_path(os.environ.get("PLUGIN_ROOT") or
                         os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        with open(os.path.join(root, "host_settings.json"), encoding="utf-8-sig") as stream:
            settings = json.load(stream)
        enabled = settings.get("autopilot_enabled", True) is not False
    except FileNotFoundError:
        enabled = True
    except Exception as exc:
        print("autopilot_gate: settings unreadable; gate remains enabled: " + type(exc).__name__, file=sys.stderr)
        enabled = True
    event = payload.get("hookEventName")
    if event == "SessionStart":
        return {"injectSteps": [{"systemMessage": {"systemMessage": REASON}}]} if enabled else {}
    if not enabled:
        return {"decision": "allow"}
    if event != "PreToolUse":
        return deny("无法识别 Hook 事件，已安全拦截。")
    call = payload["toolCall"]
    name = call["name"].lower().removeprefix("cortex_step_type_")
    name = name.removeprefix("functions.")
    args = call.get("args", {})
    if isinstance(args, str):
        args = json.loads(args)
    if not isinstance(args, dict):
        return deny("工具参数格式无效。")
    if name == "call_mcp_tool":
        wrapper = {k.lower().replace("_", ""): v for k, v in args.items()}
        if (len(wrapper) != len(args)
                or wrapper.get("servername") not in ("orchestrator", "agent-host_orchestrator")
                or wrapper.keys() - {"servername", "toolname", "arguments", "argumentsjson", "toolsummary"}
                or ("arguments" in wrapper and "argumentsjson" in wrapper)):
            return deny()
        name = wrapper.get("toolname")
        args = wrapper.get("arguments", wrapper.get("argumentsjson", {}))
        if isinstance(args, str):
            args = json.loads(args)
        if not isinstance(args, dict) or name not in HOST_TOOLS:
            return deny()
    else:
        for mcp_prefix in (
            "mcp__orchestrator__",
            "mcp_orchestrator_",
            "mcp__agent-host_orchestrator__",
            "mcp_agent-host_orchestrator_",
        ):
            if name.startswith(mcp_prefix):
                name = name[len(mcp_prefix):]
                if name not in HOST_TOOLS:
                    return deny()
                break
    if name == "control_auto_workflow":
        if args.get("action") not in ("update_plan", "get_settings", "complete_handoff", "retry",
                                       "wait_quota", "switch_agent", "fallback_handoff", "stop",
                                       "delete", "clear_quota", "set_routing") or args.get("approve_after_update", False) is not False:
            return deny("请在用户面板确认审批或设置。")
    if name == "start_auto_workflow" and args.get("approval_mode") not in (None, "always"):
        return deny()
    local_reads = {"read_file", "view_file", "view_file_outline", "view_code_item", "list_dir",
                   "list_directory", "grep_search", "find_by_name"}
    if name in local_reads:
        grants, roots = active_antigravity_grants(root)
        session = absolute_path(payload.get("cwd"))
        scoped = [g["cwd"] for g in grants if within(session, g["cwd"])]
        if scoped:
            # Recursive discovery tools lack a no-follow guarantee. Only known
            # single-target schemas can be confined by this preflight check.
            if name in ("grep_search", "find_by_name", "view_code_item"):
                return deny()
            paths = write_targets(args, payload)
            if (len(paths) != 1 or not any(within(paths[0], base) for base in scoped)
                    or any(within(paths[0], folder) for folder in [root, *roots])):
                return deny()
    if name in READ_ONLY or name in HOST_TOOLS:
        return {"decision": "allow"}
    if name == "invoke_subagent":
        return {"decision": "allow"} if args.get("TypeName") in ("browser", "image-generator", "research") else deny()
    if name == "run_command" and (watch_command(args, payload, root) or approved_handoff_command(args, payload, root)):
        return {"decision": "allow"}
    if name in WRITE_TOOLS - {"delete_file"} and handoff_write(args, payload, root):
        return {"decision": "allow"}
    # Unknown tools fail closed, covering new write/execute aliases by default.
    return deny()


def main():
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        result = evaluate(payload)
    except Exception as exc:
        print("autopilot_gate: fail-closed: " + type(exc).__name__, file=sys.stderr)
        result = deny("门禁检查异常，已安全拦截。")
    # ASCII JSON is valid UTF-8 regardless of the Windows console code page.
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
