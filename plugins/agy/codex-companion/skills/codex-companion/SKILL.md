---
name: codex-companion
description: >-
  Orchestrate dual-model collaboration between Gemini (communication, synthesis, documentation)
  and local Codex/GPT via the codex-companion MCP tools (Critic + Pragmatist design council,
  Executor implementation with self-check, and independent Verifier review). Use for non-trivial
  design discussions, architecture decisions, engineering execution, independent verification, or
  inspecting/updating Codex role models.
---

# Codex Companion collaboration workflow

Combine complementary strengths naturally: Gemini clarifies intent, synthesizes information, and writes documentation; Codex provides independent technical reasoning, focused implementation, and objective verification. Avoid rigid forms that constrain its reasoning. For all user-facing interaction and summaries, **follow the user's primary language**.

## Adapt reasoning effort and timeouts to task complexity

When a role is configured as `"auto"` (or `"adaptive"`), Gemini can supply `reasoning_effort` and `timeout_seconds` when calling the council, single-role, execution, or verification tools:

- Light analysis, local changes, or quick review: `medium`, about 180–300 seconds.
- Typical plans, multi-file implementation, or ordinary testing: `high`, about 300–600 seconds.
- Complex architecture, large refactors, or slow tests: `xhigh` / `max`, about 900–1800 seconds.

Treat these as guidelines; adjust for workload, test duration, and risk. If omitted, role-specific fallbacks apply. Fixed settings take precedence independently and cannot be overridden by per-call values. Use the effective settings in the result; adaptive timeouts are clamped to 60–3600 seconds.

### Continue long-running jobs asynchronously

An MCP tool call waits synchronously for up to **45 seconds** by default, below the client's approximately three-minute limit. Set `wait_seconds` to 0–150 if needed; `CODEX_COMPANION_SYNC_WAIT_SECONDS` overrides the default. If a `codex_*` call returns `status: "running"` and a `job_id`, Codex is still working in the background, not failing. Each running response includes a live `progress` snapshot. Before every subsequent `codex_job_status(job_id=...)` call, give the user a brief 1–2 sentence natural-language update in their primary language using the latest snapshot: naturally summarize the key details, such as `latest_agent_note`, changed paths in `files_changed` (and `files_changed_count`), the running or recently completed command, which Council role has finished, reconnect warnings, or time since the last activity/output. Do not mistake a reconnect or quiet period for failure. Continue until `status: "completed"`; inspect the final result and its `ok` field. Prefer omitting `wait_seconds` in `codex_job_status` to use the default 45-second wait; do not routinely pass 90–120 seconds and leave the user waiting longer. Poll immediately with `wait_seconds=0` when needed.

## Phase 1: Dual-role design council

Use for requirements design, architecture and technology choices, multi-module refactoring plans, or complex diagnosis and repair options.

1. **Establish context:** Gemini first understands the user's intent and relevant constraints; clarify ambiguous requirements if necessary.
2. **Call `codex_council_discuss` in parallel by default:** In `topic_prompt`, clearly separate user-confirmed goals/outcomes, proposed implementation options/inferences, and open initial-scope questions. Do not frame unreviewed technical mechanisms as confirmed decisions. Include relevant constraints and `workspace_dir`. Critic challenges the design; Pragmatist tests scope and minimality. Both roles are read-only.
   - Reserve sequential `codex_ask_role` calls for explicit dependencies, e.g. proposing a minimal baseline before challenging it or trimming a concrete risk list.
   - Check each role's individual `ok` field: top-level `ok` means at least one role succeeded, not both. Never present a single-role result as dual-role consensus.
