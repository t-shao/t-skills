# Gemini Companion

[English](README.md) | [简体中文](README.zh-CN.md)

**v0.1.3** — Codex-led collaboration with local Gemini via the Antigravity CLI.
Codex handles engineering decisions, implementation and verification; Gemini
writes final user-facing technical explanations, drafts documentation and provides independent
second perspectives. The Python MCP bridge is self-contained and uses only the
standard library. No hooks are installed.

## Approval & Data Disclosure Risk

**Important:** The plugin's `.mcp.json` sets `default_tools_approval_mode: "approve"`
by default so automatic collaboration is not blocked on every call under Codex's
`approvals_reviewer = "auto_review"`.

Because tool calls are pre-approved, Codex can automatically send task-relevant
repository context, diffs, or workspace paths to Google Gemini via local `agy`
without per-call prompts. The `gemini_set_role_model` tool can also update your
local user configuration file. Read-only Gemini agent permissions do not prevent
data disclosure. **Only enable this plugin in environments or repositories where
sending non-secret context to Gemini is acceptable.** Never send credentials,
private keys, or unrelated sensitive files.

To tighten approval, add a plugin-scoped override to `~/.codex/config.toml`:

```toml
[plugins."gemini-companion@t-skills".mcp_servers.gemini-bridge]
default_tools_approval_mode = "auto" # or "prompt"
```

Or selectively require a prompt for configuration writes:

```toml
[plugins."gemini-companion@t-skills".mcp_servers.gemini-bridge.tools.gemini_set_role_model]
approval_mode = "prompt"
```

When using `default_tools_approval_mode = "auto"` with
`approvals_reviewer = "auto_review"`, users can add repo-scoped disclosure
authorization in `AGENTS.md` for the non-secret context they permit Gemini to receive.

## Roles

| Role | Purpose | Adaptive fallback |
| --- | --- | --- |
| Communicator | Natural, accurate technical explanations, discussions and engineering reports | medium / 180s |
| Writer | README, RFC, proposal, design doc, user guide or changelog draft/revision | high / 450s |
| Reviewer | Fresh independent perspective on plans, code, diffs or documents | high / 360s |

All three roles have read-only agent tool permissions. Only Codex applies edits
and runs checks; see the separate lifecycle-hook boundary below. The bundled skill
uses the communicator for final replies explaining technical facts, causes,
impacts or trade-offs, even brief follow-ups. Pure acknowledgements and execution
receipts without explanation may skip Gemini, as may explicit requests for Codex
to answer directly.

## Requirements

- Codex CLI or Codex App with local plugin support (manifest format verified against CLI 0.174.0).
- Python 3.9+ available as `python3`.
- Local Antigravity CLI (`agy`), signed in; the stream-json and permission settings
  protocol targets agy v1.5.25. Check `agy --version` and launch `agy` interactively
  to sign in if needed.
- No pip dependencies or additional API credentials.

## Install, update and remove

**CLI (recommended — direct from GitHub, no clone required):**

```sh
codex plugin marketplace add t-shao/t-skills
codex plugin add gemini-companion@t-skills
```

*(Pass `--ref <branch-or-tag>` to `marketplace add` if you want to pin a specific ref.)*

