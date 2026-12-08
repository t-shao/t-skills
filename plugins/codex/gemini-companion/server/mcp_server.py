#!/usr/bin/env python3
"""Zero-dependency concurrent stdio MCP bridge for Codex and local Gemini."""

from __future__ import annotations

import json
import os
import queue
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from agy_runner import get_agy_info, run_role, shutdown_active_processes
from config_loader import (FIXED_EFFORTS, TIMEOUT_VALUES, VALID_EFFORTS, VALID_ROLES,
                           describe_effective_cli, load_config, read_agy_cli_model, resolve_role_runtime,
                           resolve_workspace_dir, role_config, update_role_config)
from job_progress import JobProgressTracker

SERVER_NAME = "gemini-companion"
SERVER_VERSION = "0.1.2"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-06-18", "2025-11-25")
DEFAULT_SYNC_WAIT_SECONDS = 35
MAX_SYNC_WAIT_SECONDS = 50
MAX_ACTIVE_JOBS = 8
MAX_COMPLETED_JOBS = 50
COMPLETED_JOB_TTL_SECONDS = 3600
MAX_REQUEST_BYTES = 16 * 1024 * 1024
MAX_QUEUED_RESPONSES = 64
_JOBS_LOCK = threading.Lock()
_REQUEST_SLOTS = threading.BoundedSemaphore(24)

ROLE_TOOLS = {
    "gemini_communicate": ("communicator", "message",
        "Use before any final reply that explains technical facts, causes, impacts, or trade-offs, even a "
        "two-sentence follow-up, without an explicit plugin mention. Pure acknowledgements and execution "
        "receipts with no explanation may skip; honor explicit requests for Codex to answer directly. "
        "Codex verifies facts first, then provides the original user question, authorized evidence and links, "
        "uncertainties, and format requirements; ask Gemini to write the complete ready-to-send final answer, "
        "not review or critique it. Fact-check the response; send substantive corrections back using the verified "
        "same-role, same-workspace session_id (or fresh with full context if unavailable) and recheck the revision. "
        "Deliver the verified response verbatim, with only host-mandated additions outside the body. "
        "Poll the original job_id when running; retry a temporary failure at most once, never bypass a denial. "
        "If unavailable, explicitly label any permitted Codex fallback: 本轮 Gemini 不可用，以下由 Codex 代答."),
    "gemini_write_doc": ("writer", "prompt",
        "Draft or revise documentation with read-only repository inspection. Return Markdown or replacement text for Codex to apply."),
    "gemini_review": ("reviewer", "prompt",
        "Independently review a proposal, diff, code area, or document. Start fresh unless following up; avoid biasing the initial review."),
}
STRING = {"type": "string"}
WORKSPACE = {"type": "string", "description": "Existing absolute directory for read-only browsing; omit for a prompt-only turn in an isolated temporary directory."}
WAIT = {"type": "integer", "minimum": 0, "maximum": 50,
        "description": "Synchronous wait (default 35s, or GEMINI_COMPANION_SYNC_WAIT_SECONDS); unfinished jobs return a job_id."}
ADAPTIVE = {
    "reasoning_effort": {"type": "string", "enum": list(FIXED_EFFORTS),
                         "description": "Applies only if the role effort is auto/adaptive."},
    "timeout_seconds": {"type": "integer", "minimum": 60, "maximum": 3600,
                        "description": "Applies only if the role timeout is auto/adaptive."},
    "wait_seconds": WAIT,
}


def _tool(name, description, properties, required=(), *, annotations):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": list(required),
        "additionalProperties": False,
    }, "annotations": annotations}


TOOLS = [
    _tool(name, description, {
        prompt_field: {**STRING, "minLength": 1}, "workspace_dir": WORKSPACE,
        "session_id": {**STRING, "description": "Verified same-role, same-workspace session for follow-up."},
        **ADAPTIVE,
    }, (prompt_field,), annotations={"readOnlyHint": False, "destructiveHint": True,
                                    "idempotentHint": False, "openWorldHint": True})
    for name, (_, prompt_field, description) in ROLE_TOOLS.items()
] + [
    _tool("gemini_job_status", "Continue waiting for an active job or retrieve its final result and sanitized progress.",
          {"job_id": {**STRING, "minLength": 1}, "wait_seconds": WAIT}, ("job_id",),
          annotations={"readOnlyHint": True, "openWorldHint": False}),
    _tool("gemini_get_config", "Inspect hot-reloaded configuration, local agy version and available models.",
          {"workspace_dir": WORKSPACE, "refresh_models": {"type": "boolean", "default": False}},
          annotations={"readOnlyHint": True, "openWorldHint": True}),
    _tool("gemini_set_role_model", "Atomically update explicit user role settings; empty system_prompt deletes the override.", {
        "role": {"type": "string", "enum": list(VALID_ROLES)},
        "model": {**STRING, "minLength": 1},
        "reasoning_effort": {"type": "string", "enum": list(VALID_EFFORTS)},
        "timeout_seconds": {"oneOf": [{"type": "integer", "minimum": 1},
                                     {"type": "string", "enum": list(TIMEOUT_VALUES)}]},
        "system_prompt": STRING,
    }, ("role",), annotations={"readOnlyHint": False, "destructiveHint": True,
                               "idempotentHint": True, "openWorldHint": False}),
]
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


