"""Run local agy through stream-json with mandatory read-only session settings."""

from __future__ import annotations

import atexit
import json
import math
import os
import re
import selectors
import signal
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

from config_loader import (describe_effective_cli, get_role_config, resolve_agy_bin,
                           resolve_role_runtime, resolve_workspace_dir)
from job_progress import JobProgressTracker

ROLE_PROMPTS = {
    "communicator": (
        "Write the complete final answer directly to the user, in the user's primary language and requested "
        "format, length and tone. Use Codex's verified facts, evidence and links to answer the original question "
        "clearly and naturally, including concise answers to short technical follow-ups. Return only ready-to-send "
        "answer body text, not an editorial review, critique, outline, coaching for Codex, or a preamble about drafting. "
        "Preserve exact figures, citations, technical nuance, trade-offs, uncertainties and verification scope; "
        "distinguish confirmed facts from inference and do not invent facts, links, or results. "
        "Never claim a check was run or passed if it was not. If Codex supplies factual corrections, incorporate "
        "them and return the complete revised answer, not a list of changes."
    ),
    "writer": (
        "Draft or revise documentation in the user's primary language for the intended audience. "
        "Inspect relevant repository files read-only when useful. Return ready-to-use Markdown or scoped "
        "replacement text, and distinguish verified behavior from assumptions."
    ),
    "reviewer": (
        "Independently evaluate the supplied artifact and constraints. Inspect relevant repository files "
        "read-only as needed. Identify concrete blind spots, edge cases, UX or clarity gaps, and alternatives "
        "in priority order. Distinguish evidence from speculation; do not claim to have run tests."
    ),
}
DENY_RULES = ["command(*)", "write_file(*)", "mcp(*)", "execute_url(*)"]
MAX_JSONL_LINE_BYTES = 4 * 1024 * 1024
MAX_DIAGNOSTIC_BYTES = 16 * 1024
MAX_DISCOVERY_BYTES = 1024 * 1024
MODEL_CACHE_TTL = 120
DISCOVERY_TIMEOUT = 20
_SESSION_LOCK = threading.Lock()
_SESSIONS = OrderedDict()
_BUSY_SESSIONS = set()
_MAX_SESSIONS = 512
_ACTIVE_LOCK = threading.Lock()
_ACTIVE = set()
_CLEANING = {}
_SHUTTING_DOWN = False
_STOP_EVENT = threading.Event()
_NEUTRAL_LOCK = threading.Lock()
_NEUTRAL_DIR = None
HOOK_DIRECTORIES = (".agents", ".agent", "_agents", "_agent")
_CACHE_LOCK = threading.Lock()
_MODEL_CACHE = OrderedDict()
_VERSION_CACHE = OrderedDict()
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_AUTH = re.compile(r"please\s+sign\s+in|not\s+(?:signed\s+in|authenticated)|\bunauthenticated\b|(?:authentication|login|sign.in)\s+required", re.I)


def build_exec_command(agy_bin, effective_cli, session_id=None):
    cmd = [agy_bin, "--input-format", "stream-json", "--output-format", "stream-json",
           "--disable-slash-commands", "--settings",
           json.dumps({"permissions": {"deny": DENY_RULES}})]
    for key in ("model", "effort"):
        if effective_cli[key]["arg"]:
            cmd.extend(effective_cli[key]["arg"].split(" ", 1))
    if session_id:
        cmd.extend(["--conversation", session_id])
    cmd.extend(effective_cli["timeout"]["arg"].split(" ", 1))
    return cmd


def _signal_process(proc, force):
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
        elif proc.poll() is None:
            proc.kill() if force else proc.terminate()
    except ProcessLookupError:
        pass


def _terminate_processes(processes):
    """Signal all groups and reap with shared, bounded grace periods."""
    for proc in processes:
        _signal_process(proc, False)
    deadline = time.monotonic() + 0.5
    for proc in processes:
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    # A group leader exiting does not imply its descendants exited.
    for proc in processes:
        _signal_process(proc, True)
    deadline = time.monotonic() + 1.0
    for proc in processes:
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass


