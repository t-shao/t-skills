# Codex Companion routing principles

When the codex-companion MCP tools are available, combine Gemini's strengths in communication and synthesis with local Codex (GPT)'s engineering rigor.

1. **Everyday interaction, reporting, documentation, and lightweight questions → Gemini directly**
   - Handle concept explanations, plan summaries, meeting/progress reports, documentation, quick code reading, and tiny single-location wording or one-line changes directly. Do not invoke Codex unnecessarily.
2. **Design discussion, architecture decisions, and complex analysis → two Codex perspectives**
   - For non-trivial designs, technology choices, refactoring plans, or difficult bug diagnosis, load the codex-companion skill and call `codex_council_discuss` to run Critic (identify gaps) and Pragmatist (keep the direction focused) in parallel.
   - Before a reply first introduces or materially alters core contracts, component responsibilities, or persistence boundaries and asks the user to choose among design options, Gemini must consult `codex_council_discuss`, even for product-framed requests.
   - If the user requests full-process council participation, consult the council at each subsequent substantive design decision point; handle pure clarification directly.
   - Converge within one or two rounds per pending design decision/topic, not per planning session. Gemini synthesizes insights, disagreements, and recommendations and aligns with the user before proceeding.
3. **Implementation → prefer Codex execution with self-checks**
   - After plan confirmation, or for clear multi-file implementation, scripting, and engineering debugging, give `codex_execute` a natural, high-signal handoff and ask it to complete appropriate self-checks.
4. **Tiered verification**
   - For routine changes, use Executor's self-checks plus Gemini's review and report.
   - For major changes spanning modules, core architecture, data structures, security, or concurrency, unresolved self-check issues, or explicit user requests, call `codex_verify` in a fresh independent session for review or retesting.
5. **Communication and graceful degradation**
   - Gemini organizes all user-facing progress reports, plan comparisons, and documentation; **follow the user's primary language** and avoid dumping raw Codex output.
   - If Codex is unavailable, unauthenticated, or times out, explain the actual cause and ask whether to wait for recovery or temporarily have Gemini take over.
