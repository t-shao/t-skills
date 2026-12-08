#!/usr/bin/env python3
"""Zero-dependency Stdio MCP Server bridging Antigravity (Gemini) and local Codex CLI (GPT)."""

from __future__ import annotations

import atexit
import json
import signal
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

# Ensure sibling modules resolve cleanly regardless of working directory
SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from codex_runner import JobProgressTracker, run_council, run_role, run_verify, shutdown_active_processes
from config_loader import (
    AUTO_VALUES,
    FIXED_EFFORTS,
    VALID_EFFORTS,
    VALID_ROLES,
    VALID_SANDBOXES,
    list_available_codex_models,
    load_config,
    read_codex_defaults,
    update_role_config,
)

SERVER_NAME = "codex-companion"
SERVER_VERSION = "0.3.1"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

DEFAULT_SYNC_WAIT_SECONDS = 45
MIN_SYNC_WAIT_SECONDS = 0
MAX_SYNC_WAIT_SECONDS = 150
MAX_COMPLETED_JOBS = 50
COMPLETED_JOB_TTL_SECONDS = 3600

_STDOUT_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()


@dataclass
class _Job:
    job_id: str
    tool: str
    workspace_dir: Optional[str]
    started_at: float
    progress: JobProgressTracker
    done_event: threading.Event = field(default_factory=threading.Event)
    finished_at: Optional[float] = None
    result: Optional[Dict[str, Any]] = None


_JOBS: Dict[str, _Job] = {}