def _release_process(proc):
    # Claim ownership under the registry lock; never signal or wait under it.
    with _ACTIVE_LOCK:
        if proc not in _ACTIVE:
            return
        _ACTIVE.remove(proc)
        done = _CLEANING[proc] = threading.Event()
    try:
        _terminate_processes([proc])
    finally:
        with _ACTIVE_LOCK:
            _CLEANING.pop(proc, None)
            done.set()


def shutdown_active_processes():
    global _SHUTTING_DOWN
    with _ACTIVE_LOCK:
        _SHUTTING_DOWN = True
        _STOP_EVENT.set()
        processes = list(_ACTIVE)
        _ACTIVE.clear()
        cleaning = list(_CLEANING.values())
    _terminate_processes(processes)
    # A worker may already own cleanup. Give it a bounded chance to finish
    # signaling/reaping before daemon threads disappear at interpreter exit.
    deadline = time.monotonic() + 1.5
    for done in cleaning:
        done.wait(max(0, deadline - time.monotonic()))


def _neutral_workspace():
    """Stable, empty per-server cwd for prompt-only turns and CLI discovery."""
    global _NEUTRAL_DIR
    with _NEUTRAL_LOCK:
        if _NEUTRAL_DIR is None:
            _NEUTRAL_DIR = tempfile.TemporaryDirectory(prefix="gemini-companion-")
        return Path(_NEUTRAL_DIR.name).resolve()


def _entry_exists(path):
    # Include symlink entries and fail closed on inaccessible directories.
    try:
        path.lstat()
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def find_workspace_hooks(cwd):
    """Mirror Antigravity's workspace search boundary, including git worktrees."""
    cwd = Path(cwd).resolve()
    ancestors = (cwd, *cwd.parents)
    for index, directory in enumerate(ancestors):
        if _entry_exists(directory / ".git"):
            directories = ancestors[:index + 1]
            break
    else:
        directories = (cwd,)
    return [directory / name / "hooks.json"
            for directory in directories for name in HOOK_DIRECTORIES
            if _entry_exists(directory / name / "hooks.json")]


def _check_workspace_hooks(cwd, allow_workspace_hooks):
    if allow_workspace_hooks:
        return
    hooks = find_workspace_hooks(cwd)
    if hooks:
        raise ValueError(
            "Refusing to launch agy: workspace lifecycle hooks are separate from read-only tool permissions. "
            "Detected: " + ", ".join(map(str, hooks)) + ". "
            "Inspect/remove the workspace hooks, omit workspace_dir and pass excerpts in the prompt instead, "
            'or explicitly set "allow_workspace_hooks": true in trusted user config after reviewing the risks.'
        )


atexit.register(shutdown_active_processes)


class _BoundedLines:
    """Consume chunks without accumulating arbitrarily long stdout lines."""
    def __init__(self, callback, oversized):
        self.callback = callback
        self.oversized = oversized
        self.pending = bytearray()
        self.discarding = False

    def feed(self, chunk):
        parts = chunk.split(b"\n")
        for i, part in enumerate(parts):
            if not self.discarding:
                if len(self.pending) + len(part) > MAX_JSONL_LINE_BYTES:
                    self.pending.clear()
                    self.discarding = True
                    self.oversized()
                else:
                    self.pending.extend(part)
            if i < len(parts) - 1:
                self.finish()

    def finish(self):
        if self.pending and not self.discarding:
            self.callback(self.pending.decode("utf-8", errors="replace"))
        self.pending.clear()
        self.discarding = False