@dataclass
class _Job:
    job_id: str
    progress: JobProgressTracker
    done: threading.Event = field(default_factory=threading.Event)
    finished_at: Optional[float] = None
    result: Optional[dict] = None


_JOBS = {}


def _validate(value, schema, name):
    if "oneOf" in schema:
        for option in schema["oneOf"]:
            try:
                _validate(value, option, name)
                return
            except ValueError:
                pass
        raise ValueError(f"Invalid {name}.")
    expected = {"string": str, "integer": int, "boolean": bool}[schema["type"]]
    if type(value) is not expected:
        raise ValueError(f"{name} must be {schema['type']}.")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"Invalid {name}; expected one of {schema['enum']}.")
    if "minLength" in schema and not value.strip():
        raise ValueError(f"{name} must not be empty.")
    if ("minimum" in schema and value < schema["minimum"]) or ("maximum" in schema and value > schema["maximum"]):
        raise ValueError(f"{name} is outside the allowed range.")


def _validate_args(name, args):
    if name not in _SCHEMAS:
        raise ValueError(f"Unknown tool: {name}")
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be an object.")
    schema = _SCHEMAS[name]
    for key in schema["required"]:
        if key not in args:
            raise ValueError(f"Missing required argument: {key}")
    for key, value in args.items():
        if key not in schema["properties"]:
            raise ValueError(f"Unknown argument: {key}")
        _validate(value, schema["properties"][key], key)


def _wait_seconds(args):
    if "wait_seconds" in args:
        return args["wait_seconds"]
    try:
        return max(0, min(MAX_SYNC_WAIT_SECONDS, int(os.environ.get("GEMINI_COMPANION_SYNC_WAIT_SECONDS", DEFAULT_SYNC_WAIT_SECONDS))))
    except ValueError:
        return DEFAULT_SYNC_WAIT_SECONDS


def _tool_result(payload):
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": not payload.get("ok", False)}


def _prune_jobs_locked():
    now = time.monotonic()
    completed = sorted((job for job in _JOBS.values() if job.done.is_set()),
                       key=lambda job: job.finished_at)
    for i, job in enumerate(completed):
        if now - job.finished_at > COMPLETED_JOB_TTL_SECONDS or i < len(completed) - MAX_COMPLETED_JOBS:
            _JOBS.pop(job.job_id, None)


def _job_response(job, wait):
    if not job.done.wait(wait):
        return {"ok": True, "status": "running", "job_id": job.job_id,
                "progress": job.progress.snapshot(),
                "message": "Gemini is working in the background. Continue with gemini_job_status."}
    return {**job.result, "status": "completed", "job_id": job.job_id,
            "progress": job.progress.snapshot()}


def _start_job(role, prompt, args):
    workspace = (str(resolve_workspace_dir(args["workspace_dir"]))
                 if "workspace_dir" in args else None)
    job = _Job("job-" + uuid.uuid4().hex, JobProgressTracker(role))
    with _JOBS_LOCK:
        _prune_jobs_locked()
        if sum(not entry.done.is_set() for entry in _JOBS.values()) >= MAX_ACTIVE_JOBS:
            raise ValueError(f"Maximum active Gemini jobs ({MAX_ACTIVE_JOBS}) reached; poll existing jobs first.")
        _JOBS[job.job_id] = job

    def worker():
        try:
            job.result = run_role(role=role, prompt=prompt, workspace_dir=workspace,
                                  session_id=args.get("session_id"), reasoning_effort=args.get("reasoning_effort"),
                                  timeout_seconds=args.get("timeout_seconds"), progress_tracker=job.progress)
        except Exception as exc:
            job.result = {"ok": False, "error": str(exc)}
            job.progress.finish("failed")
        finally:
            job.finished_at = time.monotonic()
            job.done.set()

    try:
        threading.Thread(target=worker, daemon=True, name=job.job_id).start()
    except Exception:
        with _JOBS_LOCK:
            _JOBS.pop(job.job_id, None)
        raise
    return _job_response(job, _wait_seconds(args))