ADAPTIVE_CALL_PROPERTIES = {
    "reasoning_effort": {
        "type": "string",
        "enum": list(FIXED_EFFORTS),
        "description": "Optional reasoning effort for this task; applies only when the role is configured as auto/adaptive.",
    },
    "timeout_seconds": {
        "type": "integer",
        "description": "Optional timeout in seconds; applies only when the role is configured as auto/adaptive (clamped to 60–3600).",
    },
    "wait_seconds": {
        "type": "integer",
        "minimum": MIN_SYNC_WAIT_SECONDS,
        "maximum": MAX_SYNC_WAIT_SECONDS,
        "description": (
            "Optional synchronous wait limit (default 45 seconds, range 0–150). If unfinished, returns running, job_id and a real-time progress snapshot "
            "while execution continues in the background to avoid the three-minute MCP call timeout."
        ),
    },
}

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "codex_council_discuss",
        "description": (
            "Run two read-only Codex design council roles in parallel: Critic (identify gaps, risks, and blind spots) and "
            "Pragmatist (keep scope focused, avoid over-engineering, and converge on a decision). Use for design, architecture, or complex diagnosis. "
            "Supply each previous session_id for focused follow-up."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **ADAPTIVE_CALL_PROPERTIES,
                "topic_prompt": {
                    "type": "string",
                    "description": (
                        "Explain the background and constraints concisely; clearly separate user-confirmed goals/outcomes, "
                        "proposed implementation options/inferences, and open initial-scope questions. "
                        "Do not frame unreviewed technical mechanisms as confirmed user decisions."
                    ),
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Absolute workspace path for read-only inspection; defaults to the current directory.",
                },
                "critic_session_id": {
                    "type": "string",
                    "description": "Optional previous Critic session_id to continue the same conversation.",
                },
                "pragmatist_session_id": {
                    "type": "string",
                    "description": "Optional previous Pragmatist session_id to continue the same conversation.",
                },
                "critic_extra_context": {
                    "type": "string",
                    "description": "Optional extra context for Critic, such as the Pragmatist’s key points from the previous round.",
                },
                "pragmatist_extra_context": {
                    "type": "string",
                    "description": "Optional extra context for Pragmatist, such as the Critic’s key risks from the previous round.",
                },
            },
            "required": ["topic_prompt"],
        },
    },
    {
        "name": "codex_ask_role",
        "description": (
            "Ask one read-only council role (critic or pragmatist) for a quick single-perspective review or follow-up."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **ADAPTIVE_CALL_PROPERTIES,
                "role": {
                    "type": "string",
                    "enum": ["critic", "pragmatist"],
                    "description": "Read-only role: critic (identify gaps) or pragmatist (scope and convergence).",
                },
                "prompt": {
                    "type": "string",
                    "description": "Natural-language question or follow-up for the role.",
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Absolute project workspace path.",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional previous session_id to continue the conversation.",
                },
            },
            "required": ["role", "prompt"],
        },
    },
    {
        "name": "codex_execute",
        "description": (
            "Hand an approved implementation plan to Codex Executor for implementation and self-checks (workspace-write by default). "
            "Supply session_id to iterate or fix issues in the same execution session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **ADAPTIVE_CALL_PROPERTIES,
                "task_prompt": {
                    "type": "string",
                    "description": "Describe the goal, key constraints, relevant paths, and expected checks as you would to an experienced engineer.",
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Absolute project workspace path where Codex reads, writes, and runs commands.",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional previous execution session_id for fixes or follow-up changes.",
                },
                "sandbox_override": {
                    "type": "string",
                    "enum": list(VALID_SANDBOXES),
                    "description": "Optional sandbox override for this call; defaults to the active executor configuration.",
                },
            },
            "required": ["task_prompt", "workspace_dir"],
        },
    },
    {
        "name": "codex_verify",
        "description": (
            "Start a fresh, independent Codex Verifier session to review or retest major changes without executor context. "
            "Modes: review (read-only review), test_and_review (run tests and review without editing application source), "
            "and git_review (inspect a Git diff using Codex CLI's built-in review instructions; custom prompts are not applied)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **ADAPTIVE_CALL_PROPERTIES,
                "prompt": {
                    "type": "string",
                    "description": "Describe the changes, acceptance criteria, and risks to focus on. In git_review mode, Codex uses its built-in review instructions for the chosen diff scope; custom prompts are not applied.",
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Absolute project workspace path.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["review", "test_and_review", "git_review"],
                    "description": "Verification mode, default review; choose test_and_review for independent test runs.",
                },
                "base_branch": {
                    "type": "string",
                    "description": "Optional for git_review only: compare against this base branch.",
                },
                "commit_sha": {
                    "type": "string",
                    "description": "Optional for git_review only: review this commit.",
                },
            },
            "required": ["prompt", "workspace_dir"],
        },
    },
    {
        "name": "codex_get_config",
        "description": (
            "Show active role settings merged from built-in, shipped, user, and optional workspace configuration, both configuration paths, "
            "Codex CLI defaults, and locally cached available models."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_dir": {
                    "type": "string",
                    "description": "Optional workspace path to include its .codex-companion.json overrides.",
                },
            },
        },
    },
    {
        "name": "codex_set_role_model",
        "description": (
            "Atomically update a role’s model, reasoning effort, sandbox, timeout, or custom prompt in the user configuration. Changes take effect without restarting."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {
                    "type": "string",
                    "enum": list(VALID_ROLES),
                    "description": "Role to update: critic, pragmatist, executor, or verifier.",
                },
                "model": {
                    "type": "string",
                    "description": "Model slug, or \"default\" to use the Codex CLI default.",
                },
                "reasoning_effort": {
                    "type": "string",
                    "enum": list(VALID_EFFORTS),
                    "description": "Fixed effort (low/medium/high/xhigh/max/ultra, default/empty string), or auto/adaptive to adapt per call.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": list(VALID_SANDBOXES),
                    "description": "Sandbox level; critic and pragmatist must remain read-only.",
                },
                "timeout_seconds": {
                    "oneOf": [
                        {"type": "integer", "minimum": 1},
                        {"type": "string", "enum": list(AUTO_VALUES)},
                    ],
                    "description": "Fixed timeout in positive integer seconds, or auto/adaptive to adapt per call.",
                },
                "system_prompt": {
                    "type": "string",
                    "description": "Optional custom role prompt; pass an empty string to restore the default.",
                },
            },
            "required": ["role"],
        },
    },
    {
        "name": "codex_job_status",
        "description": (
            "Poll and wait for a background Codex job. When another codex_* tool returns status='running' and job_id, "
            "briefly relay the latest progress to the user before calling this tool again. Returns a live progress snapshot while running."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Previously returned background job ID (e.g. job-a1b2c3d4).",
                },
                "wait_seconds": {
                    "type": "integer",
                    "minimum": MIN_SYNC_WAIT_SECONDS,
                    "maximum": MAX_SYNC_WAIT_SECONDS,
                    "description": "Optional wait in seconds (default 45, range 0–150; use 0 to poll immediately). Returns a live progress snapshot if still running.",
                },
            },
            "required": ["job_id"],
        },
    },
]


def _send_json(payload: Dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _STDOUT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _error_response(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _tool_result(data: Dict[str, Any], is_error: bool = False, compact: bool = False) -> Dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": (json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                         if compact else json.dumps(data, ensure_ascii=False, indent=2)),
            }
        ],
        "isError": is_error,
    }