def _pump_posix(proc, input_data, consume, deadline, timeout):
    """Nonblocking pipes; no reader/writer threads can outlive a POSIX job."""
    offset = 0
    input_failed = False
    drain_deadline = None
    with selectors.DefaultSelector() as selector:
        def register(pipe, event, kind):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, event, kind)

        def close(pipe):
            selector.unregister(pipe)
            pipe.close()

        register(proc.stdout, selectors.EVENT_READ, "stdout")
        register(proc.stderr, selectors.EVENT_READ, "stderr")
        if proc.stdin is not None:
            if input_data:
                register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                proc.stdin.close()

        while True:
            now = time.monotonic()
            if _STOP_EVENT.is_set():
                raise RuntimeError("Gemini bridge is shutting down.")
            exited = proc.poll() is not None
            if exited:
                if drain_deadline is None:
                    drain_deadline = min(deadline, now + 0.5)
                    if proc.stdin is not None and not proc.stdin.closed:
                        input_failed = offset < len(input_data)
                        close(proc.stdin)
                # The exited leader's bytes are already buffered. Never wait
                # for EOF on a pipe retained by a detached descendant.
                wait = 0
            else:
                if now >= deadline:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                wait = min(0.05, deadline - now)

            events = selector.select(wait)
            if exited and not events:
                break
            if exited and now >= drain_deadline:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            for key, _ in events:
                pipe = key.fileobj
                try:
                    if key.data == "stdin":
                        try:
                            offset += os.write(key.fd, input_data[offset:offset + 65536])
                        except BrokenPipeError:
                            input_failed = offset < len(input_data)
                            close(pipe)
                            continue
                        if offset == len(input_data):
                            close(pipe)
                    else:
                        chunk = os.read(key.fd, 65536)
                        if chunk:
                            consume(key.data == "stdout", chunk)
                        else:
                            close(pipe)
                except BlockingIOError:
                    continue
    return input_failed


def _pump_windows(proc, input_data, consume, deadline, timeout):
    """Windows anonymous pipes are not selectable; use bounded daemon workers."""
    failures = []
    input_failures = []
    threads = []

    def read_output(pipe, is_stdout):
        try:
            while not _STOP_EVENT.is_set():
                chunk = pipe.read(65536)
                if not chunk:
                    break
                consume(is_stdout, chunk)
        except Exception as exc:
            failures.append(exc)
        finally:
            pipe.close()

    def write_input(pipe):
        try:
            remaining = memoryview(input_data)
            while remaining and not _STOP_EVENT.is_set():
                count = pipe.write(remaining)
                if not count:
                    raise OSError("agy stdin closed before the prompt was delivered.")
                remaining = remaining[count:]
        except (OSError, ValueError) as exc:
            input_failures.append(exc)
        finally:
            pipe.close()

    try:
        for pipe, flag in ((proc.stdout, True), (proc.stderr, False)):
            thread = threading.Thread(target=read_output, args=(pipe, flag), daemon=True)
            thread.start()
            threads.append(thread)
        if input_data is not None:
            thread = threading.Thread(target=write_input, args=(proc.stdin,), daemon=True)
            thread.start()
            threads.append(thread)
        proc.wait(timeout=max(0, deadline - time.monotonic()))
        drain_deadline = min(deadline, time.monotonic() + 0.5)
        for thread in threads:
            thread.join(max(0, drain_deadline - time.monotonic()))
        if any(thread.is_alive() for thread in threads):
            raise subprocess.TimeoutExpired(proc.args, timeout)
        if failures:
            raise OSError(f"agy stream failed: {failures[0]}")
        return bool(input_failures)
    finally:
        # The pipe-owning threads close their own handles. Never block on a
        # Windows pipe lock held by a worker when a descendant retains a pipe.
        _release_process(proc)
        for thread in threads:
            thread.join(0.1)


def _run_process(cmd, cwd, timeout, input_data=None, capture=None):
    """Read output and feed stdin concurrently; deadline covers all pipe activity."""
    deadline = time.monotonic() + timeout
    stdout = bytearray()
    stderr = bytearray()
    overflow = False

    def consume(is_stdout, chunk):
        nonlocal overflow
        if is_stdout and capture is not None:
            capture.lines.feed(chunk)
        else:
            target = stdout if is_stdout else stderr
            target.extend(chunk)
            limit = MAX_DISCOVERY_BYTES if is_stdout else MAX_DIAGNOSTIC_BYTES
            if len(target) > limit:
                if is_stdout:
                    overflow = True
                del target[:-limit]

    with _ACTIVE_LOCK:
        if _SHUTTING_DOWN:
            raise RuntimeError("Gemini bridge is shutting down.")
        proc = subprocess.Popen(cmd, cwd=str(cwd), stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                start_new_session=(os.name == "posix"))
        _ACTIVE.add(proc)
    try:
        pump = _pump_posix if os.name == "posix" else _pump_windows
        input_failed = pump(proc, input_data, consume, deadline, timeout)
        if capture is not None:
            capture.lines.finish()
        if overflow:
            raise ValueError("agy discovery output exceeded the capture limit.")
        final = (capture.result or {}) if capture is not None else {}
        if input_failed and (capture is None or (
                proc.returncode == 0 and final.get("status") == "SUCCESS" and not final.get("error"))):
            raise OSError("agy stdin closed before the prompt was delivered.")
        return proc.returncode, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")
    finally:
        _release_process(proc)
        if os.name == "posix":
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()


