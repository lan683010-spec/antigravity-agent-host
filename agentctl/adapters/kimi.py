"""Adapter for Moonshot AI Kimi Code CLI (`kimi --output-format stream-json -p`)."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from agentctl.adapters.base import BaseAgentAdapter
from agentctl.models import CommandSpec, HealthReport, NormalizedEvent, RunRequest


class KimiAdapter(BaseAgentAdapter):
    name = "kimi"
    description = "Moonshot AI Kimi Code CLI (`kimi --output-format stream-json -p`)"

    def resolve_executable(self) -> tuple[list[str], dict[str, str]]:
        """Resolve `node.exe + dist/main.mjs` on Windows to avoid cmd/ps1 quoting issues."""
        env_overrides: dict[str, str] = {}

        if os.name == "nt":
            candidate_roots: list[Path] = []
            found_cmd = shutil.which("kimi.cmd")
            if found_cmd:
                candidate_roots.append(Path(found_cmd).parent)
            appdata = os.environ.get("APPDATA")
            if appdata:
                candidate_roots.append(Path(appdata) / "npm")

            node_exe = shutil.which("node") or shutil.which("node.exe")
            for root in candidate_roots:
                main_mjs = (
                    root
                    / "node_modules"
                    / "@moonshot-ai"
                    / "kimi-code"
                    / "dist"
                    / "main.mjs"
                )
                if main_mjs.is_file():
                    local_node = root / "node.exe"
                    resolved_node = str(local_node) if local_node.is_file() else node_exe
                    if resolved_node:
                        return [resolved_node, str(main_mjs)], env_overrides

            if found_cmd:
                return [found_cmd], env_overrides

        found = shutil.which("kimi")
        if found:
            if os.name == "nt" and found.lower().endswith(".ps1"):
                sibling_cmd = Path(found).with_suffix(".cmd")
                if sibling_cmd.is_file():
                    return [str(sibling_cmd)], env_overrides
            return [found], env_overrides

        raise FileNotFoundError(
            "Kimi Code CLI (`kimi`) not found. "
            "Install via: npm.cmd install -g @moonshot-ai/kimi-code"
        )

    @staticmethod
    def _apply_sandbox_prompt(prompt: str, sandbox: str) -> str:
        # Kimi Code CLI 2.7.x forbids combining `--plan` or `--yolo` with `-p/--prompt`.
        # Enforce read-only intent cleanly in prompt instructions when requested.
        if sandbox == "read-only":
            return (
                "[Read-only mode: inspect and analyze only; do NOT edit, create, "
                "or delete any files or run mutating commands.]\n\n" + prompt
            )
        return prompt

    def build_run_command(
        self,
        request: RunRequest,
        *,
        effective_cwd: str,
        final_message_path: Path,
    ) -> CommandSpec:
        exe, env_overrides = self.resolve_executable()
        argv = [
            *exe,
            "--output-format",
            "stream-json",
        ]
        if request.model:
            argv.extend(["-m", request.model])
        if request.extra_args:
            argv.extend(request.extra_args)
        effective_prompt = self._apply_sandbox_prompt(request.prompt, request.sandbox)
        argv.extend(["-p", effective_prompt])
        return CommandSpec(argv=argv, stdin_text=None, env_overrides=env_overrides)

    def build_resume_command(
        self,
        session_id: str,
        prompt: str,
        *,
        effective_cwd: str,
        sandbox: str,
        model: str | None,
        final_message_path: Path,
        extra_args: list[str] | None = None,
    ) -> CommandSpec:
        exe, env_overrides = self.resolve_executable()
        argv = [
            *exe,
            "--output-format",
            "stream-json",
            "-S",
            session_id,
        ]
        if model:
            argv.extend(["-m", model])
        if extra_args:
            argv.extend(extra_args)
        effective_prompt = self._apply_sandbox_prompt(prompt, sandbox)
        argv.extend(["-p", effective_prompt])
        return CommandSpec(argv=argv, stdin_text=None, env_overrides=env_overrides)

    @staticmethod
    def _summarize_tool_call(tc: dict[str, Any]) -> tuple[str, str]:
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        tool_name = str(fn.get("name") or tc.get("name") or "tool")
        raw_args = fn.get("arguments") or tc.get("arguments") or ""
        desc = ""
        if isinstance(raw_args, str) and raw_args.strip().startswith("{"):
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, dict):
                    desc = str(
                        parsed.get("command")
                        or parsed.get("path")
                        or parsed.get("file_path")
                        or parsed.get("pattern")
                        or parsed.get("query")
                        or raw_args
                    )
            except Exception:
                desc = raw_args
        elif isinstance(raw_args, dict):
            desc = str(
                raw_args.get("command")
                or raw_args.get("path")
                or raw_args.get("file_path")
                or raw_args.get("pattern")
                or json.dumps(raw_args, ensure_ascii=False)
            )
        else:
            desc = str(raw_args)
        return tool_name, desc

    @staticmethod
    def _extract_content_parts(content: Any) -> tuple[str, str]:
        """Return (thinking_text, message_text) from Kimi string or content block list."""
        if isinstance(content, str):
            return "", content
        if not isinstance(content, list):
            return "", ""
        thinking_parts: list[str] = []
        text_parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                text_parts.append(block)
            elif isinstance(block, dict):
                btype = str(block.get("type") or "")
                if btype in ("think", "thinking", "reasoning"):
                    val = block.get("think") or block.get("thinking") or block.get("text")
                    if isinstance(val, str):
                        thinking_parts.append(val)
                elif btype in ("text", "output_text", ""):
                    val = block.get("text") or block.get("content")
                    if isinstance(val, str):
                        text_parts.append(val)
        return "\n".join(thinking_parts).strip(), "".join(text_parts)

    def parse_stdout_line(self, line: str) -> NormalizedEvent | None:
        stripped = line.strip()
        if not stripped:
            return None
        data = self.safe_json_loads(stripped)
        if data is None:
            return NormalizedEvent(kind="raw", text=stripped)

        role = str(data.get("role") or "")
        ev_type = str(data.get("type") or "")
        session_id = data.get("session_id") or data.get("sessionId")

        if role == "meta":
            if ev_type == "system.version":
                return NormalizedEvent(
                    kind="init",
                    session_id=session_id,
                    subtype=ev_type,
                    text=f"Kimi Code CLI v{data.get('version') or '?'}",
                    raw=data,
                )
            if ev_type == "session.resume_hint":
                return NormalizedEvent(
                    kind="result",
                    session_id=session_id,
                    subtype=ev_type,
                    usage=data.get("usage") if isinstance(data.get("usage"), dict) else None,
                    raw=data,
                )
            if ev_type == "error":
                return NormalizedEvent(
                    kind="error",
                    session_id=session_id,
                    subtype=ev_type,
                    text=str(data.get("error") or data.get("message") or data.get("content") or stripped),
                    is_error=True,
                    raw=data,
                )
            return NormalizedEvent(kind="raw", session_id=session_id, subtype=ev_type or role, raw=data)

        if role == "assistant":
            tool_calls = data.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                first_tc = tool_calls[0] if isinstance(tool_calls[0], dict) else {}
                tool_name, desc = self._summarize_tool_call(first_tc)
                if len(tool_calls) > 1:
                    extra_names = [
                        self._summarize_tool_call(tc)[0]
                        for tc in tool_calls[1:]
                        if isinstance(tc, dict)
                    ]
                    if extra_names:
                        desc = f"{desc} (+{len(extra_names)}: {', '.join(extra_names)})"
                return NormalizedEvent(
                    kind="tool_call",
                    session_id=session_id,
                    subtype="started",
                    tool_name=tool_name,
                    text=desc or None,
                    raw=data,
                )

            reasoning = data.get("reasoning_content") or data.get("thinking")
            think_from_content, msg_text = self._extract_content_parts(data.get("content"))
            if isinstance(reasoning, str) and reasoning.strip() and not msg_text.strip():
                return NormalizedEvent(
                    kind="thinking",
                    session_id=session_id,
                    text=reasoning.strip(),
                    raw=data,
                )
            if think_from_content and not msg_text.strip():
                return NormalizedEvent(
                    kind="thinking",
                    session_id=session_id,
                    text=think_from_content,
                    raw=data,
                )
            if msg_text:
                return NormalizedEvent(
                    kind="assistant_message",
                    session_id=session_id,
                    text=msg_text,
                    raw=data,
                )

        if role == "tool":
            content = data.get("content")
            snippet = str(content or "")
            if len(snippet) > 400:
                snippet = snippet[:400] + "…"
            return NormalizedEvent(
                kind="tool_call",
                session_id=session_id,
                subtype="completed",
                tool_name=str(data.get("name") or "tool_result"),
                text=snippet or None,
                is_error=bool(data.get("is_error")),
                raw=data,
            )

        if role == "error" or ev_type == "error":
            return NormalizedEvent(
                kind="error",
                session_id=session_id,
                subtype=ev_type or role,
                text=str(data.get("error") or data.get("message") or data.get("content") or stripped),
                is_error=True,
                raw=data,
            )

        return NormalizedEvent(kind="raw", session_id=session_id, subtype=ev_type or role or None, raw=data)

    def health_check(self) -> HealthReport:
        try:
            exe, env_overrides = self.resolve_executable()
        except FileNotFoundError as exc:
            return HealthReport(
                agent=self.name,
                available=False,
                authenticated=False,
                error=str(exc),
                description=self.description,
            )

        env = {**os.environ, **env_overrides}
        rc_v, out_v, err_v = self.run_probe([*exe, "--version"], env=env)
        version = out_v.splitlines()[0] if rc_v == 0 and out_v else None

        kimi_dir = Path.home() / ".kimi-code"
        creds_file = kimi_dir / "credentials" / "kimi-code.json"
        config_file = kimi_dir / "config.toml"

        has_creds = creds_file.is_file() and creds_file.stat().st_size > 2
        has_env_key = bool(
            os.environ.get("MOONSHOT_API_KEY") or os.environ.get("KIMI_API_KEY")
        )
        has_config = config_file.is_file() and config_file.stat().st_size > 0
        authenticated = has_creds or has_env_key or has_config

        if has_creds:
            auth_detail = f"Kimi Code credentials detected ({creds_file})"
        elif has_env_key:
            auth_detail = "MOONSHOT_API_KEY / KIMI_API_KEY detected"
        elif has_config:
            auth_detail = f"Kimi Code config detected ({config_file})"
        else:
            auth_detail = "Not logged in — run `kimi login`"

        return HealthReport(
            agent=self.name,
            available=rc_v == 0,
            authenticated=authenticated,
            version=f"kimi-code {version}" if version and not version.lower().startswith("kimi") else version,
            executable=" ".join(exe),
            auth_detail=auth_detail,
            error=err_v if rc_v != 0 else None,
            description=self.description,
        )
