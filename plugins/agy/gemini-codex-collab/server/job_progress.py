"""Bounded, thread-safe progress metadata; never retain raw CLI output here."""

from __future__ import annotations

import os
import re
import shlex
import threading
import time
from collections import deque
from typing import Any, Dict, Iterable, Optional

_TERMINAL = {"completed", "failed", "timed_out"}
# Only known executable names are exposed, never arbitrary tokens or arguments.
_COMMANDS = frozenset("""
    pytest py.test python python3 uv pip pip3 git rg grep find ls cat sed awk
    npm npx node yarn pnpm make cmake cargo rustc go java javac gradle mvn
    curl wget bash sh zsh fish docker kubectl swift xcodebuild ruff mypy
    unittest echo pwd chmod mkdir cp mv rm touch head tail diff patch
""".split())


def command_summary(command: Any) -> str:
    """Recognize a command without exposing paths, arguments or shell contents."""
    if not isinstance(command, str):
        return "shell command"
    try:
        for _ in range(3):
            # The useful portion is at the start; do not tokenize megabyte-sized arguments.
            command = command[:4096]
            lexer = shlex.shlex(command, posix=True)
            # Whitespace splitting preserves executable paths and flags.
            # Configure the lexer before requesting the first token.
            lexer.whitespace_split = True
            lexer.commenters = ""
            name = os.path.basename(next(lexer, ""))
            if name in {"bash", "sh", "zsh", "fish"}:
                flag = next(lexer, "")
                if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", flag):
                    # Recognize the first executable inside a quoted shell body,
                    # even when a very long argument would truncate the closing quote.
                    try:
                        command = next(lexer, "")
                    except ValueError:
                        prefix = re.match(r"""^\s*[^\s]+\s+-[a-zA-Z]*c[a-zA-Z]*\s+(['"])""", command)
                        if not prefix:
                            return "shell command"
                        command = command[prefix.end():]
                    continue
            return name if name in _COMMANDS else "shell command"
    except ValueError:
        pass
    return "shell command"


class JobProgressTracker:
    def __init__(self, roles: Iterable[str] = ()) -> None:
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
                    "reconnect_count": 0, "recent_milestones": deque(maxlen=5),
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

    def _activity(self, role: str, phase: str, kind: str, summary: str) -> None:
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
            data["recent_milestones"].append({
                "elapsed_seconds": round(now - data["started_at"], 2),
                "kind": kind, "summary": summary,
            })
            self._seq += 1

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
                name = command_summary(item.get("command"))
                if event_type == "item.completed":
                    code = item.get("exit_code")
                    status = f" (exit {code})" if type(code) is int and abs(code) <= 2147483647 else ""
                    self._activity(role, "working", "command_completed", f"Command completed{status}: {name}")
                elif event_type in ("item.started", "item.updated"):
                    self._activity(role, "running_command", "command_started", f"Running command: {name}")
            elif item_type in ("agent_message", "assistant_message", "message") and event_type in ("item.started", "item.updated", "item.completed"):
                # Agent text may contain patches, raw command output or secrets.
                self._activity(role, "working", "agent_message", "Agent message received")
            elif item_type == "reasoning" and event_type in ("item.started", "item.updated", "item.completed"):
                self._activity(role, "working", "reasoning", "Codex reasoning activity")
            elif item_type == "file_change" and event_type == "item.completed":
                self._activity(role, "working", "file_change", "File change reported")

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
                    "recent_milestones": [dict(m) for m in data["recent_milestones"]],
                    "duration_seconds": round((data["finished_at"] or now) - data["started_at"], 2),
                }
            return {"seq": self._seq, "roles": roles}

    @staticmethod
    def _age(now: float, timestamp: Optional[float]) -> Optional[float]:
        return None if timestamp is None else round(now - timestamp, 2)