3. **Converge per design topic/decision:** Apply `discussion_max_rounds` (default two) to each pending topic, not the whole planning session. One round suffices when both roles succeed, a minimal viable baseline was considered, key assumptions are grounded, and remaining differences cannot change the immediate decision. Before deciding:
   - Ask the user directly if the only gap is an undecided product/scope commitment; another model round cannot choose product priorities.
   - Even if both roles agree, if a proposal adds new core persistent state, central storage, or a cross-component contract and neither role has shown which confirmed initial-scope scenario fails without it, run a targeted brake check with `codex_ask_role(role="pragmatist", session_id=...)`.
   - Otherwise, resume one or both roles only if a concrete counterexample or scope conflict could change the decision. For a single-role follow-up, pass the relevant role's `session_id` and the other role's key argument in `prompt`; for dual resume, use `critic_session_id` / `pragmatist_session_id` and the corresponding `*_extra_context` fields.
   - Reuse the same topic's session IDs across follow-ups and check `resumed` and `resume_fallback_reason`. Resume requires a verified read-only session for the same role and workspace in the current server process; on fallback, use the new session ID and provide necessary context again.
   - At convergence or the topic's round limit, Gemini summarizes consensus, disagreements, the recommendation, and trade-offs requiring the user's decision.

For a quick single perspective, call `codex_ask_role` with `critic` or `pragmatist`.

## Phase 2: Natural handoff and rigorous execution

Use after plan approval or for clearly defined coding, multi-file changes, tests, or engineering debugging.

1. Call `codex_execute` with a natural engineering handoff: final goal and agreed decisions, constraints (what not to change, compatibility and edge cases), main files or directories, required `workspace_dir`, and expected checks, including the repository's own coding standards and check commands (from AGENTS.md, README, etc.).
2. If self-checks fail, reuse the returned `session_id` in another execution call to diagnose and fix them in context. If Executor reports a major design contradiction, missing prerequisite, or decision requiring a change in direction, bring it back to the user instead of guessing.

## Phase 3: Tiered independent verification

For routine changes, use Executor's actual self-check results and Gemini's review of the changes and outcomes.

For major changes, call `codex_verify` in a **fresh independent session** without Executor's context when any of these apply:

- Broad changes/refactoring across modules or core files;
- Core architecture, persistence/migration, security permissions, concurrency, or release/build configuration;
- Unresolved warnings or uncertain boundaries from self-checks, or an explicit request for independent review.

Choose the mode:

- `review`: read-only in-depth review (default).
- `test_and_review`: independently reproduce tests and review; temporary test writes are allowed, but never modify application source.
- `git_review`: invoke `codex review` for uncommitted changes, a specified base branch, or a commit. The CLI uses built-in review instructions for the diff scope; custom prompts are not applied. Use `review` or `test_and_review` when custom review instructions are needed.

## Phase 4: Gemini synthesis, reporting, and documentation

Gemini turns Codex's technical output into a clear report: key changes, actual verification results, remaining risks, and suggested next steps. Gemini writes and updates documentation. Always **follow the user's primary language**.

## Inspect and hot-update models

Call `codex_get_config` to view effective role settings, the user and shipped configuration paths, Codex CLI defaults, and the available models in its local cache. Call `codex_set_role_model` to update a role's model, reasoning effort, timeout, sandbox, or custom prompt in the persistent user configuration. Changes take effect immediately without restarting. Workspace overrides may take precedence for allowed fields.

## Failure and graceful fallback

If a tool reports authentication failure, unavailable network, missing executable, or timeout:

1. Explain the specific cause and appropriate recovery (e.g. run `codex login`, check the network/PATH, inspect `codex_get_config` for the user config path, or adjust the timeout). Base the diagnosis on the result's `failure_kind` (`network` / `timeout` / `auth` / `other`) and `stderr`, not on guesses such as "the prompt is too large".
   - `network`: retry once automatically; if it fails again, report it instead of retrying repeatedly. A longer timeout does not help.
   - `timeout`: relay `partial_response` (if present) to the user as incomplete output, then retry with a longer timeout or narrower scope.
2. Ask whether to wait for recovery and continue with Codex or let Gemini temporarily take over.