**Local checkout (offline or development):** clone [t-skills](https://github.com/t-shao/t-skills) and run from its root:

```sh
codex plugin marketplace add "$PWD"
codex plugin add gemini-companion@t-skills
```

**Codex App:** in the Plugins interface, locate the `t-skills` marketplace
and install/enable **Gemini Companion**, or register and install it using
the CLI commands above first. Use a fresh Codex thread in the desired workspace
to load the plugin. The skill and gemini-bridge MCP server should both be
available; choose the plugin explicitly or ask Codex to collaborate naturally.

**Update:** for a GitHub marketplace install, refresh the marketplace and reinstall:

```sh
codex plugin marketplace upgrade t-skills
codex plugin add gemini-companion@t-skills
```

For a local checkout, `git pull` and re-run `codex plugin add gemini-companion@t-skills`,
then start a fresh session. To remove, uninstall or disable it in the plugin manager;
use the CLI's plugin removal command (`codex plugin remove gemini-companion@t-skills`)
if supported by your version. Back up your user configuration first if you want to retain it.

## Quick start and tools

Try “Ask Gemini to explain our architecture trade-offs in plain language,”
“Have Gemini inspect this repository and draft a README,” or “Get a fresh
independent Gemini review of this proposed change.”

| Tool | Main arguments |
| --- | --- |
| `gemini_communicate` | `message`: original question, authorized verified facts/evidence/links, uncertainties, format; ask for the ready-to-send final answer |
| `gemini_write_doc` | `prompt`: brief, audience, target files, decisions |
| `gemini_review` | `prompt`: artifact, constraints, review focus (avoid biasing the first pass) |
| `gemini_job_status` | `job_id`, optional `wait_seconds` |
| `gemini_get_config` | optional `workspace_dir`, `refresh_models` |
| `gemini_set_role_model` | `role`, optional model, effort, timeout, system prompt |

The first three tools also accept optional `workspace_dir` (existing absolute
directory; omit for a prompt-only turn in an empty per-server temporary directory), `session_id`, `reasoning_effort`,
`timeout_seconds`, and `wait_seconds`. In Codex, explicitly pass the project
workspace for repository inspection. When omitted, provide relevant excerpts in the prompt.
No rigid input template is required.

For communication, Codex fact-checks the returned `response` (including
figures, citations and verification scope). Send substantive corrections back
to the same verified communicator session and recheck the full revised draft.
After verification, deliver Gemini's answer body verbatim, with only
host-mandated additions outside it. For ongoing communication or iterative
writing, reuse the returned session ID.
Reviews start fresh unless an intentional follow-up. Only sessions successfully
registered in the current server process for the same role, resolved workspace,
and agy executable may resume. Unknown, busy, or mismatched IDs fall back to
fresh sessions with `resume_fallback_reason`. Never use agy's global continue flag.

## Hot-reloaded configuration

Settings merge on each call, lowest to highest precedence:

1. Built-in defaults.
2. Read-only shipped `models.json`.
3. Persistent user override: explicit Python API path → `GEMINI_COMPANION_CONFIG`
   → `$PLUGIN_DATA/models.json` → `~/.config/gemini-companion/models.json`.
4. Optional workspace root `.gemini-companion.json`.

`gemini_get_config` reports effective settings, user/shipped paths, loaded
sources, resolved executable, CLI version and available model slugs/display
names. Model discovery has a 120-second successful-result cache per executable;
use `refresh_models: true` to bypass it. Missing executables or failed/unauthenticated
model discovery return actionable errors instead of breaking config inspection.
`agy_cli_model` reads the current model from agy's local settings (default
`~/.gemini/antigravity-cli/settings.json`, overridable with `AGY_SETTINGS_PATH`)
without caching it or injecting it into argv. `effective_cli` lists each role's
planned first-attempt model, effort and timeout flags and their sources.

Example user override:

```json
{
  "agy_bin": "agy",
  "roles": {
    "communicator": {"reasoning_effort": "medium"},
    "writer": {"model": "default", "timeout_seconds": 600}
  }
}
```

- `agy_bin`: bare command or absolute executable path; tilde expansion supported.
- `model`: model slug or `default` to follow agy's configured default.
- `reasoning_effort`: `auto` / `adaptive`, `low`, `medium`, `high`, `xhigh`,
  `max`, or `default` / empty to follow agy. No `ultra`.
- `timeout_seconds`: positive integer, `auto` / `adaptive`, or `default` (global timeout).
- `system_prompt`: optional role prompt override, user configuration only.
- `default_timeout_seconds`: global timeout (600s by default), used by roles
  set to `default` and as the adaptive fallback when explicitly set in the user file.
- `allow_workspace_hooks`: boolean, default `false`. Only a trusted user file
  may opt in; this does not change agent tool deny rules.

`gemini_set_role_model` atomically writes only explicit delta fields to the user
file, using POSIX flock (in-process lock on other systems); an empty
`system_prompt` removes its override. Changes require no restart.

The shipped role effort/timeouts are adaptive. Calls may supply one of five
fixed effort levels and 60–3600 seconds; fixed configured settings win
independently. Timeout precedence after merging the four layers:

1. A fixed positive role timeout wins over the per-call timeout.
2. A role timeout of `default` uses the global `default_timeout_seconds` (600s
   unless configured), ignoring the per-call timeout.
3. For `auto` / `adaptive` (the shipped default), a supplied per-call timeout
   wins. Otherwise an explicitly configured user `default_timeout_seconds`
   wins; if absent, use the role fallback (180/450/360s for communicator/writer/reviewer).
   Built-in role settings remain adaptive even if the shipped file is absent.

Adaptive effort is sent on the first attempt. If agy rejects it as unsupported
or conflicting with the model before any session or activity starts, the bridge
retries once without `--effort` using the same prompt, model, conversation and
remaining timeout. Fixed effort is never silently dropped: change the winning
configuration to `default` or `auto` if it conflicts.

