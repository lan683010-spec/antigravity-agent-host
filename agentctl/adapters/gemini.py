"""Adapter for Google Gemini CLI (`gemini -p --output-format stream-json`)."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from agentctl.adapters.base import BaseAgentAdapter
from agentctl.models import CommandSpec, HealthReport, NormalizedEvent, RunRequest


class GeminiAdapter(BaseAgentAdapter):
    name = "gemini"
    description = "Google Gemini CLI (Web Search, Text & Research via `gemini --output-format stream-json`)"

    @staticmethod
    def _find_gemini_js_from_cmd(cmd_path: Path) -> Path | None:
        """Follow wrapper `.cmd` files (like G:\\bin\\gemini.cmd) to locate `gemini.js`."""
        visited: set[Path] = set()
        current = cmd_path.resolve()
        for _ in range(4):
            if current in visited or not current.is_file():
                break
            visited.add(current)
            # Direct sibling node_modules layout
            candidate = current.parent / "node_modules" / "@google" / "gemini-cli" / "bundle" / "gemini.js"
            if candidate.is_file():
                return candidate
            try:
                text = current.read_text(encoding="utf-8", errors="replace")
            except OSError:
                break
            match = re.search(r'call\s+"([^"]+\.cmd)"', text, re.IGNORECASE)
            if not match:
                break
            next_path = Path(match.group(1))
            if not next_path.is_absolute():
                next_path = (current.parent / next_path).resolve()
            current = next_path
        return None

    def resolve_executable(self) -> tuple[list[str], dict[str, str]]:
        """Resolve `node.exe + gemini.js` on Windows to avoid cmd quoting bugs."""
        env_overrides: dict[str, str] = {"GEMINI_CLI_TRUST_WORKSPACE": "true"}

        if os.name == "nt":
            node_exe = shutil.which("node") or shutil.which("node.exe")
            candidates: list[Path] = []
            found_cmd = shutil.which("gemini.cmd")
            if found_cmd:
                candidates.append(Path(found_cmd))
            appdata = os.environ.get("APPDATA")
            if appdata:
                candidates.append(Path(appdata) / "npm" / "gemini.cmd")
            for extra in (Path(r"G:\bin\gemini.cmd"), Path(r"G:\gemini-cli\gemini.cmd")):
                if extra.is_file():
                    candidates.append(extra)

            for cmd_path in candidates:
                if not cmd_path.is_file():
                    continue
                js_path = self._find_gemini_js_from_cmd(cmd_path)
                if js_path and js_path.is_file():
                    local_node = js_path.parents[3] / "node.exe"
                    resolved_node = str(local_node) if local_node.is_file() else node_exe
                    if resolved_node:
                        return [resolved_node, str(js_path)], env_overrides

            if found_cmd:
                return [found_cmd], env_overrides

        found = shutil.which("gemini")
        if found:
            if os.name == "nt" and found.lower().endswith(".ps1"):
                sibling_cmd = Path(found).with_suffix(".cmd")
                if sibling_cmd.is_file():
                    return [str(sibling_cmd)], env_overrides
            return [found], env_overrides

        raise FileNotFoundError(
            "Gemini CLI (`gemini`) not found. "
            "Install via: npm.cmd install -g @google/gemini-cli"
        )

    def _sandbox_flags(self, sandbox: str) -> list[str]:
        if sandbox == "danger-full-access":
            return ["--approval-mode", "yolo"]
        if sandbox == "workspace-write":
            return ["--approval-mode", "auto_edit"]
        return ["--approval-mode", "plan"]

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
            "--skip-trust",
            "--output-format",
            "stream-json",
            *self._sandbox_flags(request.sandbox),
        ]
        if request.model:
            argv.extend(["-m", request.model])
        if request.extra_args:
            argv.extend(request.extra_args)
        argv.extend(["-p", request.prompt])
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
            "--skip-trust",
            "--resume",
            session_id,
            "--output-format",
            "stream-json",
            *self._sandbox_flags(sandbox),
        ]
        if model:
            argv.extend(["-m", model])
        if extra_args:
            argv.extend(extra_args)
        argv.extend(["-p", prompt])
        return CommandSpec(argv=argv, stdin_text=None, env_overrides=env_overrides)

    def parse_stdout_line(self, line: str) -> NormalizedEvent | None:
        stripped = line.strip()
        if not stripped:
            return None
        data = self.safe_json_loads(stripped)
        if data is None:
            return NormalizedEvent(kind="raw", text=stripped)

        ev_type = str(data.get("type") or "")
        role = str(data.get("role") or "")
        session_id = data.get("session_id") or data.get("sessionId")

        if ev_type in ("init", "session_start"):
            model_val = data.get("model")
            return NormalizedEvent(
                kind="init",
                session_id=session_id,
                model=model_val if model_val and model_val != "auto" else None,
                raw=data,
            )
        if ev_type in ("thinking", "thought"):
            return NormalizedEvent(
                kind="thinking",
                session_id=session_id,
                subtype="delta" if data.get("delta") else None,
                text=data.get("text") or data.get("thought"),
                raw=data,
            )
        if ev_type in ("tool_call", "tool_use"):
            params = data.get("parameters") or data.get("args") or data.get("input") or ""
            return NormalizedEvent(
                kind="tool_call",
                session_id=session_id,
                subtype="started",
                tool_name=str(data.get("tool_name") or data.get("name") or "tool"),
                text=str(params) if params else None,
                raw=data,
            )
        if ev_type == "tool_result":
            out = data.get("output") or data.get("result") or ""
            snippet = str(out)
            if len(snippet) > 400:
                snippet = snippet[:400] + "…"
            is_err = str(data.get("status") or "").lower() == "error" or bool(data.get("is_error"))
            return NormalizedEvent(
                kind="tool_call",
                session_id=session_id,
                subtype="completed",
                tool_name=str(data.get("tool_name") or data.get("tool_id") or "tool_result"),
                text=snippet or None,
                is_error=is_err,
                raw=data,
            )
        if ev_type == "message":
            # Ignore echoed user prompt messages so they never overwrite assistant output
            if role == "user":
                return None
            return NormalizedEvent(
                kind="assistant_message",
                session_id=session_id,
                subtype="delta" if data.get("delta") else None,
                text=data.get("content") or data.get("text"),
                raw=data,
            )
        if ev_type in ("assistant", "content"):
            return NormalizedEvent(
                kind="assistant_message",
                session_id=session_id,
                subtype="delta" if data.get("delta") else None,
                text=data.get("text") or data.get("content"),
                raw=data,
            )
        if ev_type in ("result", "done", "turn_complete"):
            status = str(data.get("status") or "").lower()
            is_error = status in ("error", "failed") or bool(data.get("is_error"))
            usage = data.get("stats") or data.get("usage")
            err_msg = None
            if is_error:
                err_obj = data.get("error") or data.get("message") or "Gemini CLI reported error"
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            return NormalizedEvent(
                kind="error" if is_error else "result",
                session_id=session_id,
                subtype=status or ev_type,
                text=err_msg if is_error else (data.get("result") or data.get("text")),
                is_error=is_error,
                usage=usage if isinstance(usage, dict) else None,
                raw=data,
            )
        if ev_type == "error":
            err_obj = data.get("error") or data.get("message") or stripped
            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            return NormalizedEvent(
                kind="error",
                session_id=session_id,
                text=err_msg,
                is_error=True,
                raw=data,
            )
        return NormalizedEvent(kind="raw", session_id=session_id, subtype=ev_type, raw=data)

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
        authenticated = bool(
            os.environ.get("GEMINI_API_KEY")
            or os.environ.get("GOOGLE_API_KEY")
            or (Path.home() / ".gemini" / "oauth_creds.json").is_file()
        )
        return HealthReport(
            agent=self.name,
            available=rc_v == 0,
            authenticated=authenticated,
            version=f"gemini-cli {version}" if version and not version.lower().startswith("gemini") else version,
            executable=" ".join(exe),
            auth_detail="Gemini CLI credentials detected" if authenticated else "Run `gemini` to sign in",
            error=err_v if rc_v != 0 else None,
            description=self.description,
        )
