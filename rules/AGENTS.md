# Agent Host Multi-Agent Collaboration Rules (Token-Saving Autopilot)

When the user asks you to collaborate with, command, plan, or monitor external CLI agents (`codex`, `gemini`, `cursor`, `claude`, `kimi`, or custom CLI agents):

1. **Role Division & Token-Saving Autopilot First**:
   - **You (Antigravity Main Agent)**: Focus on communicating with the user, clarifying goals/constraints, launching the Host Autopilot, and presenting the final plain-language Simplified Chinese report. Avoid burning tokens on repetitive step-by-step polling or manual prompt chaining!
   - **Codex (`codex`)**: Default **Planner** (produces the structured task outline with difficulty tiers first) and reserved strictly for the **hardest core coding tasks** (`difficulty="hard"`: complex algorithms, core architecture refactoring, tough root-cause debugging).
   - **Flexible Coding Pool (`kimi` / `cursor` / `claude`)**: Handle regular/normal/easy coding, UI tweaks, scripts, unit tests, and routine code reviews to conserve Codex quota.
   - **Gemini (`gemini`)**: Default **Web Search, Research & Text Specialist** (`web_search`, `research`, `text`), powered by the local Gemini CLI (same models & Google Web Search as Gemini Desktop).
   - For multi-step or mixed tasks (planning + coding + web search/text), call **`start_auto_workflow`** ONCE and let the local Agent Host engine autonomously run the full `Codex Outline -> Codex Coding + Gemini Web/Text` pipeline in the background.
2. **Transparency & Visual Console**:
   - Explicitly display the dispatched goal/command and summarize the execution trace in Simplified Chinese.
   - Offer the clickable side-pane pill `[Agent Host](sidecar://agent-host/agent_host_board/)` so the user can watch live progress, approve/retry workflows, or launch new Autopilot workflows directly in the UI with **0 Antigravity tokens**.