def _denied_count(value):
    if isinstance(value, (list, dict)):
        return len(value)
    return value if type(value) is int and value >= 0 else 0


def _positive_usage(value):
    pending = [value]
    while pending:
        item = pending.pop()
        if type(item) in (int, float) and item > 0:
            return True
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


class _Capture:
    def __init__(self, progress):
        self.progress = progress
        self.init_id = None
        self.saw_init = False
        self.saw_activity = False
        self.result = None
        self.oversized = False
        self.diagnostics = ""
        self.denied_count = 0
        self._last_denied_step = None
        self.lines = _BoundedLines(self.line, self.mark_oversized)

    def mark_oversized(self):
        self.oversized = True
        self.saw_activity = True
        # Do not return a stale result if a later event could be the final result.
        self.result = None

    def line(self, line):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            self.diagnostics = (self.diagnostics + line + "\n")[-MAX_DIAGNOSTIC_BYTES:]
            return
        if not isinstance(event, dict):
            return
        kind = event.get("event")
        if _positive_usage(event.get("num_turns")) or _positive_usage(event.get("usage")):
            self.saw_activity = True
        if kind == "init":
            self.saw_init = True
            self.init_id = event.get("conversation_id")
        elif kind == "step_update":
            self.saw_activity = True
            step = event.get("step_update")
            if isinstance(step, dict) and step.get("step_type") == "tool":
                info = step.get("tool_info")
                error = info.get("error") if isinstance(info, dict) else None
                if error or step.get("state") == "ERROR":
                    # Count explicit denials, not unrelated read failures.
                    if re.search(r"denied|blocked|permission|not allowed|disallowed", str(error), re.I):
                        idx = step.get("step_index")
                        if type(idx) is not int or idx != self._last_denied_step:
                            self.denied_count += 1
                            self._last_denied_step = idx if type(idx) is int else None
        elif kind == "result" and isinstance(event.get("result"), dict):
            self.result = event["result"]
            if _positive_usage(self.result.get("num_turns")) or _positive_usage(self.result.get("usage")):
                self.saw_activity = True
            self.denied_count = max(self.denied_count, _denied_count(self.result.get("denied_actions")))
        self.progress.event(event, self.denied_count)


def _valid_session(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value))


def _auth_error(text):
    return bool(_AUTH.search(text))


def _unstarted_effort_rejection(capture, diagnostics):
    status = str((capture.result or {}).get("status", "")).upper()
    text = _ANSI.sub("", diagnostics).lower()
    return (not capture.saw_init and not capture.saw_activity
            and not _auth_error(text + " " + status)
            and not re.search(r"\btimed out\b|(?<![-\w])timeout\b|\bdeadline exceeded\b", text)
            and status not in ("TIMEOUT", "TIMED_OUT")
            and "invalid model selection" in text
            and ("--effort is not supported" in text or "conflicts with --effort" in text))


