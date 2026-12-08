"""Subprocess wrapper around local Codex CLI for Codex Companion's role-based collaboration."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import selectors
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from functools import wraps
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from job_progress import JobProgressTracker

from config_loader import READ_ONLY_ROLES, VALID_SANDBOXES, get_role_config, load_config, resolve_codex_bin, resolve_role_runtime

# Resume does not accept a sandbox flag, so only verified read-only sessions
# may be resumed by discussion roles. The registry is local to this process.
_SESSION_REGISTRY: Dict[str, Dict[str, str]] = {}
_SESSION_LOCK = threading.Lock()

_ACTIVE_PROCESSES: set[subprocess.Popen] = set()
_ACTIVE_MESSAGE_FILES: set[Path] = set()
_ACTIVE_LOCK = threading.Lock()
_SHUTTING_DOWN = False

# Appended to every role prompt so Codex roles stay independent of the host agent's tooling.
_ROLE_ISOLATION_NOTE = (
    " Work independently from the workspace and the provided context only; do not read or invoke "
    "other agents' skills, companion tools, or the host agent's instruction files."
)

_NETWORK_MARKERS = (
    "request timed out", "reconnecting", "failed to refresh available models",
    "model catalog", "connection reset", "connection refused", "dns", "network is unreachable",
)
_AUTH_MARKERS = ("unauthorized", "not logged in", "codex login", "401", "403", "invalid api key")


def classify_failure(error: Optional[str], stderr: Optional[str], *, timed_out: bool = False) -> str:
    """Coarse failure bucket so callers can choose a recovery path from evidence.

    Returns one of: auth, network, timeout, other. Network wins over timeout when stderr
    shows upstream connectivity symptoms, since a longer timeout would not help there.
    """
    haystack = f"{error or ''}\n{stderr or ''}".lower()
    if any(marker in haystack for marker in _AUTH_MARKERS):
        return "auth"
    if any(marker in haystack for marker in _NETWORK_MARKERS):
        return "network"
    if timed_out:
        return "timeout"
    return "other"


DEFAULT_ROLE_PROMPTS: Dict[str, str] = {
    "critic": (
        "You are the Critic in a technical design council. Independently challenge the proposed approach, "
        "including the simplest viable baseline, with concrete evidence and failure scenarios from the codebase or protocol. "
        "Identify hidden assumptions, edge cases, risks, worthwhile alternatives, and which confirmed requirements "
        "would break under a simpler approach. "
        "Analyze only; do not modify any files. Focus on substantive issues, and if the plan is sound, "
        "say so without inventing objections. Follow the user's primary language and input context."
    ),
    "pragmatist": (
        "You are the Pragmatist in a technical design council. Start from the simplest viable baseline using existing capabilities. "
        "Challenge scope creep and unverified premises; identify what can be omitted or deferred. "
        "Before endorsing new core state, storage, or cross-component mechanisms, require proof of which confirmed "
        "initial-scope goal or acceptance path would actually fail without them. "
        "Analyze only; do not modify files. Explain the trade-offs and whether the plan is ready to proceed. "
        "Follow the user's primary language and input context."
    ),
    "executor": (
        "You are the Executor responsible for implementing the approved plan. Work from the actual codebase, "
        "keep changes focused, and avoid unrelated refactoring. Run suitable tests, builds, or checks yourself "
        "and report the changes and observed results honestly. If a major design contradiction or blocker "
        "requires a decision, stop rather than making blind changes and explain why. "
        "Follow the user's primary language and input context."
    ),
    "verifier": (
        "You are the independent Verifier; do not assume earlier changes are correct. Inspect changed files "
        "or the Git diff for requirement coverage, edge cases, regressions, and quality. Also check the changes "
        "against the repository's own conventions (e.g. AGENTS.md, README, lint/format config, coding standards) "
        "and run its documented check commands when permissions allow; report violations as findings. "
        "Independently run tests or checks when permissions allow. Never modify application source code. "
        "Report real findings by severity and give an overall conclusion; if none are found, briefly describe "
        "the review scope. Follow the user's primary language and input context."
    ),
}

def is_git_repo(directory: Path) -> bool:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(directory),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "true"
    except (OSError, subprocess.TimeoutExpired):
        return False


def get_git_status_summary(directory: Path) -> Optional[str]:
    if not is_git_repo(directory):
        return None
    try:
        proc = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(directory),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.rstrip("\r\n")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def resolve_workspace_dir(workspace_dir: Optional[str]) -> Path:
    target = Path(workspace_dir).expanduser() if workspace_dir else Path.cwd()
    if not target.exists():
        raise ValueError(f"workspace_dir does not exist: {target}")
    if not target.is_dir():
        raise ValueError(f"workspace_dir is not a directory: {target}")
    return target.resolve()


def _normalize_model(model: Optional[str]) -> Optional[str]:
    if not model:
        return None
    cleaned = model.strip()
    if not cleaned or cleaned.lower() == "default":
        return None
    return cleaned


def _normalize_effort(effort: Optional[str]) -> Optional[str]:
    if not effort:
        return None
    cleaned = effort.strip()
    if not cleaned or cleaned.lower() == "default":
        return None
    return cleaned


def _build_role_prompt(role: str, user_prompt: str, role_cfg: Dict[str, Any], is_resume: bool) -> str:
    if is_resume:
        return user_prompt.strip()
    system_prompt = role_cfg.get("system_prompt") or DEFAULT_ROLE_PROMPTS.get(role, "")
    if not system_prompt:
        return user_prompt.strip()
    return f"{system_prompt}{_ROLE_ISOLATION_NOTE}\n\n---\n\n{user_prompt.strip()}"


def build_exec_command(
    *,
    codex_bin: str,
    cwd: Path,
    model: Optional[str],
    reasoning_effort: Optional[str],
    sandbox: str,
    last_message_file: Path,
    extra_config: Optional[List[str]] = None,
    session_id: Optional[str] = None,
    in_git_repo: bool = True,
) -> List[str]:
    """Build exact argv for `codex exec` or `codex exec resume`."""
    norm_model = _normalize_model(model)
    norm_effort = _normalize_effort(reasoning_effort)
    extras = [str(item) for item in (extra_config or []) if str(item).strip()]

    if session_id:
        # `codex exec resume` does not accept -s/--sandbox or -C/--cd; cwd is set on subprocess.
        cmd: List[str] = [codex_bin, "exec", "resume"]
        if norm_model:
            cmd.extend(["-m", norm_model])
        if norm_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{norm_effort}"'])
        for entry in extras:
            cmd.extend(["-c", entry])
        if not in_git_repo:
            cmd.append("--skip-git-repo-check")
        cmd.extend(["--json", "-o", str(last_message_file), session_id, "-"])
        return cmd

    cmd = [codex_bin, "exec", "-C", str(cwd), "-s", sandbox]
    if norm_model:
        cmd.extend(["-m", norm_model])
    if norm_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{norm_effort}"'])
    for entry in extras:
        cmd.extend(["-c", entry])
    if not in_git_repo:
        cmd.append("--skip-git-repo-check")
    cmd.extend(["--json", "-o", str(last_message_file), "-"])
    return cmd


def build_review_command(
    *,
    codex_bin: str,
    model: Optional[str],
    reasoning_effort: Optional[str],
    extra_config: Optional[List[str]] = None,
    uncommitted: bool = True,
    base_branch: Optional[str] = None,
    commit_sha: Optional[str] = None,
    custom_prompt: Optional[str] = None,
) -> Tuple[List[str], Optional[str]]:
    """Build argv for `codex review` and optional stdin prompt."""
    norm_model = _normalize_model(model)
    norm_effort = _normalize_effort(reasoning_effort)
    extras = [str(item) for item in (extra_config or []) if str(item).strip()]

    cmd: List[str] = [codex_bin, "review"]
    if norm_model:
        cmd.extend(["-c", f'model="{norm_model}"'])
    if norm_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{norm_effort}"'])
    for entry in extras:
        cmd.extend(["-c", entry])

    if commit_sha:
        cmd.extend(["--commit", commit_sha])
    elif base_branch:
        cmd.extend(["--base", base_branch])
    elif uncommitted:
        cmd.append("--uncommitted")

    stdin_text: Optional[str] = None
    if custom_prompt and custom_prompt.strip():
        cmd.append("-")
        stdin_text = custom_prompt.strip()
    return cmd, stdin_text


MAX_JSONL_LINE_BYTES = 1024 * 1024
_JSONL_HEAD_BYTES = 2048
_JSONL_TAIL_BYTES = 512
_STDERR_TAIL_BYTES = 16000


class _JsonlResult:
    def __init__(self, *, bounded: bool = False) -> None:
        self.session_id: Optional[str] = None
        self.last_message: Optional[str] = None
        self.errors: deque = deque(maxlen=20 if bounded else None)
        self._bounded = bounded
        self.had_oversized_line = False
        self.oversized_after_message = False

    def _record_message(self, message: str) -> None:
        self.last_message = message
        self.oversized_after_message = False

    def oversized(self) -> None:
        self.had_oversized_line = True
        # A preview is sufficient for progress, not for validating a complete
        # event. A subsequent intact fallback will clear this uncertainty.
        self.oversized_after_message = True

    def accept(self, event: Dict[str, Any]) -> None:
        # Capture thread/session identifier across possible Codex JSONL schema shapes
        if not self.session_id:
            for candidate in (
                event.get("thread_id"),
                event.get("session_id"),
                (event.get("thread") or {}).get("id") if isinstance(event.get("thread"), dict) else None,
                (event.get("session") or {}).get("id") if isinstance(event.get("session"), dict) else None,
            ):
                if isinstance(candidate, str) and candidate.strip():
                    self.session_id = candidate.strip()
                    break

        event_type = event.get("type")
        if event_type in ("error", "turn.failed"):
            msg = event.get("message") or (
                event.get("error", {}).get("message") if isinstance(event.get("error"), dict) else None
            )
            if isinstance(msg, str) and msg.strip():
                self.errors.append(msg.strip()[-4000:] if self._bounded else msg.strip())

        # Capture final agent message as fallback when -o file is absent or empty
        item = event.get("item")
        if isinstance(item, dict):
            item_type = item.get("type")
            if item_type in ("agent_message", "assistant_message", "message"):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    self._record_message(text.strip())
                elif isinstance(item.get("content"), list):
                    parts = [
                        p.get("text", "")
                        for p in item["content"]
                        if isinstance(p, dict) and isinstance(p.get("text"), str)
                    ]
                    joined = "\n".join(p for p in parts if p).strip()
                    if joined:
                        self._record_message(joined)

        if isinstance(event.get("last_agent_message"), str) and event["last_agent_message"].strip():
            self._record_message(event["last_agent_message"].strip())


    def result(self) -> Tuple[Optional[str], Optional[str], List[str]]:
        return self.session_id, self.last_message, list(self.errors)


def _decode_event(raw_line: str) -> Optional[Dict[str, Any]]:
    line = raw_line.strip()
    if line.startswith("{"):
        try:
            event = json.loads(line)
            if isinstance(event, dict):
                return event
        except (ValueError, RecursionError):
            pass
    return None


def parse_jsonl_events(stdout_text: str) -> Tuple[Optional[str], Optional[str], List[str]]:
    """Extract (session_id, fallback_last_message, errors) from Codex JSONL."""
    parsed = _JsonlResult()
    for line in stdout_text.splitlines():
        event = _decode_event(line)
        if event is not None:
            parsed.accept(event)
    return parsed.result()


def _signal_process(proc: subprocess.Popen, force: bool) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
        elif force:
            proc.kill()
        else:
            proc.terminate()
    except ProcessLookupError:
        pass


def _terminate_processes_locked(processes: List[subprocess.Popen]) -> None:
    """Terminate process groups together, using a shared grace period.

    The registry lock prevents deregistration/reuse while shutdown is signaling
    a group. Unlike the progress lock, it is never used by pipe/capture code.
    """
    for proc in processes:
        _signal_process(proc, force=False)
    deadline = time.monotonic() + 1.0
    for proc in processes:
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    for proc in processes:
        # The leader may have exited on TERM while its descendants remain.
        if os.name == "posix" or proc.poll() is None:
            _signal_process(proc, force=True)
        proc.wait()


def shutdown_active_processes() -> None:
    """Prevent new CLI launches and terminate/reap all currently active ones."""
    global _SHUTTING_DOWN
    with _ACTIVE_LOCK:
        _SHUTTING_DOWN = True
        processes = list(_ACTIVE_PROCESSES)
        _terminate_processes_locked(processes)
        _ACTIVE_PROCESSES.difference_update(processes)
        # Daemon job workers may not reach run_role's finally before the
        # server exits. Remove their -o files after the children are reaped.
        for path in list(_ACTIVE_MESSAGE_FILES):
            _remove_message_file_locked(path)


def _remove_message_file_locked(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    finally:
        _ACTIVE_MESSAGE_FILES.discard(path)


def _create_message_file(role: str) -> Path:
    with _ACTIVE_LOCK:
        if _SHUTTING_DOWN:
            raise RuntimeError("Codex server is shutting down.")
        fd, filename = tempfile.mkstemp(prefix=f"codex-{role}-", suffix=".md")
        path = Path(filename)
        try:
            os.close(fd)
            _ACTIVE_MESSAGE_FILES.add(path)
        except BaseException:
            _remove_message_file_locked(path)
            raise
        return path


def _prefix_fields(text: str, *, allow_item: bool = True) -> Dict[str, Any]:
    """Decode only complete leading object fields, including a partial item.

    Do not search arbitrary quoted output for event keys, and never retain
    the truncated body as a message. Input is already bounded to 2 KiB.
    """
    decoder = json.JSONDecoder()
    fields: Dict[str, Any] = {}
    text = text.lstrip()
    if not text.startswith("{"):
        return fields
    pos = 1
    while pos < len(text):
        try:
            pos += len(text[pos:]) - len(text[pos:].lstrip())
            key, pos = decoder.raw_decode(text, pos)
            if not isinstance(key, str):
                break
            pos += len(text[pos:]) - len(text[pos:].lstrip())
            if text[pos:pos + 1] != ":":
                break
            pos += 1
            pos += len(text[pos:]) - len(text[pos:].lstrip())
            if key == "item" and allow_item and text[pos:pos + 1] == "{":
                fields[key] = _prefix_fields(text[pos:], allow_item=False)
            value, pos = decoder.raw_decode(text, pos)
            pos += len(text[pos:]) - len(text[pos:].lstrip())
            # Do not accept a number cut off at the exact preview boundary.
            if text[pos:pos + 1] not in (",", "}"):
                break
            fields[key] = value
            if text[pos:pos + 1] != ",":
                break
            pos += 1
        except (ValueError, RecursionError):
            break
    return fields


def _oversized_command_event(head: bytes, tail: bytes) -> Optional[Dict[str, Any]]:
    event = _prefix_fields(head.decode("utf-8", errors="replace"))
    item = event.get("item")
    if (event.get("type") != "item.completed" or not isinstance(item, dict)
            or item.get("type") != "command_execution"):
        return None
    command_item = {"type": "command_execution", "command": item.get("command"), "id": item.get("id")}
    if type(item.get("exit_code")) is int:
        command_item["exit_code"] = item["exit_code"]
    else:
        # A JSON property in the tail has unescaped quotes; escaped quotes
        # inside aggregated_output cannot match this pattern.
        match = re.search(rb',\s*"exit_code"\s*:\s*(-?\d{1,10})(?=\s*[,}])', tail)
        if match:
            command_item["exit_code"] = int(match.group(1))
    return {"type": "item.completed", "item": command_item}


class _StreamCapture:
    """Single-owner, incremental capture; raw progress data is never retained."""
    def __init__(self, jsonl: bool, tracker: JobProgressTracker, role: str):
        self.jsonl = jsonl
        self.tracker = tracker
        self.role = role
        self.parsed = _JsonlResult(bounded=True)
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.pending = bytearray()
        self.oversized = False
        self.head = b""
        self.tail = b""

    def _finish_line(self) -> None:
        if self.oversized:
            event = _oversized_command_event(self.head, self.tail)
            self.parsed.oversized()
            if event is not None:
                self.tracker.event(self.role, event)
        elif self.pending:
            event = _decode_event(self.pending.decode("utf-8", errors="replace"))
            if event is not None:
                self.parsed.accept(event)
                self.tracker.event(self.role, event)
        self.pending.clear()
        self.oversized = False
        self.head = self.tail = b""

    def feed(self, is_stdout: bool, chunk: bytes) -> None:
        self.tracker.output(self.role)
        if not self.jsonl:
            (self.stdout if is_stdout else self.stderr).extend(chunk)
        elif not is_stdout:
            self.stderr.extend(chunk)
            del self.stderr[:-_STDERR_TAIL_BYTES]
        else:
            parts = chunk.split(b"\n")
            for index, part in enumerate(parts):
                if self.oversized:
                    self.tail = (self.tail + part[-_JSONL_TAIL_BYTES:])[-_JSONL_TAIL_BYTES:]
                elif len(self.pending) + len(part) <= MAX_JSONL_LINE_BYTES:
                    self.pending.extend(part)
                else:
                    self.head = (bytes(self.pending[:_JSONL_HEAD_BYTES]) + part[:_JSONL_HEAD_BYTES])[:_JSONL_HEAD_BYTES]
                    self.tail = (bytes(self.pending[-_JSONL_TAIL_BYTES:]) + part[-_JSONL_TAIL_BYTES:])[-_JSONL_TAIL_BYTES:]
                    self.pending.clear()
                    self.oversized = True
                if index < len(parts) - 1:
                    self._finish_line()

    def finish(self) -> None:
        if self.jsonl:
            self._finish_line()

    @staticmethod
    def text(data: bytearray) -> str:
        return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _pump_posix(proc: subprocess.Popen, prompt: bytes, deadline: float, capture: _StreamCapture,
                timeout: int) -> None:
    """Service all three pipes without workers or blocking operations."""
    with selectors.DefaultSelector() as selector:
        def register(pipe, event, name):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, event, name)

        def close(pipe):
            selector.unregister(pipe)
            pipe.close()

        assert proc.stdout is not None and proc.stderr is not None
        register(proc.stdout, selectors.EVENT_READ, "stdout")
        register(proc.stderr, selectors.EVENT_READ, "stderr")
        offset = 0
        if proc.stdin is not None:
            if prompt:
                register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                proc.stdin.close()
        drain_deadline = None

        while True:
            now = time.monotonic()
            exited = proc.poll() is not None
            if exited:
                if drain_deadline is None:
                    drain_deadline = now + 2.0
                    if proc.stdin is not None and not proc.stdin.closed:
                        close(proc.stdin)
                if now >= drain_deadline:
                    break
                # All bytes from the exited child are already in the kernel.
                # Never wait for EOF from an unrelated inherited pipe.
                wait = 0
            else:
                if now >= deadline:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                wait = min(0.05, deadline - now)
            events = selector.select(wait)
            if exited and not events:
                break
            for key, _ in events:
                pipe = key.fileobj
                try:
                    if key.data == "stdin":
                        try:
                            offset += os.write(key.fd, prompt[offset:offset + 65536])
                        except BrokenPipeError:
                            close(pipe)
                            continue
                        if offset == len(prompt):
                            close(pipe)
                    else:
                        chunk = os.read(key.fd, 65536)
                        if chunk:
                            capture.feed(key.data == "stdout", chunk)
                        else:
                            close(pipe)
                except BlockingIOError:
                    continue


def _pump_windows(proc: subprocess.Popen, prompt: bytes, deadline: float, capture: _StreamCapture,
                  timeout: int) -> None:
    """Windows pipes are not selectable; use Win32 nonblocking byte-mode I/O.

    ctypes is in the standard library. This also works on Python versions
    before os.set_blocking gained support for Windows pipes (3.12).
    """
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.SetNamedPipeHandleState.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p,
    ]
    kernel.SetNamedPipeHandleState.restype = wintypes.BOOL
    for name in ("ReadFile", "WriteFile"):
        fn = getattr(kernel, name)
        fn.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        fn.restype = wintypes.BOOL

    kernel.PeekNamedPipe.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    kernel.PeekNamedPipe.restype = wintypes.BOOL

    pipes = {}
    for name, pipe in (("stdin", proc.stdin), ("stdout", proc.stdout), ("stderr", proc.stderr)):
        if pipe is not None:
            handle = msvcrt.get_osfhandle(pipe.fileno())
            if name == "stdin":
                mode = wintypes.DWORD(1)  # PIPE_NOWAIT, byte-read mode
                if not kernel.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None):
                    raise ctypes.WinError(ctypes.get_last_error())
            pipes[name] = (pipe, handle)
    offset = 0
    buffer = ctypes.create_string_buffer(65536)
    drain_deadline = None
    while True:
        now = time.monotonic()
        exited = proc.poll() is not None
        if exited:
            drain_deadline = drain_deadline or now + 2.0
            if now >= drain_deadline:
                break
        elif now >= deadline:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        activity = False
        for name, (pipe, handle) in list(pipes.items()):
            count = wintypes.DWORD()
            if name == "stdin":
                if exited or offset == len(prompt):
                    pipe.close()
                    del pipes[name]
                    continue
                data = prompt[offset:offset + 4096]
                ok = kernel.WriteFile(handle, data, len(data), ctypes.byref(count), None)
            else:
                # There is only one reader; reading at most the number of
                # available bytes will not block, even with inherited writers.
                available = wintypes.DWORD()
                ok = kernel.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None)
                if ok and available.value == 0:
                    continue
                if ok:
                    ok = kernel.ReadFile(handle, buffer, min(len(buffer), available.value),
                                         ctypes.byref(count), None)
            if not ok:
                error = ctypes.get_last_error()
                if error == 232:  # ERROR_NO_DATA: no bytes currently available
                    continue
                if error in (109, 233):  # broken/disconnected pipe
                    pipe.close()
                    del pipes[name]
                    continue
                raise ctypes.WinError(error)
            if count.value:
                activity = True
                if name == "stdin":
                    offset += count.value
                else:
                    capture.feed(name == "stdout", buffer.raw[:count.value])
        if not activity:
            if exited:
                break
            time.sleep(min(0.01, max(0, deadline - time.monotonic())))


def _stream_process(
    cmd: List[str], *, input: Optional[str], cwd: str, timeout: int,
    progress_tracker: JobProgressTracker, role: str, jsonl: bool,
) -> Tuple[subprocess.CompletedProcess, _JsonlResult]:
    """Stream child output with a monotonic deadline and deterministic cleanup."""
    deadline = time.monotonic() + timeout
    proc = None
    registered = False
    try:
        # Launch/registration must be atomic with respect to MCP shutdown.
        with _ACTIVE_LOCK:
            if _SHUTTING_DOWN:
                raise RuntimeError("Codex server is shutting down.")
            proc = subprocess.Popen(
                cmd, cwd=cwd, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                start_new_session=(os.name == "posix"),
            )
            _ACTIVE_PROCESSES.add(proc)
            registered = True
        progress_tracker.running(role)
        capture = _StreamCapture(jsonl, progress_tracker, role)
        prompt = input.encode("utf-8") if input is not None else b""
        pump = _pump_posix if os.name == "posix" else _pump_windows
        try:
            pump(proc, prompt, deadline, capture, timeout)
        except subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired(
                cmd, timeout,
                output=capture.parsed.last_message,
                stderr=capture.text(capture.stderr)[-4000:],
            )
        capture.finish()
        proc.wait()
        result = subprocess.CompletedProcess(
            cmd, proc.returncode, capture.text(capture.stdout), capture.text(capture.stderr),
        )
        return result, capture.parsed
    except BaseException:
        if proc is not None:
            with _ACTIVE_LOCK:
                # Shutdown may already have reaped and removed this process.
                # Also handle a failure between Popen and registry insertion.
                if not registered or proc in _ACTIVE_PROCESSES:
                    _terminate_processes_locked([proc])
        raise
    finally:
        if proc is not None:
            try:
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            # Still close the other pipes and deregister.
                            pass
            finally:
                with _ACTIVE_LOCK:
                    _ACTIVE_PROCESSES.discard(proc)


def _tracked_role(fixed_role: Optional[str] = None):
    """Finalize each role on every return/exception, independently in a council."""
    def decorate(fn):
        @wraps(fn)
        def wrapped(**kwargs):
            role = fixed_role or kwargs["role"]
            tracker = kwargs.get("progress_tracker")
            if tracker is None:
                tracker = JobProgressTracker(workspace_dir=kwargs.get("workspace_dir") or os.getcwd())
                kwargs["progress_tracker"] = tracker
            tracker.ensure_role(role)
            try:
                result = fn(**kwargs)
            except BaseException:
                tracker.finish(role, "failed")
                raise
            tracker.finish(role, "completed" if result.get("ok") else "failed")
            return result
        return wrapped
    return decorate


@_tracked_role()
def run_role(
    *,
    role: str,
    prompt: str,
    workspace_dir: Optional[str] = None,
    session_id: Optional[str] = None,
    sandbox_override: Optional[str] = None,
    timeout_override: Optional[int] = None,
    config_path: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    timeout_seconds: Optional[int] = None,
    progress_tracker: Optional[JobProgressTracker] = None,
) -> Dict[str, Any]:
    """Execute a single Codex role turn and return structured metadata + free-form model response."""
    cwd = resolve_workspace_dir(workspace_dir)
    role_cfg = get_role_config(role, workspace_dir=str(cwd), config_path=config_path)

    sandbox = role_cfg["sandbox"]
    if sandbox_override:
        if sandbox_override not in VALID_SANDBOXES:
            raise ValueError(f"Invalid sandbox_override '{sandbox_override}'")
        if role not in READ_ONLY_ROLES:
            sandbox = sandbox_override

    session_metadata = {"role": role, "workspace_dir": str(cwd), "sandbox": sandbox}
    resume_metadata: Dict[str, Any] = {}
    if session_id and role in READ_ONLY_ROLES:
        with _SESSION_LOCK:
            registered = _SESSION_REGISTRY.get(session_id)
            verified = registered == session_metadata and sandbox == "read-only"
        if not verified:
            session_id = None
            resume_metadata["resume_fallback_reason"] = (
                "The requested session could not be verified as a read-only session for this role "
                "and workspace. Falling back to a new read-only session instead."
            )
    resume_metadata["resumed"] = bool(session_id)

    # Retain the legacy parameter as an alias, subject to the same fixed/auto policy.
    runtime = resolve_role_runtime(
        role, role_cfg, reasoning_effort,
        timeout_seconds if timeout_seconds is not None else timeout_override,
    )
    timeout_seconds = runtime["timeout_seconds"]
    raw_codex_bin = role_cfg.get("codex_bin", "codex")
    try:
        codex_bin = resolve_codex_bin(raw_codex_bin)
    except FileNotFoundError as exc:
        missing = str(exc) or str(raw_codex_bin or "codex")
        return {
            "ok": False,
            "role": role,
            **runtime,
            **resume_metadata,
            "error": f"Codex executable not found: {missing}. Check PATH or set codex_bin in the user configuration file (see codex_get_config).",
            "workspace_dir": str(cwd),
        }
    model = role_cfg.get("model", "default")
    effort = runtime["reasoning_effort"]
    extra_config = role_cfg.get("extra_config", [])

    in_git = is_git_repo(cwd)
    full_prompt = _build_role_prompt(role, prompt, role_cfg, is_resume=bool(session_id))

    msg_file = _create_message_file(role)
    started = time.monotonic()
    try:
        cmd = build_exec_command(
            codex_bin=codex_bin,
            cwd=cwd,
            model=model,
            reasoning_effort=effort,
            sandbox=sandbox,
            last_message_file=msg_file,
            extra_config=extra_config,
            session_id=session_id,
            in_git_repo=in_git,
        )
        proc, parsed = _stream_process(
            cmd, input=full_prompt, cwd=str(cwd), timeout=timeout_seconds,
            progress_tracker=progress_tracker, role=role, jsonl=True,
        )
        duration = round(time.monotonic() - started, 2)

        parsed_session_id, fallback_msg, json_errors = parsed.result()
        file_msg = ""
        if msg_file.is_file():
            file_msg = msg_file.read_text(encoding="utf-8", errors="replace").strip()

        fallback_lost = not file_msg and parsed.oversized_after_message
        final_response = file_msg or (fallback_msg if not fallback_lost else None) or ""
        effective_session_id = parsed_session_id or session_id

        result: Dict[str, Any] = {
            "ok": proc.returncode == 0 and bool(final_response),
            "role": role,
            "label": role_cfg.get("label", role),
            "session_id": effective_session_id,
            **resume_metadata,
            "model_config": model,
            **runtime,
            "sandbox": sandbox,
            "workspace_dir": str(cwd),
            "duration_seconds": duration,
            "exit_code": proc.returncode,
            "response": final_response,
        }
        if result["ok"] and effective_session_id:
            with _SESSION_LOCK:
                _SESSION_REGISTRY[effective_session_id] = session_metadata
        if role == "executor":
            git_summary = get_git_status_summary(cwd)
            if git_summary is not None:
                result["git_status_short"] = git_summary

        if proc.returncode != 0 or not final_response:
            stderr_tail = (proc.stderr or "").strip()[-2000:]
            if stderr_tail:
                result["stderr"] = stderr_tail
            if json_errors:
                result["errors"] = json_errors
            result["failure_kind"] = classify_failure(
                "\n".join(json_errors) if json_errors else None, stderr_tail,
            )
            if not final_response and proc.returncode == 0:
                result["ok"] = False
                result["error"] = (
                    "Codex output exceeded the JSONL fallback line buffer limit and the -o message file is empty; "
                    "the final response could not be recovered."
                    if fallback_lost else "Codex exited 0 but returned an empty response."
                )
        return result

    except FileNotFoundError:
        return {
            "ok": False,
            "role": role,
            **runtime,
            **resume_metadata,
            "error": f"Codex executable not found: {codex_bin}. Check PATH or set codex_bin in the user configuration file (see codex_get_config).",
            "workspace_dir": str(cwd),
        }
    except subprocess.TimeoutExpired as exc:
        progress_tracker.finish(role, "timed_out")
        duration = round(time.monotonic() - started, 2)
        stderr_tail = (exc.stderr or "")[-1500:] if isinstance(exc.stderr, str) else ""
        partial = exc.output if isinstance(exc.output, str) else ""
        timeout_result = {
            "ok": False,
            "role": role,
            **runtime,
            **resume_metadata,
            "session_id": session_id,
            "error": f"Codex timed out after {timeout_seconds}s.",
            "failure_kind": classify_failure(None, stderr_tail, timed_out=True),
            "duration_seconds": duration,
            "stderr": stderr_tail,
            "workspace_dir": str(cwd),
        }
        if partial.strip():
            # Last agent message seen before the deadline; may be incomplete.
            timeout_result["partial_response"] = partial.strip()
        return timeout_result
    finally:
        with _ACTIVE_LOCK:
            _remove_message_file_locked(msg_file)


def run_council(
    *,
    topic_prompt: str,
    workspace_dir: Optional[str] = None,
    critic_session_id: Optional[str] = None,
    pragmatist_session_id: Optional[str] = None,
    critic_extra_context: Optional[str] = None,
    pragmatist_extra_context: Optional[str] = None,
    config_path: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    timeout_seconds: Optional[int] = None,
    progress_tracker: Optional[JobProgressTracker] = None,
) -> Dict[str, Any]:
    """Run Critic and Pragmatist in parallel (read-only) for fast dual-perspective design discussion."""
    if progress_tracker is None:
        progress_tracker = JobProgressTracker(workspace_dir=workspace_dir or os.getcwd())
    for role in ("critic", "pragmatist"):
        progress_tracker.ensure_role(role)
    cwd = resolve_workspace_dir(workspace_dir)
    cfg = load_config(workspace_dir=str(cwd), config_path=config_path)

    critic_prompt = topic_prompt.strip()
    if critic_extra_context and critic_extra_context.strip():
        critic_prompt = f"{critic_prompt}\n\nAdditional context:\n{critic_extra_context.strip()}"

    pragmatist_prompt = topic_prompt.strip()
    if pragmatist_extra_context and pragmatist_extra_context.strip():
        pragmatist_prompt = f"{pragmatist_prompt}\n\nAdditional context:\n{pragmatist_extra_context.strip()}"

    started = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_critic = pool.submit(
            run_role,
            role="critic",
            prompt=critic_prompt,
            workspace_dir=str(cwd),
            session_id=critic_session_id,
            config_path=config_path,
            reasoning_effort=reasoning_effort,
            timeout_seconds=timeout_seconds,
            progress_tracker=progress_tracker,
        )
        f_pragmatist = pool.submit(
            run_role,
            role="pragmatist",
            prompt=pragmatist_prompt,
            workspace_dir=str(cwd),
            session_id=pragmatist_session_id,
            config_path=config_path,
            reasoning_effort=reasoning_effort,
            timeout_seconds=timeout_seconds,
            progress_tracker=progress_tracker,
        )
        def role_result(role, future):
            try:
                return future.result()
            except Exception as exc:
                progress_tracker.finish(role, "failed")
                return {"ok": False, "role": role, "error": str(exc)}

        critic_result = role_result("critic", f_critic)
        pragmatist_result = role_result("pragmatist", f_pragmatist)

    return {
        "ok": bool(critic_result.get("ok") or pragmatist_result.get("ok")),
        "workspace_dir": str(cwd),
        "discussion_max_rounds": cfg.get("discussion_max_rounds", 2),
        "total_duration_seconds": round(time.monotonic() - started, 2),
        "critic": critic_result,
        "pragmatist": pragmatist_result,
    }


@_tracked_role("verifier")
def run_verify(
    *,
    prompt: str,
    workspace_dir: Optional[str] = None,
    mode: str = "review",
    base_branch: Optional[str] = None,
    commit_sha: Optional[str] = None,
    config_path: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    timeout_seconds: Optional[int] = None,
    progress_tracker: Optional[JobProgressTracker] = None,
) -> Dict[str, Any]:
    """Run independent verification in a fresh Codex session (never shares executor session)."""
    cwd = resolve_workspace_dir(workspace_dir)
    role_cfg = get_role_config("verifier", workspace_dir=str(cwd), config_path=config_path)

    if mode == "review":
        return run_role(
            role="verifier",
            prompt=prompt,
            workspace_dir=str(cwd),
            sandbox_override="read-only",
            config_path=config_path,
            reasoning_effort=reasoning_effort,
            timeout_seconds=timeout_seconds,
            progress_tracker=progress_tracker,
        )

    if mode == "test_and_review":
        test_sandbox = role_cfg.get("test_sandbox", "workspace-write")
        return run_role(
            role="verifier",
            prompt=prompt,
            workspace_dir=str(cwd),
            sandbox_override=test_sandbox,
            config_path=config_path,
            reasoning_effort=reasoning_effort,
            timeout_seconds=timeout_seconds,
            progress_tracker=progress_tracker,
        )

    if mode == "git_review":
        runtime = resolve_role_runtime("verifier", role_cfg, reasoning_effort, timeout_seconds)
        # This mode always picks a diff scope (uncommitted, base, or commit).
        prompt_metadata: Dict[str, Any] = {"prompt_applied": False}
        if prompt.strip():
            prompt_metadata["note"] = (
                "Codex CLI's codex review does not support a custom prompt when a diff scope is specified. "
                "Use mode=\"review\" or mode=\"test_and_review\" for custom review instructions."
            )
        if not is_git_repo(cwd):
            return {
                "ok": False,
                "role": "verifier",
                "mode": "git_review",
                **runtime,
                **prompt_metadata,
                "error": f"git_review mode requires a Git repository: {cwd}",
            }

        raw_codex_bin = role_cfg.get("codex_bin", "codex")
        try:
            codex_bin = resolve_codex_bin(raw_codex_bin)
        except FileNotFoundError as exc:
            missing = str(exc) or str(raw_codex_bin or "codex")
            return {
                "ok": False,
                "role": "verifier",
                "mode": "git_review",
                **runtime,
                **prompt_metadata,
                "error": f"Codex executable not found: {missing}. Check PATH or set codex_bin in the user configuration file (see codex_get_config).",
                "workspace_dir": str(cwd),
            }
        model = role_cfg.get("model", "default")
        effort = runtime["reasoning_effort"]
        timeout_seconds = runtime["timeout_seconds"]
        extra_config = role_cfg.get("extra_config", [])

        # Scope flags (--uncommitted/--base/--commit) and custom prompts are mutually exclusive.
        use_uncommitted = not base_branch and not commit_sha
        cmd, stdin_text = build_review_command(
            codex_bin=codex_bin,
            model=model,
            reasoning_effort=effort,
            extra_config=extra_config,
            uncommitted=use_uncommitted,
            base_branch=base_branch,
            commit_sha=commit_sha,
            custom_prompt=None,
        )
        started = time.monotonic()
        try:
            proc, _ = _stream_process(
                cmd, input=stdin_text, cwd=str(cwd), timeout=timeout_seconds,
                progress_tracker=progress_tracker, role="verifier", jsonl=False,
            )
            duration = round(time.monotonic() - started, 2)
            output = (proc.stdout or "").strip() or (proc.stderr or "").strip()
            result: Dict[str, Any] = {
                "ok": proc.returncode == 0,
                "role": "verifier",
                "mode": "git_review",
                "model_config": model,
                **runtime,
                **prompt_metadata,
                "workspace_dir": str(cwd),
                "duration_seconds": duration,
                "exit_code": proc.returncode,
                "response": output,
            }
            if proc.returncode != 0:
                result["stderr"] = (proc.stderr or "").strip()[-2000:]
            return result
        except FileNotFoundError:
            return {
                "ok": False,
                "role": "verifier",
                "mode": "git_review",
                **runtime,
                **prompt_metadata,
                "error": f"Codex executable not found: {codex_bin}. Check PATH or set codex_bin in the user configuration file (see codex_get_config).",
            }
        except subprocess.TimeoutExpired:
            progress_tracker.finish("verifier", "timed_out")
            return {
                "ok": False,
                "role": "verifier",
                "mode": "git_review",
                **runtime,
                **prompt_metadata,
                "error": f"Codex review timed out after {timeout_seconds}s.",
            }

    raise ValueError(f"Unsupported verify mode '{mode}'. Use: review, test_and_review, git_review")