def _resolve_wait_seconds(value: Any) -> float:
    if value is None:
        env_raw = os.environ.get("CODEX_COMPANION_SYNC_WAIT_SECONDS")
        if env_raw is not None and env_raw.strip():
            try:
                parsed = float(env_raw.strip())
            except ValueError:
                parsed = float(DEFAULT_SYNC_WAIT_SECONDS)
        else:
            parsed = float(DEFAULT_SYNC_WAIT_SECONDS)
    else:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("wait_seconds must be a number between 0 and 150.")
        parsed = float(value)
    return max(float(MIN_SYNC_WAIT_SECONDS), min(float(MAX_SYNC_WAIT_SECONDS), parsed))


def _prune_jobs_locked(now: float) -> None:
    completed = [j for j in _JOBS.values() if j.done_event.is_set() and j.finished_at is not None]
    for job in completed:
        if now - (job.finished_at or now) > COMPLETED_JOB_TTL_SECONDS:
            _JOBS.pop(job.job_id, None)
    remaining = [j for j in _JOBS.values() if j.done_event.is_set() and j.finished_at is not None]
    if len(remaining) > MAX_COMPLETED_JOBS:
        remaining.sort(key=lambda j: j.finished_at or 0.0)
        for old_job in remaining[: len(remaining) - MAX_COMPLETED_JOBS]:
            _JOBS.pop(old_job.job_id, None)


def _format_job_response(job: _Job) -> Dict[str, Any]:
    if not job.done_event.is_set():
        elapsed = round(time.monotonic() - job.started_at, 2)
        return _tool_result(
            {
                "ok": True,
                "status": "running",
                "job_id": job.job_id,
                "tool": job.tool,
                "workspace_dir": job.workspace_dir,
                "elapsed_seconds": elapsed,
                "progress": job.progress.snapshot(),
                "message": "Running in background. Briefly update the user in their primary language, then call codex_job_status.",
            },
            is_error=False,
            compact=True,
        )

    payload = dict(job.result or {"ok": False, "error": "Background job completed without a result."})
    payload["status"] = "completed"
    payload["job_id"] = job.job_id
    return _tool_result(payload, is_error=not payload.get("ok", False))


def _start_and_wait_job(
    tool_name: str,
    workspace_dir: Optional[str],
    fn: Callable[[JobProgressTracker], Dict[str, Any]],
    wait_seconds: float,
    roles: tuple[str, ...],
) -> Dict[str, Any]:
    now = time.monotonic()
    job = _Job(
        job_id=f"job-{uuid.uuid4().hex[:8]}",
        tool=tool_name,
        workspace_dir=workspace_dir,
        started_at=now,
        progress=JobProgressTracker(roles, workspace_dir=workspace_dir or os.getcwd()),
    )
    with _JOBS_LOCK:
        _prune_jobs_locked(now)
        _JOBS[job.job_id] = job

    def _worker() -> None:
        try:
            job.result = fn(job.progress)
        except Exception as exc:
            job.result = {"ok": False, "error": str(exc)}
            for role in roles:
                job.progress.finish(role, "failed")
        finally:
            job.finished_at = time.monotonic()
            job.done_event.set()

    thread = threading.Thread(target=_worker, name=f"codex-{job.job_id}", daemon=True)
    thread.start()

    if wait_seconds > 0:
        job.done_event.wait(timeout=wait_seconds)
    return _format_job_response(job)


