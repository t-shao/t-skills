"""Thread-safe progress snapshots with only allowlisted activity names."""

import threading
import time
from collections import deque

_SAFE_TOOLS = frozenset(("read_file", "grep_search", "list_dir", "find_files",
                         "write_file", "run_command", "call_mcp_tool", "execute_url"))
_TERMINAL = ("completed", "failed", "timed_out")


class JobProgressTracker:
    def __init__(self, role):
        self.role = role
        self._lock = threading.Lock()
        self._seq = 0
        self._start = time.monotonic()
        self._finish = None
        self._state = "starting"
        self._phase = "starting"
        self._activity = None
        self._denied = 0
        self._recent = deque(maxlen=5)

    def _record(self, phase, summary):
        self._phase = phase
        self._activity = summary
        self._seq += 1
        self._recent.append({"elapsed_seconds": round(time.monotonic() - self._start, 2),
                             "summary": summary})

    def running(self):
        with self._lock:
            self._state = "running"
            self._record("working", "Gemini started")

    def event(self, event, denied_count):
        with self._lock:
            if self._state in _TERMINAL:
                return
            self._denied = denied_count
            kind = event.get("event")
            if kind == "init":
                self._record("working", "Gemini session started")
            elif kind == "step_update":
                step = event.get("step_update")
                if not isinstance(step, dict):
                    return
                if step.get("step_type") == "tool":
                    name = step.get("tool_name")
                    if not isinstance(name, str) or name not in _SAFE_TOOLS:
                        name = "tool"
                    state = step.get("state")
                    summary = {"ACTIVE": "Using", "DONE": "Finished", "ERROR": "Error from"}.get(
                        state if isinstance(state, str) else "", "Activity from")
                    self._record("tool_activity", f"{summary} {name}")
                elif step.get("step_type") == "agent_response":
                    if self._phase != "responding":
                        self._record("responding", "Gemini response streaming")
            elif kind == "result":
                self._record("working", "Gemini reported a result")

    def finish(self, state):
        with self._lock:
            if self._state not in _TERMINAL:
                self._state = state
                self._finish = time.monotonic()
                self._record(state, {"completed": "Gemini completed", "failed": "Gemini failed",
                                     "timed_out": "Gemini timed out"}[state])

    def snapshot(self):
        with self._lock:
            return {"seq": self._seq, "roles": {self.role: {
                "state": self._state, "phase": self._phase, "current_activity": self._activity,
                "duration_seconds": round((self._finish or time.monotonic()) - self._start, 2),
                "denied_action_count": self._denied,
                "recent_milestones": [dict(item) for item in self._recent],
            }}}
