---
name: gemini-companion
description: >-
  Collaborate with local Gemini through the gemini-bridge MCP tools for non-trivial
  technical discussions, clear engineering progress and final reports, documentation
  drafts, and independent read-only reviews. Use judgment to invoke Gemini when
  these tasks benefit from another perspective, and whenever the user explicitly
  requests Gemini collaboration or role configuration.
---

# Gemini Companion

Codex owns technical decisions, implementation, tests, and all file edits. Gemini
has read-only agent tool permissions in every role. Follow the user's primary language,
preserve their intent, and use natural handoffs rather than rigid templates.

## Communicate technical reasoning and engineering results

Automatically use `gemini_communicate` for substantive architecture/design
discussions, technology comparisons, trade-off analyses, complex bug explanations,
multi-step plans, and significant engineering progress or final reports. Skip
trivial quick answers, routine acknowledgements, and simple status messages.

First establish the technical facts yourself. Pass the user's goal/question,
your full relevant reasoning, alternatives, constraints, and observed evidence
in the free-form `message`. Include the absolute `workspace_dir` when repository
inspection will improve accuracy. Do not compress away important qualifications.
Reuse the returned `session_id` for follow-up turns in the same discussion, role,
and workspace. If resume falls back to a fresh session, provide missing context.

Check Gemini's suggested explanation against the actual work and evidence before
using it. Never turn “unit tests passed; integration tests not run” into “all
tests passed.” Resolve inaccuracies yourself and deliver **one clean answer**
in the user's language, not competing Codex and Gemini reports.

## Write documentation

Use `gemini_write_doc` when drafting or substantially revising READMEs, RFCs,
technical proposals, design documents, user guides, and changelogs. Describe the
audience, intended scope, decisions, project conventions, and target files
naturally in `prompt`, with the absolute workspace path. Gemini can inspect
files but returns Markdown or scoped replacement text. Codex reviews for
accuracy, applies edits, and verifies the result. For refinement, reuse the
verified writer session ID.

## Independent review

Use `gemini_review` when a second perspective adds value to a plan, diff, code
area, or document, especially major changes or when explicitly requested.
Start fresh: give the artifact, relevant context and constraints, and desired
focus without biasing Gemini with your own verdict first. Evaluate its findings
against the code/evidence, then communicate actionable findings or apply
authorized corrections. Only reuse the reviewer session for focused follow-up.
Gemini agent tools cannot run tests, write files, execute commands, call MCP tools,
or execute URLs; Codex runs the actual checks and owns edits. Lifecycle hooks
are a separate boundary; see below.

## Adapt effort and continue background jobs

For auto/adaptive role settings, choose effort and timeout independently:
- Light communication: `medium`, approximately 180 seconds.
- Substantial documentation or review: `high`, approximately 360–600 seconds.
- Complex cross-module or architectural reasoning: `xhigh` or `max`, approximately 900–1800 seconds.

Per-call effort supports low/medium/high/xhigh/max; timeout accepts 60–3600
seconds. Fixed configuration wins independently. Omitted adaptive settings use
role fallbacks (communicator medium/180s, writer high/450s, reviewer high/360s),
except an explicitly configured user `default_timeout_seconds` replaces adaptive
timeout fallbacks. A role timeout of `default` uses the global timeout (600s
if unspecified) and ignores per-call timeouts.

Calls wait 35 seconds by default; `wait_seconds` accepts 0–50. A response with
`status: running` is not a failure. Continue via `gemini_job_status(job_id=...)`
until `status: completed` and check `ok`. Use the sanitized progress snapshot
to give useful brief updates in the user's language; do not invent details or
recursively invoke Gemini to rewrite its own progress. The environment variable
`GEMINI_COMPANION_SYNC_WAIT_SECONDS` sets the default. Jobs and verified sessions
belong to the current MCP process.

## Configure and recover

Use `gemini_get_config` (optional workspace and `refresh_models`) to inspect
the four merged configuration layers, local agy version, models, or errors.
Use `gemini_set_role_model` to update explicitly requested user settings; an
empty system prompt deletes its override. Changes take effect without a restart,
subject to allowed workspace overrides. Every invocation's `--settings` denies
agent tools `command(*)`, `write_file(*)`, `mcp(*)` and `execute_url(*)`.
Global and workspace Antigravity lifecycle hooks are separate from these
permissions. Workspace hooks are blocked by default; only trusted user config
can explicitly opt in via `"allow_workspace_hooks": true`. Global hooks are
not blocked and must be trusted. Do not enable hooks or remove workspace hook
files automatically. If the bridge detects hooks, explain the risk; omit
`workspace_dir` and pass relevant excerpts for a prompt-only collaboration
in the server's temporary directory, or let the user review and decide
whether to remove or explicitly allow the hooks.

If agy is missing, advise checking PATH or setting `agy_bin` in the user file.
If authentication fails, advise launching `agy` interactively to sign in.
If timed out or otherwise unavailable, explain the concrete failure, use a
larger appropriate timeout on retry if warranted, and answer directly or
continue the authorized work yourself when possible. Explicitly mark an
explicitly requested independent Gemini review as incomplete if it could not
be obtained; never represent Codex's own review as Gemini's.
