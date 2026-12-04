"""Native Antigravity gate. No project imports, subprocesses, or persistent state."""

import json
import os
import re
import sys


REASON = (
    "当前 Agent Host Autopilot 硬门禁已开启（host_settings.json: autopilot_enabled=true），"
    "禁止主 Agent 直接修改工作区文件或执行终端命令；必须通过 start_auto_workflow"
    "（或 control_auto_workflow / dispatch_agent_task）交由 Agent Host 执行。"
    "仅允许修改自身 artifact 文档、Host 活跃 antigravity 交接授权目录内的轻量文件，"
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
    "check_agents_health", "delete_agent_task",
}
# Only known single-target schemas can use the artifact exception. In particular,
# raw apply_patch bodies and unknown batch/move tools must never inherit it.
ARTIFACT_TOOLS = {
    "write_file", "write_to_file", "edit_file", "replace_file_content",
    "multi_replace_file_content", "create_file", "delete_file",
}
PATH_KEYS = {"path", "filepath", "filename", "targetfile", "targetpath",
             "absolutepath", "absolutefilepath", "file"}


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
    if not drive and tail.startswith(("\\", "/")):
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
        if os.path.basename(path).lower() in ("host_settings.json", "hooks.json", "runs_roots.json"):
            return False
        if any(within(path, folder) for folder in protected):
            return False
        if os.path.exists(path) and (not os.path.isfile(path) or os.stat(path).st_nlink > 1):
            return False
    return True


def artifact_write(args, payload, root):
    if not payload.get("artifactDirectoryPath"):
        return False
    base = absolute_path(payload["artifactDirectoryPath"])
    if within(root, base):
        return False
    return safe_write_paths(write_targets(args, payload), base, root)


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


def handoff_write(args, payload, root):
    paths = write_targets(args, payload)
    if not paths:
        return False
    roots = registered_runs_roots(root)
    for runs_root in roots:
        workflows = os.path.join(runs_root, "_workflows")
        if not os.path.isdir(workflows):
            continue
        with os.scandir(workflows) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    state_path = absolute_path(os.path.join(entry.path, "workflow.json"))
                    if not within(state_path, workflows):
                        continue
                    with open(state_path, encoding="utf-8-sig") as stream:
                        state = json.load(stream)
                    handoff = state.get("external_handoff") or {}
                    if state.get("status") != "awaiting_external_handoff" or handoff.get("agent") != "antigravity":
                        continue
                    if state.get("workflow_id") != entry.name:
                        continue
                    step = next((s for s in state.get("steps", []) if s.get("id") == handoff.get("step_id")), {})
                    if step.get("agent") != "antigravity" or step.get("status") != "awaiting_handoff":
                        continue
                    cat, diff = step.get("category"), step.get("difficulty")
                    if not ((cat in ("web_search", "research", "text", "review") and diff in ("easy", "normal")) or
                            (cat == "coding" and diff == "easy")):
                        continue
                    base = absolute_path(handoff.get("cwd"))
                    if base != absolute_path(state.get("cwd")):
                        continue
                    # Never authorize editing the grant itself, any registered
                    # run data, or the plugin (even if cwd is a broad ancestor).
                    if safe_write_paths(paths, base, root, roots):
                        return True
                except (OSError, ValueError, TypeError, AttributeError):
                    print("autopilot_gate: invalid workflow grant ignored", file=sys.stderr)
    return False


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
    allowed_keys = {"commandline", "cwd", "waitmsbeforeasync", "isdaemon",
                    "toolsummary", "notificationtimeoutseconds",
                    "safeToAutoRun".lower()}
    normalized = {k.lower(): v for k, v in args.items()}
    if len(normalized) != len(args) or set(normalized) - allowed_keys:
        return False
    segments = command_tokens(normalized.get("commandline"))
    cwd = absolute_path(normalized.get("cwd", payload.get("cwd")))
    for tokens in segments[:-1]:
        verb = tokens[0].lower()
        rest = tokens[1:]
        if verb == "set-location" and rest and rest[0].lower() in ("-path", "-literalpath"):
            rest = rest[1:]
        elif verb == "cd" and rest and rest[0].lower() == "/d":
            rest = rest[1:]
        if verb not in ("set-location", "cd") or len(rest) != 1:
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
    if name == "call_mcp_tool" or name.startswith(("mcp_", "mcp__")):
        return {"decision": "allow"}
    name = name.removeprefix("functions.")
    if name in READ_ONLY or name in HOST_TOOLS:
        return {"decision": "allow"}
    args = call.get("args", {})
    if isinstance(args, str):
        args = json.loads(args)
    if not isinstance(args, dict):
        return deny("工具参数格式无效。")
    if name == "invoke_subagent":
        return {"decision": "allow"} if args.get("TypeName") in ("browser", "image-generator", "research") else deny()
    if name == "run_command" and watch_command(args, payload, root):
        return {"decision": "allow"}
    if name in ARTIFACT_TOOLS and artifact_write(args, payload, root):
        return {"decision": "allow"}
    if name in ARTIFACT_TOOLS - {"delete_file"} and handoff_write(args, payload, root):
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
