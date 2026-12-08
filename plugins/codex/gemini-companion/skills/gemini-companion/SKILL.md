---
name: gemini-companion
description: >-
  Use gemini_communicate before any final reply that explains technical facts,
  causes, impacts, or trade-offs, even a two-sentence follow-up, without an
  explicit plugin mention. Codex verifies the facts; Gemini writes the final
  user-facing answer, which Codex fact-checks and delivers unchanged.
  Pure acknowledgements and execution receipts with no explanation may be sent
  directly; honor explicit requests for Codex to answer directly. Also use the
  gemini-bridge MCP tools for documentation drafts, independent read-only reviews,
  and explicitly requested Gemini work or configuration.
---

# Gemini Companion

Codex owns technical decisions, implementation, tests, and all file edits. Gemini
has read-only agent tool permissions in every role. Follow the user's primary language,
preserve their intent, and use natural handoffs rather than rigid templates.
Send only task-relevant, non-secret context to Gemini; never send credentials,
private keys, or unrelated sensitive files. Provide a workspace only when its
contents are appropriate to disclose; otherwise use sanitized prompt-only excerpts.

## Communicate technical reasoning and engineering results

**Codex establishes the facts; Gemini explains them to the user.** Decide by
content, not length or complexity. Before any final reply that explains technical
facts, causes, impacts, or trade-offs, use `gemini_communicate`, even for a
two-sentence follow-up and without an explicit plugin mention. Pure
acknowledgements and execution receipts with no explanation may be sent directly.
An explicit request for Codex to answer directly takes precedence.

For example, "Is the ticket's root-cause analysis sound?" requires technical
judgment and an explanation, so invoke Gemini. "The comment was posted and read
back" is a pure execution receipt and can be delivered directly. Requests such as
"Explain it more intuitively" or "Use plain language" also require the
communicator.

### Handoff: ask Gemini to write the answer, not review Codex's prose

First investigate and establish the technical facts yourself. In the free-form
`message`, give Gemini:
- The original user question and relevant conversation context, with sensitive
  content redacted as needed.
- Verified facts, sufficient task-relevant evidence and links authorized for
  disclosure, including exact figures, citations, actual checks and their scope.
- Remaining uncertainties, assumptions, alternatives and constraints; distinguish
  observed results from inference and unverified claims.
- The user's language, requested format, length and audience; explicitly ask
  Gemini to write the complete final user-facing answer as ready-to-send body
  text, not an editorial review, critique, outline, or advice to Codex.

Use natural handoffs rather than a rigid template. Include `workspace_dir` only
when read-only inspection will improve accuracy and disclosure is authorized;
otherwise supply sufficient sanitized excerpts. Reuse the verified `session_id`
for the same discussion, role, and workspace if Gemini already participated;
otherwise start a fresh communicator session with the prior answer and context
when relevant. Inspect any `resume_fallback_reason` and ensure a fresh session
has all necessary context.

### Verify, revise if necessary, then deliver unchanged

Check the completed, successful tool result's `response` against the underlying
evidence: facts, numbers, citations/links, causal claims, uncertainties and the
actual verification scope. Never turn “unit tests passed; integration tests not
run” into “all tests passed.”

If there is a substantive error, send the concrete correction and supporting
evidence back to Gemini, asking for a complete revised answer. Reuse the
verified `session_id` in the same role and workspace; if resume is unavailable,
supply the original question, evidence, draft and corrections in a fresh session.
Fact-check the revised response again before delivering it. Do not silently fix
Gemini's draft yourself or use an unverified draft.

Once the response passes the fact-check, deliver its body **verbatim** as the
final answer: preserve Gemini's wording, structure, formatting and length. Do not
summarize, paraphrase, expand, reorganize, or append a second Codex explanation.
Only host-mandated additions may be placed outside the unchanged body. Use the
`response` text itself, not the surrounding MCP metadata. If a verified answer
cannot be obtained, follow the explicit fallback below instead of attributing
Codex's text to Gemini.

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
until `status: completed` and check `ok`. Poll the original job_id; never submit
a new request for the same handoff while that job is running. Use the sanitized
progress snapshot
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
files automatically. If the bridge detects hooks, explain the risk and let the
user choose whether to review/remove or explicitly allow the hooks, or authorize
a separate prompt-only collaboration with sanitized excerpts in the server's
temporary directory. Do not automatically retry a blocked workspace call with
different arguments to circumvent a safety decision.

If Codex's approval policy or automatic reviewer rejects a gemini-bridge call,
do not retry it, change arguments, or use an alternate route to bypass the
denial. Report once what was blocked and how the user can authorize it (a
plugin-scoped approval override in `~/.codex/config.toml` or scoped disclosure
authorization in `AGENTS.md` under automatic review). Continue locally only
where permitted; mark an explicitly requested independent Gemini review as
incomplete if not obtained.

For a temporary failure (e.g. a confirmed completed job with a transient
service error or timeout), retry the failed request at most once with the
appropriate timeout and verified session context, if still recoverable. Do not
treat a running job as a failure or duplicate an in-flight request. Do not
automatically retry permanent configuration/authentication errors or safety
policy denials. If agy is missing, advise checking PATH or setting `agy_bin` in
the user file. If authentication fails, advise launching `agy` interactively
to sign in.

If Gemini is still unavailable, or no fact-checked draft can be obtained, state
the concrete reason and continue with a permitted Codex answer, explicitly
labelled **“Gemini is unavailable this turn; Codex is answering instead.”** or
the equivalent in the user's language. For Chinese replies, use the exact
fallback label in the `gemini_communicate` tool description. Never imply that a
fallback answer was written by Gemini.
Safety and disclosure restrictions still apply to fallback answers. Mark an
explicitly requested independent Gemini review as incomplete if it could not
be obtained; never represent Codex's own review as Gemini's.
