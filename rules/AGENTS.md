# Agent Host Multi-Agent Collaboration Rules (Autopilot Default)

When the user asks you to complete coding, research, multi-step tasks, or collaborate with external CLI agents (`codex`, `gemini`, `kimi`, `cursor`, or custom CLI agents):

1. **Autopilot-First Default (Unless User Explicitly Requests Otherwise)**:
   - **Default Mode = Host Autopilot (`start_auto_workflow`)**: Unless the user explicitly asks for single-agent dispatch or explicitly asks NOT to use Autopilot (e.g. "只用 codex", "不用自动规划"), ALWAYS default to calling **`start_auto_workflow`** ONCE so the local Agent Host engine handles planning, difficulty-tiered routing, context handoff, and retries automatically with minimal main-agent token usage.
   - **You (Antigravity Main Agent / 反重力 Gemini)**: Focus on communicating with the user, clarifying goals/constraints, launching Host Autopilot by default, handling lightweight/regular coding (`normal`/`easy`) when acting directly, and presenting the final plain-language Simplified Chinese report. Avoid burning tokens on repetitive step-by-step polling or manual prompt chaining!
   - **Codex (`codex`)**: Default **Planner** (produces the structured task outline with difficulty tiers first) and reserved strictly for the **hardest core coding tasks** (`difficulty="hard"`: complex algorithms, core architecture refactoring, tough root-cause debugging).
   - **Regular / Flexible Coding Pool (`反重力 Gemini` / `gemini` / `kimi` / `cursor` / registered custom agents)**: Handle regular/normal/easy coding, UI tweaks, scripts, unit tests, and routine code reviews to conserve Codex quota. **`claude` is excluded from the regular coding pool by default.**
   - **Gemini (`gemini`)**: Default **Web Search, Research & Text Specialist** (`web_search`, `research`, `text`) as well as regular coding contributor, powered by Antigravity / local Gemini CLI.
2. **Transparency & Visual Console**:
   - Explicitly display the dispatched goal/command and summarize the execution trace in Simplified Chinese.
   - Offer the clickable side-pane pill `[Agent Host](sidecar://agent-host/agent_host_board/)` so the user can watch live progress, approve/retry workflows, or launch new Autopilot workflows directly in the UI with **0 Antigravity tokens**.