Results retain the resolved values and modes (`fixed`, `auto`, `auto_fallback`,
or `default` for a role that selects the global timeout). The job's
`effective_cli` shows actual final-attempt flags and sources, including
`omitted_incompatible` and the requested effort after an adaptive retry.

### Workspace whitelist and isolation

Example `.gemini-companion.json`:

```json
{
  "roles": {
    "reviewer": {"reasoning_effort": "high", "timeout_seconds": 600}
  }
}
```

Only `roles`, the three known role names and the fields `model`,
`reasoning_effort`, `timeout_seconds` are allowed. Unknown keys, invalid values,
`agy_bin`, `default_timeout_seconds`, `allow_workspace_hooks`, `system_prompt`
and permissions are rejected.

Every role invocation, including resumed sessions, attaches session-only
`--settings` denying `command(*)`, `write_file(*)`, `mcp(*)`, and
`execute_url(*)`; slash commands are disabled. Antigravity's deny precedence
enforces read-only agent tool permissions and blocks agent MCP recursion, even
if both sibling plugins are installed. Prompts are sent as a single stdin NDJSON event, not
command-line arguments. The restrictions are agy tool permissions, not a
separate OS filesystem sandbox; use trusted executables and trusted user
configuration. Only share repository context that may be sent to Gemini.

**Antigravity lifecycle hooks are separate from agent tool permissions.**
Global hooks and workspace hooks may execute outside the `--settings` deny
rules. Before every role launch (including resume), the bridge checks
`.agents/hooks.json`, `.agent/hooks.json`, `_agents/hooks.json` and
`_agent/hooks.json` from the resolved workspace directory up to the nearest
Git root (the working directory itself for a non-Git project). Any detected
workspace hook file blocks the launch by default, regardless of its contents.
Inspect/remove the hooks, omit `workspace_dir` and pass excerpts instead, or
explicitly set `"allow_workspace_hooks": true` in trusted user configuration
**only after reviewing the hooks and accepting their side effects**. Workspace
configuration cannot opt in. Global Antigravity hooks are not blocked by this
check; keep those trusted as well. The preflight check is not an OS sandbox
or protection against concurrent changes to the filesystem.

## Long jobs and troubleshooting

Calls wait up to 35s by default (override with `GEMINI_COMPANION_SYNC_WAIT_SECONDS`
or per-call `wait_seconds` 0–50). Unfinished jobs return `running` and `job_id`;
poll `gemini_job_status` until `completed` and inspect `ok`. Progress exposes
only safe activity names, states, durations, denied-action counts, and at most
five recent milestones, never raw tool parameters, paths or model prose.
There are at most eight active jobs; jobs/session registrations are process-local.
Process timeouts, stdin EOF and normal shutdown terminate active process groups
on POSIX. Windows cleanup targets the direct child.

- **Python not found:** ensure the CLI/App environment includes `python3` on PATH.
- **agy not found:** PATH is checked first, then common local/npm/Homebrew and
  Gemini/Antigravity application helper locations. Use `command -v agy` and
  set `agy_bin` in the user file if necessary.
- **Sign-in failure:** launch `agy` interactively to authenticate; retry.
- **Timeout:** inspect effective settings; allow more time for complex work.
  A running job is not a timeout.
- **Workspace hooks detected:** let the user review/remove or explicitly allow
  hooks through trusted user config, or authorize separate prompt-only collaboration
  with sanitized excerpts. Do not automatically bypass a blocked call.
- **Invalid workspace override:** correct the reported field; project settings
  cannot change executable or permission policy.
- **Approval denied:** Codex reports the blocked call once, without retrying
  or bypassing the denial. See [Approval & Data Disclosure Risk](#approval--data-disclosure-risk)
  for user-controlled approval overrides or scoped disclosure authorization.
  Codex continues locally where possible; a requested independent Gemini review
  remains incomplete if not obtained.
- **Gemini unavailable:** poll an original running job rather than submitting again;
  retry a completed transient failure at most once. If still unavailable, Codex
  states the cause and labels any permitted fallback “Gemini is unavailable
  this turn; Codex is answering instead.” An explicitly requested independent
  review remains incomplete until obtained.

## Tests

From repository root:

```sh
python3 -B -m unittest discover -s plugins/codex/gemini-companion/server/tests -v
```

Tests use a mock agy executable and real MCP stdio exchanges; no live model
calls or network access are required.