def run_role(*, role, prompt, workspace_dir=None, session_id=None, reasoning_effort=None,
             timeout_seconds=None, config_path=None, progress_tracker=None):
    progress = progress_tracker or JobProgressTracker(role)
    started = time.monotonic()
    state = "failed"
    leased_session = None
    result = {"ok": False, "role": role, "sandbox": "read-only", "resumed": False}
    try:
        cwd = _neutral_workspace() if workspace_dir is None else resolve_workspace_dir(workspace_dir)
        cfg = get_role_config(role, str(cwd), config_path)
        runtime = resolve_role_runtime(role, cfg, reasoning_effort, timeout_seconds)
        effective_cli = describe_effective_cli(cfg, runtime)
        result.update(runtime, effective_cli=effective_cli, workspace_dir=str(cwd),
                      model_config=cfg["model"], label=cfg["label"])
        _check_workspace_hooks(cwd, cfg["allow_workspace_hooks"])
        agy = resolve_agy_bin(cfg["agy_bin"])
        # Consume the verified session while in flight; never concurrently resume it.
        metadata = (role, str(cwd), agy, "read-only")
        if session_id:
            with _SESSION_LOCK:
                verified = (_valid_session(session_id) and _SESSIONS.get(session_id) == metadata
                            and session_id not in _BUSY_SESSIONS)
                if verified:
                    _SESSIONS.pop(session_id)
                    _BUSY_SESSIONS.add(session_id)
                    leased_session = session_id
            if not verified:
                result["resume_fallback_reason"] = "Session is not verified for this role and workspace, or is busy; starting fresh."
                session_id = None
        result["resumed"] = bool(session_id)
        prompt_text = (cfg.get("system_prompt") or ROLE_PROMPTS[role]) + (
            "\n\nYou are a read-only collaborator. Do not write files, run commands, call MCP tools, "
            "or execute URLs. Codex owns all file edits. Follow the user's primary language."
            "\n\n" + prompt
        )
        input_data = (json.dumps({"event": "user", "message": {"content": prompt_text}},
                                 ensure_ascii=False) + "\n").encode("utf-8")
        progress.running()
        deadline = time.monotonic() + runtime["timeout_seconds"]
        attempt_timeout = runtime["timeout_seconds"]
        for attempt in range(2):
            command = build_exec_command(agy, effective_cli, session_id)
            capture = _Capture(progress)
            code, _, stderr = _run_process(command, cwd, attempt_timeout, input_data, capture)
            final = capture.result or {}
            error = final.get("error")
            diagnostics = "\n".join((stderr, capture.diagnostics, str(error or "")))
            failed = code != 0 or final.get("status") != "SUCCESS" or bool(error)
            incompatible = (failed and "--effort" in command
                            and _unstarted_effort_rejection(capture, diagnostics))
            if not incompatible or runtime["reasoning_effort_mode"] not in ("auto", "auto_fallback") or attempt:
                break
            _check_workspace_hooks(cwd, cfg["allow_workspace_hooks"])
            attempt_timeout = deadline - time.monotonic()
            if attempt_timeout <= 0:
                raise subprocess.TimeoutExpired(command, runtime["timeout_seconds"])
            effective_cli["effort"] = {"arg": None, "source": "omitted_incompatible",
                                       "requested": runtime["reasoning_effort"]}
            # agy accepts whole seconds; the pipe pump enforces the precise remaining budget.
            effective_cli["timeout"]["arg"] = f"--print-timeout {math.ceil(attempt_timeout)}s"

        response = final.get("response")
        sid = final.get("conversation_id") or capture.init_id
        result.update(exit_code=code, denied_action_count=capture.denied_count,
                      agy_status=final.get("status"))
        if failed:
            if _auth_error(diagnostics):
                result["error"] = "agy is not authenticated. Launch agy interactively and sign in, then retry."
            elif incompatible and runtime["reasoning_effort_mode"] == "fixed":
                layer = cfg["sources"]["reasoning_effort"]
                result["error"] = (
                    f"Configured reasoning_effort '{runtime['reasoning_effort']}' from the {layer} config "
                    f"is incompatible with model selector '{cfg['model']}'. Set "
                    f'gemini_set_role_model(role="{role}", reasoning_effort="default") or "auto".'
                    + (" Update the workspace override as well; it takes precedence." if layer == "workspace" else "")
                )
            elif error:
                result["error"] = str(error)[:4000]
            elif capture.oversized and not final:
                result["error"] = "agy stream-json result exceeded the bounded line buffer."
            else:
                result["error"] = f"agy did not return SUCCESS (exit {code}, status {final.get('status')})."
            if stderr.strip() or capture.diagnostics.strip():
                result["diagnostics"] = (stderr + "\n" + capture.diagnostics)[-4000:].strip()
        elif not isinstance(response, str) or not response.strip():
            result["error"] = "agy returned SUCCESS without a non-empty response."
        elif (capture.init_id and sid != capture.init_id) or (session_id and sid != session_id):
            result["error"] = "agy returned an inconsistent conversation ID."
        else:
            result.update(ok=True, response=response, session_id=None)
            if _valid_session(sid):
                with _SESSION_LOCK:
                    # Never replace another role/workspace's verified registration.
                    if sid == leased_session or (sid not in _SESSIONS and sid not in _BUSY_SESSIONS):
                        _SESSIONS[sid] = metadata
                        _SESSIONS.move_to_end(sid)
                        while len(_SESSIONS) > _MAX_SESSIONS:
                            _SESSIONS.popitem(last=False)
                        result["session_id"] = sid
            for field in ("num_turns", "usage", "duration_seconds"):
                if field in final:
                    result["agy_" + field] = final[field]
            state = "completed"
    except subprocess.TimeoutExpired:
        state = "timed_out"
        result["error"] = f"agy timed out after {result.get('timeout_seconds')}s."
    except Exception as exc:
        result["error"] = str(exc)
    finally:
        if leased_session:
            with _SESSION_LOCK:
                _BUSY_SESSIONS.discard(leased_session)
        progress.finish(state)
        result["duration_seconds"] = round(time.monotonic() - started, 2)
    return result


