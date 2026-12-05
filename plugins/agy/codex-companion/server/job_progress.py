"""Bounded, thread-safe progress metadata; never retain raw CLI output here."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import threading
import time
from collections import deque
from typing import Any, Dict, Iterable, Optional

_TERMINAL = {"completed", "failed", "timed_out"}
# Unknown executables may themselves be sensitive; only recognize known names.
_COMMANDS = frozenset("""
    pytest py.test python python3 uv pip pip3 git rg grep find ls cat sed awk
    npm npx node yarn pnpm make cmake cargo rustc go java javac gradle mvn
    curl wget bash sh zsh fish docker kubectl swift xcodebuild ruff mypy
    unittest echo printf tee pwd chmod mkdir cp mv rm touch head tail diff patch
""".split())


_REDACTED = "[REDACTED]"
_SECRET_KEY = r"[\w-]*(?:token|secret|password|pass|key|auth|cookie|credential)[\w-]*"
_SECRET_VALUE = r"""(?:"(?:\\.|[^"\\])*(?:"|\Z)|'(?:\\.|[^'\\])*(?:'|\Z)|[^\s,;}]+)"""
_SECRET_ASSIGN = re.compile(
    rf"""(?i)(?<![\w-])({_SECRET_KEY}["']?\s*[:=]\s*){_SECRET_VALUE}"""
)
_SECRET_PREFIX = re.compile(r"\b(?:sk-|ghp_|AIza)[A-Za-z0-9_-]+")
_SENSITIVE_FLAG = re.compile(r"(?i)^--(?:token|api-key|password|secret)(?:=|$)")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Match complete quoted paths (including spaces) or unquoted paths, not URL components.
_PATH_IN_TEXT = re.compile(
    r"""(?<![\w/:])(?:"(?:file://)?(~?/[^"\n]+)"|'(?:file://)?(~?/[^'\n]+)'|(?:file://)?(~?/[^\s"'\x60<>,;:()]+))"""
)
_HOME_PATH_IN_TEXT = re.compile(r"""(?<![\w/])(?:file://)?/(?:Users|home)/[^\s"'\x60<>,;:()]+""")
_HEADER_FLAGS = {"-H", "--header"}
_HTTP_VALUE_FLAGS = {"--cookie", "-b", "--user", "-u", "--data", "--data-raw",
                     "--data-binary", "-d", "--form", "-F"}


def _limit(text: str, size: int) -> str:
    return text if len(text) <= size else text[:size - 1] + "…"


def _limit_boundary(text: str, size: int) -> str:
    if len(text) <= size:
        return text
    # Include one lookahead character to recognize a sentence ending at size.
    ends = [m.end() for m in re.finditer(r"[。！？]|[.!?](?=\s)", text[:size + 1])
            if size - 100 <= m.end() <= size]
    if ends:
        return text[:ends[-1]]
    # Safe text has already normalized whitespace to single spaces.
    boundary = text.rfind(" ", size - 80, size)
    if boundary != -1:
        return text[:boundary] + "…"
    return _limit(text, size)


def _redact(text: str) -> str:
    # Header values can include several credentials (e.g. a Cookie list).
    # Discard the complete header line instead of guessing where values end.
    text = re.sub(r"(?i)\b(Authorization|Cookie|X-API-Key)\s*:[^\n]*",
                  lambda m: m.group(1) + ": " + _REDACTED, text)
    text = re.sub(rf"(?i)\bBearer\s+{_SECRET_VALUE}", "Bearer " + _REDACTED, text)
    text = re.sub(r"(?<=://)[^/\s?#]+@", _REDACTED + "@", text)
    text = _SECRET_ASSIGN.sub(lambda m: m.group(1) + _REDACTED, text)
    return _SECRET_PREFIX.sub(_REDACTED, text)


def _workspace_path(workspace_dir: Optional[str]) -> Optional[str]:
    return os.path.realpath(os.path.expanduser(workspace_dir)) if workspace_dir else None


def _path_display(path: str, workspace: Optional[str]) -> tuple[str, str]:
    """Return a canonical identity and a safe display path; never expose external parents."""
    expanded = os.path.expanduser(path)
    absolute = os.path.isabs(expanded)
    if workspace or absolute:
        joined = os.path.join(workspace or "", expanded)
        try:
            identity = os.path.realpath(joined)
        except (OSError, ValueError):
            identity = os.path.abspath(joined)
    else:
        identity = os.path.normpath(expanded)
    normalized = os.path.normcase(identity)
    if workspace and (normalized == os.path.normcase(workspace)
                      or normalized.startswith(os.path.normcase(workspace.rstrip(os.sep) + os.sep))):
        display = os.path.relpath(identity, workspace)
    elif os.path.isabs(identity) or identity.startswith(".." + os.sep) or identity == "..":
        parts = identity.strip(os.sep).split(os.sep)
        # A home directory's basename is itself a username.
        if len(parts) <= 2 and parts[0] in {"Users", "home"}:
            display = "[external path]"
        else:
            display = os.path.basename(identity) or "[external path]"
    else:
        display = identity
    return identity, _limit(_redact(" ".join(display.split())), 160)


def _safe_text(text: str, workspace: Optional[str]) -> str:
    text = _PATH_IN_TEXT.sub(
        lambda m: _path_display(next(g for g in m.groups() if g is not None), workspace)[1],
        _redact(text),
    )
    text = _HOME_PATH_IN_TEXT.sub(
        lambda m: _path_display(m.group().removeprefix("file://"), workspace)[1], text
    )
    return " ".join(text.split())


def _agent_note(item: Dict[str, Any], workspace: Optional[str]) -> str:
    text = item.get("text")
    if not isinstance(text, str) or not text.strip():
        content = item.get("content")
        text = "\n".join(
            part if isinstance(part, str) else part["text"] for part in content
            if isinstance(part, str) or (isinstance(part, dict) and isinstance(part.get("text"), str))
        ) if isinstance(content, list) else ""
    # Drop complete and unterminated code fences/patch blocks. A bare unified
    # diff hunk has no reliable terminator, so discard the rest of that text.
    text = re.sub(r"```[\s\S]*?(?:```|\Z)", "", text)
    text = re.sub(r"\*\*\* Begin Patch[\s\S]*?(?:\*\*\* End Patch|\Z)", "", text)
    text = re.split(r"(?m)^\s*(?:@@|diff --git |--- a/|\*\*\* (?:Update|Add|Delete) File:)", text, maxsplit=1)[0]
    return _limit_boundary(_safe_text(text, workspace), 240)


def _lexer(command: str, *, shell: bool = False) -> shlex.shlex:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>\n" if shell else False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if shell:
        lexer.whitespace = " \t\r"
    return lexer


def _unwrap_shell(command: str) -> str:
    for _ in range(3):
        lexer = _lexer(command)
        name = os.path.basename(next(lexer, ""))
        if name not in {"bash", "sh", "zsh", "fish"}:
            break
        flag = next(lexer, "")
        if not re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", flag):
            break
        try:
            command = next(lexer, "")
        except ValueError:
            # A bounded preview may cut off a long shell body. Keep only its
            # header; command parsing below never enters heredoc/script bodies.
            prefix = re.match(r"""^\s*[^\s]+\s+-[a-zA-Z]*c[a-zA-Z]*\s+(['"])""", command)
            if not prefix:
                return ""
            command = command[prefix.end():]
    return command


def _is_separator(token: str) -> bool:
    return bool(token) and all(c in ";&|\n" for c in token)


def command_summary(command: Any, workspace_dir: Optional[str] = None) -> str:
    """Summarize a known executable and useful targets, omitting sensitive payloads."""
    if not isinstance(command, str):
        return "shell command"
    workspace = _workspace_path(workspace_dir)
    try:
        # Bound parsing cost regardless of inline script/output size.
        lexer = _lexer(_unwrap_shell(command[:4096]), shell=True)
        name = next(lexer, "")
        while name:
            if _is_separator(name) or _ASSIGNMENT.match(name) or name == "env":
                name = next(lexer, "")
                continue
            if name in {"cd", "set", "export"}:
                for token in lexer:
                    if _is_separator(token):
                        break
                name = next(lexer, "")
                continue
            break
        name = os.path.basename(name)
        if name not in _COMMANDS:
            return "shell command"

        args = []
        redirect = None
        heredoc = False
        try:
            for token in lexer:
                if _is_separator(token):
                    break
                if token in {"<<", "<<<"}:
                    heredoc = True
                    break
                if token in {">", ">>"}:
                    redirect = next(lexer, "")
                    continue
                if token in {"<", ">&", "2>"}:
                    break
                args.append(token)
        except ValueError:
            # Incomplete quoted arguments are never included.
            pass

        if heredoc:
            if name in {"cat", "tee"}:
                target = redirect or next((a for a in args if not a.startswith("-")), None)
                if target:
                    return _limit("write " + _path_display(target, workspace)[1], 90)
            if name in {"python", "python3", "bash", "sh", "zsh", "node"}:
                return name + " - (inline script)"
            return name + " (inline input)"

        safe = [name]
        skip_value = False
        for index, token in enumerate(args):
            if skip_value:
                skip_value = False
                continue
            flag, equals, value = token.partition("=")
            if _SENSITIVE_FLAG.match(token):
                safe.append(flag + "=" + _REDACTED)
                skip_value = not equals
            elif flag in _HEADER_FLAGS or token.startswith("-H"):
                safe.append(("-H" if token.startswith("-H") else flag) + "=" + _REDACTED)
                skip_value = not equals and token in _HEADER_FLAGS
                header = args[index + 1] if skip_value and index + 1 < len(args) else value or token[2:]
                # An unquoted sensitive header may have additional words in
                # subsequent tokens; never include them in the summary.
                if re.fullmatch(r"(?i)(?:Authorization|Cookie|X-API-Key):", header):
                    break
            elif name in {"curl", "wget"} and flag in _HTTP_VALUE_FLAGS:
                safe.append(flag + "=" + _REDACTED)
                skip_value = not equals
            elif token in {"-c", "-e", "--eval", "--execute"} and name in {
                "python", "python3", "bash", "sh", "zsh", "node", "sed", "awk"
            }:
                safe.append(token + " (inline script)")
                break
            elif name in {"echo", "printf"}:
                break  # Literal output is not an execution target.
            elif _ASSIGNMENT.match(token) and re.fullmatch(_SECRET_KEY, flag, re.IGNORECASE):
                safe.append(flag + "=" + _REDACTED)
            elif token.startswith(("/", "~/", "../")):
                safe.append(_path_display(token, workspace)[1])
            elif equals and value.startswith(("/", "~/", "../")):
                safe.append(flag + "=" + _path_display(value, workspace)[1])
            else:
                safe.append(_safe_text(token, workspace))
        # Redact again across token boundaries (e.g. unquoted Bearer values).
        return _limit(_safe_text(" ".join(safe), workspace), 90)
    except (ValueError, OSError):
        return "shell command"


class JobProgressTracker:
    def __init__(self, roles: Iterable[str] = (), workspace_dir: Optional[str] = None) -> None:
        self._workspace = _workspace_path(workspace_dir)
        self._lock = threading.Lock()
        self._seq = 0
        self._roles: Dict[str, Dict[str, Any]] = {}
        for role in roles:
            self.ensure_role(role)

    def ensure_role(self, role: str) -> None:
        with self._lock:
            if role not in self._roles:
                self._roles[role] = {
                    "state": "starting", "phase": "starting",
                    "current_activity": None, "last_activity_at": None,
                    "last_output_at": None, "commands_completed": 0,
                    "reconnect_count": 0, "recent_milestones": deque(maxlen=8),
                    "latest_agent_note": None, "files_changed": deque(maxlen=15),
                    "seen_files": set(),
                    "started_at": time.monotonic(), "finished_at": None,
                }
                self._seq += 1

    def running(self, role: str) -> None:
        with self._lock:
            data = self._roles[role]
            if data["state"] == "starting":
                data.update(state="running", phase="working")
                self._seq += 1

    def output(self, role: str) -> None:
        with self._lock:
            data = self._roles[role]
            if data["state"] not in _TERMINAL:
                data["last_output_at"] = time.monotonic()
                self._seq += 1

    def _activity(
        self, role: str, phase: str, kind: str, summary: str, *,
        item_id: Optional[str] = None, agent_note: str = "",
        files: Iterable[tuple[str, str]] = (),
    ) -> None:
        with self._lock:
            data = self._roles[role]
            if data["state"] in _TERMINAL:
                return
            now = time.monotonic()
            data.update(phase=phase, current_activity=summary, last_activity_at=now)
            if kind == "command_completed":
                data["commands_completed"] += 1
            if kind == "reconnecting":
                data["reconnect_count"] += 1
            if agent_note:
                data["latest_agent_note"] = agent_note
            if kind == "agent_message":
                # The latest note is already exposed independently. Preserve
                # milestone capacity for commands and other activity.
                self._seq += 1
                return
            for identity, path in files:
                data["seen_files"].add(identity)
                recent = data["files_changed"]
                if path in recent:
                    recent.remove(path)
                recent.append(path)
            milestone = {
                "elapsed_seconds": round(now - data["started_at"], 2),
                "kind": kind, "summary": summary,
            }
            if item_id is not None:
                milestone["item_id"] = item_id
                for previous in reversed(data["recent_milestones"]):
                    if previous.get("item_id") == item_id and previous["kind"] == "command_started":
                        # Keep the safe start summary if a recovered oversized
                        # completion lacks a complete command field.
                        if summary.endswith(": shell command"):
                            previous_command = previous["summary"].removeprefix("run: ")
                            milestone["summary"] = summary.removesuffix("shell command") + previous_command
                            data["current_activity"] = milestone["summary"]
                        data["recent_milestones"].remove(previous)
                        data["recent_milestones"].append(milestone)
                        break
                else:
                    data["recent_milestones"].append(milestone)
            else:
                data["recent_milestones"].append(milestone)
            self._seq += 1

    def _file_changes(self, item: Dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
        changes = item.get("changes")
        entries = changes if isinstance(changes, list) else []
        files: Dict[str, tuple[str, str]] = {}
        for entry in [*entries, item]:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path") or entry.get("file_path")
            if not isinstance(path, str) or not path.strip():
                continue
            identity, display = _path_display(path, self._workspace)
            # Count unique canonical paths, without retaining external paths
            # or accidentally merging two different files with the same basename.
            digest = hashlib.sha256(identity.encode("utf-8", errors="surrogatepass")).hexdigest()
            files.setdefault(digest, (display, entry.get("kind")))
        if len(files) == 1:
            display, kind = next(iter(files.values()))
            verb = {"add": "Added", "update": "Updated", "delete": "Deleted"}.get(
                kind if isinstance(kind, str) else "", "Changed")
            summary = f"{verb} {display}"
        elif files:
            summary = f"Changed {len(files)} files: " + ", ".join(p for p, _ in files.values())
        else:
            summary = "File change reported"
        return _limit(summary, 160), [(key, value[0]) for key, value in files.items()]

    def event(self, role: str, event: Dict[str, Any]) -> None:
        event_type = event.get("type")
        item = event.get("item")
        if event_type == "error":
            message = event.get("message")
            if not isinstance(message, str) and isinstance(event.get("error"), dict):
                message = event["error"].get("message")
            if isinstance(message, str):
                if (re.search(r"\breconnect(?:ing|ed|ion)?\b|\bconnection (?:reset|closed|lost)\b",
                              message, re.IGNORECASE)
                        or (re.search(r"\bretr(?:y|ying|ied)\b", message, re.IGNORECASE)
                            and re.search(r"\b(?:network|connection|socket|websocket|http|transport)\b",
                                          message, re.IGNORECASE))):
                    attempt = re.search(r"reconnect(?:ing)?[ .:]+(\d{1,3}/\d{1,3})\b", message, re.IGNORECASE)
                    summary = "Reconnecting..." + (" " + attempt.group(1) if attempt else "")
                    self._activity(role, "reconnecting", "reconnecting", summary)
                else:
                    self._activity(role, "working", "error", "Codex reported an error")
        elif event_type == "thread.started":
            self._activity(role, "working", "thread_started", "Codex session started")
        elif event_type in ("turn.started", "turn.completed", "turn.failed"):
            # A turn is not a process/job terminal state.
            self._activity(role, "working", event_type.replace(".", "_"), {
                "turn.started": "Turn started",
                "turn.completed": "Turn reported complete",
                "turn.failed": "Turn reported failure",
            }[event_type])
        elif isinstance(item, dict):
            item_type = item.get("type")
            if item_type == "command_execution":
                name = command_summary(item.get("command"), self._workspace)
                item_id = item.get("id")
                # Keep only a fixed-size internal correlation key.
                item_id = (
                    hashlib.sha256(repr(item_id).encode("utf-8", errors="surrogatepass")).hexdigest()
                    if type(item_id) in (str, int) else None
                )
                if event_type == "item.completed":
                    code = item.get("exit_code")
                    status = ("ok" if code == 0 else f"exit {code}") if type(code) is int and abs(code) <= 2147483647 else "done"
                    self._activity(role, "working", "command_completed", f"{status}: {name}", item_id=item_id)
                elif event_type in ("item.started", "item.updated"):
                    self._activity(role, "running_command", "command_started", f"run: {name}", item_id=item_id)
            elif item_type in ("agent_message", "assistant_message", "message") and event_type in ("item.started", "item.updated", "item.completed"):
                note = _agent_note(item, self._workspace)
                self._activity(role, "working", "agent_message",
                               "Status note updated" if note else "Agent message received", agent_note=note)
            elif item_type == "reasoning" and event_type in ("item.started", "item.updated", "item.completed"):
                self._activity(role, "working", "reasoning", "Codex reasoning activity")
            elif item_type == "file_change" and event_type == "item.completed":
                summary, files = self._file_changes(item)
                self._activity(role, "working", "file_change", summary, files=files)

    def finish(self, role: str, state: str) -> None:
        with self._lock:
            data = self._roles[role]
            if data["state"] not in _TERMINAL:
                data.update(state=state, phase=state, finished_at=time.monotonic())
                self._seq += 1

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            roles = {}
            for role, data in self._roles.items():
                roles[role] = {
                    "state": data["state"], "phase": data["phase"],
                    "current_activity": data["current_activity"],
                    "last_activity_seconds_ago": self._age(now, data["last_activity_at"]),
                    "last_output_seconds_ago": self._age(now, data["last_output_at"]),
                    "commands_completed": data["commands_completed"],
                    "reconnect_count": data["reconnect_count"],
                    "latest_agent_note": data["latest_agent_note"],
                    "files_changed": list(data["files_changed"]),
                    "files_changed_count": len(data["seen_files"]),
                    "recent_milestones": [
                        {key: m[key] for key in ("elapsed_seconds", "kind", "summary")}
                        for m in list(data["recent_milestones"])[-4:]
                    ],
                    "duration_seconds": round((data["finished_at"] or now) - data["started_at"], 2),
                }
            return {"seq": self._seq, "roles": roles}

    @staticmethod
    def _age(now: float, timestamp: Optional[float]) -> Optional[float]:
        return None if timestamp is None else round(now - timestamp, 2)
