# Codex Companion

[English](README.md) | [简体中文](README.zh-CN.md)

**v0.3.0** — Gemini-led collaboration with local Codex in Antigravity, combining Gemini's communication, synthesis, and documentation with Codex's dual-perspective design discussions, focused implementation, and independent verification. The MCP server uses only the Python standard library.

## Responsibilities

| Stage | Lead | Behavior |
| --- | --- | --- |
| Everyday Q&A, reports, docs | Gemini | Respond directly; no unnecessary Codex calls |
| Design / architecture | Gemini + Critic and Pragmatist | Parallel read-only council: challenge assumptions and keep scope focused; converge in one or two rounds |
| Approved implementation | Executor | Implement with `workspace-write` and run self-checks; Gemini reports results |
| Major change verification | Verifier | Fresh independent session: `review` (read-only), `test_and_review` (temporary test writes only; no source edits), or `git_review` (Git diff review) |

## Prerequisites

- Antigravity with plugin support.
- Python 3.9+ available as `python3`.
- Codex CLI installed and authenticated. Run `codex --version` and, if needed, `codex login`.
- No pip dependencies or separate API credentials for the bridge.

## Install, upgrade, uninstall

From the cloned [t-skills](https://github.com/t-shao/t-skills) repository root:

```sh
agy plugin install "$PWD/plugins/agy/codex-companion"
agy plugin list
```

Alternatively, copy this entire folder into `~/.gemini/config/plugins/` or register the checkout's absolute plugin-parent path in the personal `plugins.json` manifest as described in the [repository README](../../../README.md). Enable/disable the plugin in Antigravity's plugin manager; this controls the rules, skill, and MCP server together.

To upgrade, obtain the new version and reinstall the plugin folder (or replace the manually copied folder). Start a fresh session to load updated code. For development registration, update the checkout instead. Before upgrading from v0.2.x, save any customized settings from the old bundled `models.json` and transfer only the desired overrides into the persistent user file described below; never overwrite the new shipped defaults.

To uninstall an installed copy, use `agy plugin uninstall codex-companion` or the plugin manager. For manual copies, remove the installed plugin folder; for development registration, remove its registry entry. Back up the user file before uninstalling if you want to retain settings.

## Quick start

Ask Gemini to discuss a design before editing, implement an approved plan with tests, or independently review a major change. Gemini follows the user's primary language for discussion and reporting.

The seven MCP tools are `codex_council_discuss`, `codex_ask_role`, `codex_execute`, `codex_verify`, `codex_get_config`, `codex_set_role_model`, and `codex_job_status`. Council and Executor support session continuation; Verifier starts independently. Discussion roles are always read-only.

Discussion roles resume only sessions verified as read-only for the same role and workspace in the current MCP server process. Unknown or mismatched sessions (including those from before a server restart) start a new read-only session with `resumed: false` and `resume_fallback_reason`. The Verifier's `review` mode is always read-only even if its configured sandbox is writable. In `git_review` mode the CLI uses built-in review instructions for the selected diff scope; custom prompts are not applied (`prompt_applied: false`). Use `review` or `test_and_review` for custom review instructions.

## Hot-reloaded configuration

Each call merges four layers from lowest to highest priority:

1. Built-in fallback defaults.
2. Read-only shipped `models.json` in the plugin directory.
3. Persistent user overrides in a separate `models.json`.
4. Optional workspace-root `.codex-companion.json` (limited whitelist).

The user file is selected in order: explicit Python API config path, `CODEX_COMPANION_CONFIG` environment variable, `$PLUGIN_DATA/models.json` when Antigravity provides a data directory, otherwise `~/.config/codex-companion/models.json`. The shipped file is not rewritten. Call `codex_get_config` to view `active_config`, `user_config_path`, `shipped_config_path`, `codex_cli_defaults` and `available_codex_models` (local cache). The metadata lists loaded sources in merge order.

Edit the user file manually or ask Gemini to call `codex_set_role_model`. The tool atomically persists only the specified fields and serializes concurrent tool updates using a file lock on POSIX (an in-process lock elsewhere); settings take effect without a restart. For example, a user override could be:

```json
{
  "codex_bin": "codex",
  "roles": {
    "executor": {
      "model": "default",
      "reasoning_effort": "high"
    }
  }
}
```

- `model`: a model slug or `"default"` to follow the Codex CLI configuration (normally `~/.codex/config.toml`, or under `CODEX_HOME`).
- `reasoning_effort`: `"auto"` / `"adaptive"`, fixed `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, or `"default"` / empty string to defer to Codex.
- `timeout_seconds`: `"auto"` / `"adaptive"` or a positive integer.
- `sandbox`: `read-only`, `workspace-write`, or `danger-full-access`; Critic and Pragmatist are forced read-only. Only use broader permissions in trusted contexts. Verifier's `test_sandbox` defaults to `workspace-write`.
- Optional `system_prompt` overrides a role prompt; setting it to an empty string through the tool removes the user override.
- Trusted user settings also support `extra_config` (Codex CLI config arguments), `default_timeout_seconds`, and `discussion_max_rounds`. Shipped defaults are 600 seconds and two rounds respectively; per-role settings take precedence for actual execution timeouts.

### Safe workspace overrides

A workspace-root `.codex-companion.json` may contain **only** the top-level `roles` key, with the four known role names and these fields: `model` (nonempty slug or `default`), `reasoning_effort` (valid string above), and `timeout_seconds` (positive integer or adaptive alias).

```json
{
  "roles": {
    "executor": {
      "model": "default",
      "reasoning_effort": "xhigh",
      "timeout_seconds": 900
    }
  }
}
```

All other keys and invalid values are rejected with a clear error, including `codex_bin`, `default_timeout_seconds`, `sandbox`, `test_sandbox`, `extra_config`, `system_prompt`, and unknown roles. Project settings cannot grant themselves more privileges or change the executable. Keep sensitive or privileged settings in your trusted user file.

### Adaptive effort and timeouts

All four shipped roles default to `"auto"` for both settings. Gemini may independently supply effort and timeout to council, ask, execute, and verify calls. Fixed user or workspace settings take precedence; for example, a fixed effort does not prevent the timeout from adapting.

- Omitted adaptive values fall back to `high` effort and role timeouts: Critic/Pragmatist 300s, Executor 900s, Verifier 450s.
- Per-call effort must be one of the six fixed levels; per-call timeout must be an integer and is clamped to 60–3600 seconds. Fixed positive timeouts are not clamped.
- Results include effective `reasoning_effort`, `timeout_seconds`, and their respective `*_mode` values: `fixed`, `auto`, or `auto_fallback`.

### Long-running jobs

Council, ask, execute, and verify wait synchronously for 45 seconds by default; set `wait_seconds` to 0–150 seconds per call. Fast jobs return the completed result directly. If work continues past the wait limit, the tool returns `status: "running"` and a `job_id` with a live `progress` snapshot as compact JSON without stopping Codex. The snapshot contains a monotonic sequence number and per-role state, phase, safe activity summaries, activity/output ages, command/reconnect counts and up to four recent milestones per role. Council roles update independently; snapshots include a separate, sanitized latest agent stage note (`latest_agent_note`, up to 240 characters), up to 15 recent changed paths (`files_changed`) and the cumulative count of unique paths reported by `file_change` events (`files_changed_count`), plus redacted command summaries with useful subcommands and relative targets. Agent notes are not repeated in activity summaries or milestones. Matched command start/update/completion events share one milestone, moved to the latest position when updated. Command summaries use `run:`, `ok:`, `exit <code>:`, or `done:` (unknown exit code). Each poll returns a fresh snapshot including the latest note, even if no new events arrive. Raw output, heredoc bodies, and patches are not included. Built-in Git review exposes output freshness without JSONL event details. Reconnect warnings and turn completion events are not final process results.

Before each subsequent poll, Gemini should give the user a 1–2 sentence update in their primary language based on the latest snapshot. Call `codex_job_status` with that ID (prefer omitting `wait_seconds`; defaults to 45 seconds; `CODEX_COMPANION_SYNC_WAIT_SECONDS` overrides the default) until `status: "completed"`, then inspect `ok` and the result. A wait of zero polls immediately. Jobs live in the current MCP server process; restarting it loses the job registry. Closing MCP stdin or shutting down normally terminates active Codex subprocesses (entire process groups on POSIX). If an oversized JSONL line makes the fallback reply uncertain and the final message file is empty, the job reports failure rather than returning an old reply. A Council role failure does not discard a successful reply from the other role.

## Troubleshooting

- **GUI cannot find `python3`:** ensure the GUI's environment includes Python on PATH. If needed, use the actual absolute Python executable path in the local development copy's `mcp_config.json` `command` field, then restart/reload the plugin. Keep this machine-specific change out of the repository.
- **GUI cannot find `codex`:** the default is resolved via PATH, then the common executable locations `~/.local/bin/codex`, `/opt/homebrew/bin/codex`, `/usr/local/bin/codex`, and `~/.npm-global/bin/codex`. If none works, locate the binary with `command -v codex` and set its path as `codex_bin` in the user file (locate it with `codex_get_config`). Tilde paths are supported.
- **Authentication or network failure:** verify the local Codex CLI works, log in again if necessary, and check connectivity.
- **Timeout or invalid configuration:** inspect effective settings and errors, use a larger timeout where appropriate, or correct offending workspace fields. A running job is not a timeout; poll its status.

If Codex is unavailable, Gemini should explain the cause and ask whether to wait for recovery or temporarily take over.

## Tests

From the repository root:

```sh
python3 -B -m unittest discover -s plugins/agy/codex-companion/server/tests -v
```

The tests use a mock Codex executable and real MCP stdio exchanges; no live model calls are required.