def dispatch_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if name == "codex_council_discuss":
            topic_prompt = args["topic_prompt"]
            ws = args.get("workspace_dir")
            wait_seconds = _resolve_wait_seconds(args.get("wait_seconds"))
            return _start_and_wait_job(
                name,
                ws,
                lambda progress: run_council(
                    topic_prompt=topic_prompt,
                    workspace_dir=ws,
                    critic_session_id=args.get("critic_session_id"),
                    pragmatist_session_id=args.get("pragmatist_session_id"),
                    critic_extra_context=args.get("critic_extra_context"),
                    pragmatist_extra_context=args.get("pragmatist_extra_context"),
                    reasoning_effort=args.get("reasoning_effort"),
                    timeout_seconds=args.get("timeout_seconds"),
                    progress_tracker=progress,
                ),
                wait_seconds,
                ("critic", "pragmatist"),
            )

        if name == "codex_ask_role":
            role = args["role"]
            prompt = args["prompt"]
            if role not in ("critic", "pragmatist"):
                raise ValueError("codex_ask_role only accepts 'critic' or 'pragmatist'.")
            ws = args.get("workspace_dir")
            wait_seconds = _resolve_wait_seconds(args.get("wait_seconds"))
            return _start_and_wait_job(
                name,
                ws,
                lambda progress: run_role(
                    role=role,
                    prompt=prompt,
                    workspace_dir=ws,
                    session_id=args.get("session_id"),
                    reasoning_effort=args.get("reasoning_effort"),
                    timeout_seconds=args.get("timeout_seconds"),
                    progress_tracker=progress,
                ),
                wait_seconds,
                (role,),
            )

        if name == "codex_execute":
            task_prompt = args["task_prompt"]
            ws = args["workspace_dir"]
            wait_seconds = _resolve_wait_seconds(args.get("wait_seconds"))
            return _start_and_wait_job(
                name,
                ws,
                lambda progress: run_role(
                    role="executor",
                    prompt=task_prompt,
                    workspace_dir=ws,
                    session_id=args.get("session_id"),
                    sandbox_override=args.get("sandbox_override"),
                    reasoning_effort=args.get("reasoning_effort"),
                    timeout_seconds=args.get("timeout_seconds"),
                    progress_tracker=progress,
                ),
                wait_seconds,
                ("executor",),
            )

        if name == "codex_verify":
            prompt = args["prompt"]
            ws = args["workspace_dir"]
            wait_seconds = _resolve_wait_seconds(args.get("wait_seconds"))
            return _start_and_wait_job(
                name,
                ws,
                lambda progress: run_verify(
                    prompt=prompt,
                    workspace_dir=ws,
                    mode=args.get("mode", "review"),
                    base_branch=args.get("base_branch"),
                    commit_sha=args.get("commit_sha"),
                    reasoning_effort=args.get("reasoning_effort"),
                    timeout_seconds=args.get("timeout_seconds"),
                    progress_tracker=progress,
                ),
                wait_seconds,
                ("verifier",),
            )

        if name == "codex_job_status":
            job_id = str(args["job_id"]).strip()
            wait_seconds = _resolve_wait_seconds(args.get("wait_seconds"))
            with _JOBS_LOCK:
                job = _JOBS.get(job_id)
            if job is None:
                return _tool_result(
                    {
                        "ok": False,
                        "status": "not_found",
                        "job_id": job_id,
                        "error": f"Unknown job_id '{job_id}' (may have expired or the MCP server restarted).",
                    },
                    is_error=True,
                )
            if wait_seconds > 0 and not job.done_event.is_set():
                job.done_event.wait(timeout=wait_seconds)
            return _format_job_response(job)

        if name == "codex_get_config":
            ws = args.get("workspace_dir")
            active_config = load_config(workspace_dir=ws)
            result = {
                "ok": True,
                "active_config": active_config,
                "user_config_path": active_config["_meta"]["user_config_path"],
                "shipped_config_path": active_config["_meta"]["shipped_config_path"],
                "codex_cli_defaults": read_codex_defaults(),
                "available_codex_models": list_available_codex_models(),
            }
            return _tool_result(result, is_error=False)

        if name == "codex_set_role_model":
            result = update_role_config(
                role=args["role"],
                model=args.get("model"),
                reasoning_effort=args.get("reasoning_effort"),
                sandbox=args.get("sandbox"),
                timeout_seconds=args.get("timeout_seconds"),
                system_prompt=args.get("system_prompt"),
            )
            result["ok"] = True
            return _tool_result(result, is_error=False)

        return _tool_result({"ok": False, "error": f"Unknown tool: {name}"}, is_error=True)

    except KeyError as exc:
        return _tool_result({"ok": False, "error": f"Missing required argument: {exc}"}, is_error=True)
    except Exception as exc:
        return _tool_result({"ok": False, "error": str(exc)}, is_error=True)


def handle_message(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # JSON-RPC notifications have no "id" and MUST NOT receive a response
    is_notification = "id" not in msg

    if method == "initialize":
        client_version = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_version,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
            },
        }

    if method == "notifications/initialized":
        return None

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": TOOLS},
        }

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_args, dict):
            return _error_response(req_id, -32602, "Tool arguments must be an object.")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": dispatch_tool(tool_name, tool_args),
        }

    if is_notification:
        return None

    return _error_response(req_id, -32601, f"Method not found: {method}")


def main() -> int:
    atexit.register(shutdown_active_processes)
    # SIGTERM otherwise bypasses Python finally/atexit handlers on POSIX.
    if threading.current_thread() is threading.main_thread():
        def terminate(signum, _frame):
            raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, terminate)
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                _send_json(_error_response(None, -32700, f"Parse error: {exc}"))
                continue

            if not isinstance(message, dict):
                _send_json(_error_response(None, -32600, "Invalid Request: expected JSON object"))
                continue

            response = handle_message(message)
            if response is not None:
                _send_json(response)
        return 0
    finally:
        shutdown_active_processes()


if __name__ == "__main__":
    raise SystemExit(main())