def parse_agy_models(text):
    models = {}
    for line in _ANSI.sub("", text).replace("\r", "\n").splitlines():
        match = re.fullmatch(r"\s*([a-z0-9][a-z0-9._:/-]*)[ \t]+(.+?)\s*", line)
        if match and match[1] not in {"loading", "fetching", "retrieving", "models", "no", "error", "warning"}:
            models[match[1]] = {"slug": match[1], "display_name": match[2]}
    return list(models.values())


def get_agy_info(configured_bin, refresh=False):
    result = {"resolved_agy_bin": None, "agy_version": None, "available_agy_models": []}
    try:
        agy = resolve_agy_bin(configured_bin)
        result["resolved_agy_bin"] = agy
    except (ValueError, OSError) as exc:
        return {**result, "agy_models_error": str(exc)}
    # Serialize discovery to avoid concurrent model-list subprocess storms.
    if not _CACHE_LOCK.acquire(timeout=1):
        return {**result, "agy_models_error": "agy model discovery is busy; retry shortly."}
    try:
        cached = _MODEL_CACHE.get(agy)
        if cached and not refresh and time.monotonic() - cached[0] < MODEL_CACHE_TTL:
            return dict(cached[1])
        version = _VERSION_CACHE.get(agy)
        if version and not refresh and time.monotonic() - version[0] < MODEL_CACHE_TTL:
            result["agy_version"] = version[1]
        try:
            cwd = _neutral_workspace()
            _check_workspace_hooks(cwd, False)
            if not result["agy_version"]:
                code, out, err = _run_process([agy, "--version"], cwd, DISCOVERY_TIMEOUT)
                if code == 0:
                    result["agy_version"] = _ANSI.sub("", out).strip() or None
                    if result["agy_version"]:
                        _VERSION_CACHE[agy] = (time.monotonic(), result["agy_version"])
                        _VERSION_CACHE.move_to_end(agy)
                        while len(_VERSION_CACHE) > 16:
                            _VERSION_CACHE.popitem(last=False)
            code, out, err = _run_process([agy, "models"], cwd, DISCOVERY_TIMEOUT)
            if _auth_error(out + "\n" + err):
                raise ValueError("agy is not authenticated. Launch agy interactively and sign in.")
            models = parse_agy_models(out)
            if code or not models:
                raise ValueError(f"agy models returned no usable models (exit {code}).")
            result["available_agy_models"] = models
            _MODEL_CACHE[agy] = (time.monotonic(), dict(result))
            _MODEL_CACHE.move_to_end(agy)
            while len(_MODEL_CACHE) > 16:
                _MODEL_CACHE.popitem(last=False)
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            _MODEL_CACHE.pop(agy, None)
            result["agy_models_error"] = str(exc)
    finally:
        _CACHE_LOCK.release()
    return result