def dispatch_tool(name, args):
    try:
        _validate_args(name, args)
        if name in ROLE_TOOLS:
            role, prompt_field, _ = ROLE_TOOLS[name]
            payload = _start_job(role, args[prompt_field], args)
        elif name == "gemini_job_status":
            with _JOBS_LOCK:
                _prune_jobs_locked()
                job = _JOBS.get(args["job_id"])
            if job is None:
                payload = {"ok": False, "status": "not_found", "error": "Unknown or expired job_id; the server may have restarted."}
            else:
                payload = _job_response(job, _wait_seconds(args))
        elif name == "gemini_get_config":
            cfg = load_config(args.get("workspace_dir"))
            effective_cli = {}
            for role in VALID_ROLES:
                role_cfg = role_config(role, cfg)
                effective_cli[role] = describe_effective_cli(role_cfg, resolve_role_runtime(role, role_cfg))
            meta = cfg.pop("_meta")
            payload = {"ok": True, "active_config": cfg, "user_config_path": meta["user_config_path"],
                       "shipped_config_path": meta["shipped_config_path"], "config_sources": meta["loaded_sources"],
                       **get_agy_info(cfg["agy_bin"], args.get("refresh_models", False)),
                       "agy_cli_model": read_agy_cli_model(), "effective_cli": effective_cli}
        else:
            payload = {"ok": True, **update_role_config(**args)}
    except Exception as exc:
        payload = {"ok": False, "error": str(exc)}
    return _tool_result(payload)


def _error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_message(msg):
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    if "id" not in msg:
        return None  # No response or side effects for notifications.
    req_id = msg["id"]
    params = msg.get("params", {})
    if not isinstance(params, dict):
        return _error(req_id, -32602, "Params must be an object.")
    method = msg["method"]
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if version in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL_VERSION,
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            return _error(req_id, -32602, "Tool name must be a string.")
        result = dispatch_tool(name, params.get("arguments", {}))
    else:
        return _error(req_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


class _ResponseWriter:
    """One bounded output queue, never block the stdin loop on stdout."""
    def __init__(self, fd):
        self.fd = fd
        self.queue = queue.Queue(maxsize=MAX_QUEUED_RESPONSES)
        self.closing = threading.Event()
        self.stop = threading.Event()
        self.failed = threading.Event()
        self.thread = threading.Thread(target=self._write, name="mcp-stdout", daemon=True)
        self.thread.start()

    def send(self, response):
        if response is None or self.closing.is_set() or self.failed.is_set():
            return
        try:
            self.queue.put_nowait(response)
        except queue.Full:
            # A client that stops reading cannot be served indefinitely.
            # Fail the transport rather than silently dropping individual replies.
            self.failed.set()
            self.stop.set()

    def _write(self):
        # Write the raw fd: even on Windows, a stalled daemon must never hold
        # Python's buffered stdout lock during interpreter shutdown.
        nonblocking = os.name == "posix"
        previous_blocking = None
        try:
            if nonblocking:
                previous_blocking = os.get_blocking(self.fd)
                os.set_blocking(self.fd, False)
            while not self.stop.is_set():
                try:
                    response = self.queue.get(timeout=0.05)
                except queue.Empty:
                    if self.closing.is_set():
                        return
                    continue
                data = memoryview((json.dumps(response, ensure_ascii=True) + "\n").encode("utf-8"))
                while data and not self.stop.is_set():
                    try:
                        count = os.write(self.fd, data[:65536])
                        if not count:
                            raise OSError("MCP stdout closed.")
                        data = data[count:]
                    except BlockingIOError:
                        self.stop.wait(0.05)
        except (OSError, ValueError):
            self.failed.set()
            self.stop.set()
        finally:
            if previous_blocking is not None:
                try:
                    os.set_blocking(self.fd, previous_blocking)
                except OSError:
                    pass

    def close(self):
        self.closing.set()
        self.thread.join(0.5)  # Drain only while the client is reading.
        self.stop.set()
        if os.name == "posix":
            self.thread.join(0.1)


def _handle_async(msg, writer):
    try:
        writer.send(handle_message(msg))
    except Exception as exc:
        writer.send(_error(msg.get("id"), -32603, str(exc)))
    finally:
        _REQUEST_SLOTS.release()


def main():
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    writer = _ResponseWriter(sys.stdout.fileno())
    try:
        while not writer.failed.is_set():
            raw = sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1)
            if not raw:
                break
            if len(raw) > MAX_REQUEST_BYTES:
                while raw and not raw.endswith(b"\n"):
                    raw = sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1)
                writer.send(_error(None, -32700, "Request exceeds size limit"))
                continue
            if not raw.strip():
                continue
            try:
                msg = json.loads(raw)
            except (ValueError, RecursionError):
                writer.send(_error(None, -32700, "Parse error"))
                continue
            if isinstance(msg, dict) and msg.get("method") == "tools/call" and "id" in msg:
                if _REQUEST_SLOTS.acquire(blocking=False):
                    threading.Thread(target=_handle_async, args=(msg, writer), daemon=True).start()
                else:
                    writer.send(_error(msg["id"], -32000, "Too many concurrent MCP requests; retry shortly."))
            else:
                writer.send(handle_message(msg))
    finally:
        try:
            shutdown_active_processes()
        finally:
            writer.close()
    return 1 if writer.failed.is_set() else 0


if __name__ == "__main__":
    raise SystemExit(main())
