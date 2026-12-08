"""Unit and end-to-end MCP stdio integration tests for codex-companion."""

from __future__ import annotations

import json
import os
import queue
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import config_loader
import codex_runner
from job_progress import command_summary
from codex_runner import (
    JobProgressTracker,
    build_exec_command,
    build_review_command,
    parse_jsonl_events,
    run_council,
    run_role,
    run_verify,
)
from config_loader import (
    SHIPPED_CONFIG_PATH,
    VALID_ROLES,
    get_config_path,
    get_user_config_path,
    get_role_config,
    load_config,
    resolve_codex_bin,
    resolve_role_runtime,
    update_role_config,
)

MOCK_CODEX_SCRIPT = """#!{python_bin}
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""

started_at = time.time()
delay = float(os.environ.get("MOCK_CODEX_DELAY", "0"))
if delay > 0:
    time.sleep(delay)
ended_at = time.time()

if args and args[0] == "review":
    print(json.dumps({"mock_review_args": args, "stdin": stdin_data}, ensure_ascii=False))
    sys.exit(0)

out_file = None
if "-o" in args:
    idx = args.index("-o")
    if idx + 1 < len(args):
        out_file = Path(args[idx + 1])

is_resume = len(args) >= 2 and args[0] == "exec" and args[1] == "resume"
session_id = "sess-resumed-999" if is_resume else f"sess-{os.getpid()}"

payload = {
    "args": args,
    "cwd": os.getcwd(),
    "is_resume": is_resume,
    "started_at": started_at,
    "ended_at": ended_at,
    "prompt_preview": stdin_data[:120],
}
response_text = "MOCK_OK:" + json.dumps(payload, ensure_ascii=False)

if out_file is not None:
    out_file.write_text(response_text, encoding="utf-8")

print(json.dumps({"type": "thread.started", "thread_id": session_id}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": response_text}}))
sys.exit(0)
"""


STREAM_CODEX_SCRIPT = r"""#!{python_bin}
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}), flush=True)

def gate():
    deadline = time.monotonic() + 10
    while not Path(os.environ["STREAM_GATE"]).exists():
        if time.monotonic() >= deadline:
            sys.exit(8)
        time.sleep(0.01)

mode = os.environ["STREAM_MODE"]
args = sys.argv[1:]
if mode == "silent":
    Path(os.environ["STREAM_PID"]).write_text(str(os.getpid()))
    if os.name == "posix":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(30)
    sys.exit(9)
if mode.startswith("review"):
    assert sys.stdin.read() == ""
    target = sys.stderr if mode == "review_stderr" else sys.stdout
    print("review starting", file=target, flush=True)
    gate()
    print("R" * (2 * 1024 * 1024), file=target, flush=True)
    sys.exit(0)

if mode == "stress":
    # Emit enough data to fill both pipes BEFORE reading a very large prompt.
    sys.stderr.write("private stderr\n" * 500000)
    sys.stderr.flush()
    print('{"type":"item.completed","item":{"type":"agent_message","text":"' +
          "X" * (2 * 1024 * 1024) + '"}}', flush=True)
prompt = "" if mode == "orphan_pipe" else sys.stdin.read()
emit("thread.started", thread_id="stream-session")
if mode == "gate":
    emit("item.completed", item={"type": "agent_message", "text": "Checking tests. token=DEMO_PRIVATE_VALUE"})
    emit("item.completed", item={"type": "file_change", "changes": [
        {"path": str(Path.cwd() / "server" / "test.py"), "kind": "update"}]})
emit("item.started", item={"type": "command_execution", "id": "command-1", "command":
     "/bin/zsh -lc 'pytest --token DEMO_PRIVATE_VALUE'"})
if mode == "shutdown":
    if os.name == "posix":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    # The descendant also ignores TERM and would write a marker if not killed.
    subprocess.Popen([sys.executable, "-B", "-c",
        "import os,signal,time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
        "gate=Path(os.environ['STREAM_GATE']); "
        "gate.with_suffix('.child-ready').touch(); deadline=time.monotonic()+10; "
        "exec('while not gate.exists() and time.monotonic()<deadline: time.sleep(0.01)'); "
        "gate.with_suffix('.descendant-wrote').touch()"])
    Path(os.environ["STREAM_PID"]).write_text(str(os.getpid()))
    gate()
    Path(os.environ["STREAM_GATE"]).with_suffix(".parent-wrote").touch()
    sys.exit(0)
if mode in ("oversized_final", "oversized_final_file", "oversized_then_new"):
    emit("item.completed", item={"type": "agent_message", "text": "old intermediate answer"})
    emit("item.completed", item={"type": "agent_message", "text": "X" * (2 * 1024 * 1024)})
    emit("turn.completed")
    if mode == "oversized_final_file":
        Path(args[args.index("-o") + 1]).write_text("authoritative file result", encoding="utf-8")
    elif mode == "oversized_then_new":
        emit("item.completed", item={"type": "agent_message", "text": "new fallback result"})
    sys.exit(0)
if mode in ("oversized_command", "oversized_command_no_code"):
    item = {"type": "command_execution", "id": "command-1", "command": "pytest --token DEMO_PRIVATE_VALUE",
            "aggregated_output": "SECRET_PAYLOAD" * 150000}
    if mode == "oversized_command":
        item["exit_code"] = 0
    else:
        # The command field itself exceeds the bounded JSONL head preview.
        # The completion must inherit the safe, previously reported name.
        item["command"] += " " + "X" * 3000
    emit("item.completed", item=item)
    gate()
    emit("item.completed", item={"type": "agent_message", "text": "fallback after command"})
    sys.exit(0)
if mode == "reconnect":
    emit("error", message="Reconnecting... 2/5")
    gate()
elif mode == "turn":
    emit("turn.completed")
    gate()
elif mode == "council" and "Critic in a technical design council" in prompt:
    gate()
elif mode == "gate":
    gate()
emit("item.completed", item={"type": "command_execution", "command": "python3",
                            "exit_code": 0, "aggregated_output": "private stdout"})
emit("item.completed", item={"type": "file_change", "patch": "private patch"})
emit("item.completed", item={"type": "agent_message", "text": "fallback result"})
emit("turn.completed")
if mode != "stress":
    Path(args[args.index("-o") + 1]).write_text("file result", encoding="utf-8")
if mode == "orphan_pipe":
    # The direct child exits without reading stdin. Its descendant holds
    # all three inherited pipes until the test releases the gate.
    subprocess.Popen([sys.executable, "-B", "-c",
        "import os,time; from pathlib import Path; "
        "gate=Path(os.environ['STREAM_GATE']); deadline=time.monotonic()+8; "
        "exec('while not gate.exists() and time.monotonic()<deadline: time.sleep(0.01)'); "
        "gate.with_suffix('.done').touch()"])
"""



class JobProgressTests(unittest.TestCase):
    def setUp(self):
        self.workspace = str(Path.cwd() / "mock-workspace")
        self.tracker = JobProgressTracker(["executor"], workspace_dir=self.workspace)

    def event(self, item_type, event_type="item.completed", **fields):
        self.tracker.event("executor", {"type": event_type, "item": {"type": item_type, **fields}})

    def role(self):
        return self.tracker.snapshot()["roles"]["executor"]

    def test_agent_note_sanitization(self):
        self.assertIsNone(self.role()["latest_agent_note"])
        self.event("agent_message", text="```python\nPRIVATE_CODE\n```")
        self.assertEqual(self.role()["current_activity"], "Agent message received")
        self.assertIsNone(self.role()["latest_agent_note"])
        self.event("agent_message", content=[
            {"text": "Inspecting\n  server/job_progress.py."},
            {"text": "```python\nPRIVATE_CODE\n```"},
            {"text": "*** Begin Patch\n+PRIVATE_PATCH\n*** End Patch"},
            {"text": "Bearer DEMO_BEARER token='DEMO TOKEN' sk-DEMO_SK ghp_DEMO_GH AIzaDEMO_GOOGLE"},
            {"text": "@@ -1 +1 @@\n+PRIVATE_HUNK"},
        ])
        note = self.role()["latest_agent_note"]
        self.assertTrue(note.startswith("Inspecting server/job_progress.py."))
        self.assertEqual(note.count("[REDACTED]"), 5)
        self.assertEqual(self.role()["current_activity"], "Status note updated")
        self.assertEqual(self.role()["recent_milestones"], [])
        self.assertNotIn("DEMO", json.dumps(self.role()))
        self.assertNotIn("PRIVATE_", json.dumps(self.role()))
        self.event("agent_message", text="Reviewing " + "x" * 300 + " secret=DEMO_SECRET")
        self.assertEqual(len(self.role()["latest_agent_note"]), 240)
        self.assertEqual(self.role()["current_activity"], "Status note updated")

    def test_agent_note_length_and_boundaries(self):
        english = ("I have reviewed the progress tracker and confirmed that command events contain enough information to recover safe summaries. "
                   "Next I will update the snapshot format and run the full regression suite to verify compatibility.")
        chinese = "检查完成。" + "已核对命令事件与进度快照的对应关系，" * 10 + "即将运行回归测试。"
        short_first = "Ready. " + "Reviewing diagnostics for all command events " * 4 + "Done."
        words = "diagnostics " * 30
        for note in (english, chinese):
            self.assertGreater(len(note), 160)
            self.assertLessEqual(len(note), 240)
        for text, expected in (
            (english, english),
            (chinese, chinese),
            (short_first + " " + "More work " * 30, short_first),
            (chinese + "下一步" * 100, chinese),
            ("x" * 239 + ". " + "Later " * 10, "x" * 239 + "."),
            (words, ("diagnostics " * 20).rstrip() + "…"),
            ("中" * 300, "中" * 239 + "…"),
            ("x" * 300, "x" * 239 + "…"),
            ("x" * 240, "x" * 240),
        ):
            with self.subTest(text=text[:30]):
                self.event("agent_message", text=text)
                self.assertEqual(self.role()["latest_agent_note"], expected)
                self.assertLessEqual(len(expected), 240)

    def test_agent_note_is_sanitized_before_truncation(self):
        external = str(Path("/") / "Users" / "PRIVATE_NAME" / ("P" * 300) / "outside.py")
        text = f"Reviewing token={'SECRET' * 80} and file://{external}. " + "Verified command handling. " * 5
        self.event("agent_message", text=text + "\n```python\n" + "PRIVATE_CODE" * 50 + "\n```")
        expected = "Reviewing token=[REDACTED] and outside.py. " + "Verified command handling. " * 5
        self.assertEqual(self.role()["latest_agent_note"], expected.rstrip())

    def test_agent_message_updates_heartbeat_without_consuming_milestones(self):
        with patch("job_progress.time.monotonic", return_value=100):
            tracker = JobProgressTracker(["executor"])
            tracker.running("executor")
            tracker.event("executor", {"type": "item.started", "item": {
                "type": "command_execution", "command": "git status"}})
        with patch("job_progress.time.monotonic", return_value=102):
            before = tracker.snapshot()
            for item_type, event_type in (("agent_message", "item.started"),
                                          ("assistant_message", "item.updated"),
                                          ("message", "item.completed")):
                note = "Checking milestone order: " + item_type
                tracker.event("executor", {"type": event_type, "item": {"type": item_type, "text": note}})
                after = tracker.snapshot()
                role = after["roles"]["executor"]
                self.assertEqual(role["latest_agent_note"], note)
                self.assertEqual(role["current_activity"], "Status note updated")
                self.assertEqual(role["last_activity_seconds_ago"], 0)
                self.assertEqual(role["recent_milestones"], before["roles"]["executor"]["recent_milestones"])
                self.assertEqual(json.dumps(after).count(note), 1)
                self.assertEqual(after["seq"], before["seq"] + 1)
                before = after
        with patch("job_progress.time.monotonic", return_value=104):
            tracker.event("executor", {"type": "item.completed", "item": {"type": "message", "text": ""}})
            after = tracker.snapshot()
        role = after["roles"]["executor"]
        self.assertEqual(role["latest_agent_note"], note)
        self.assertEqual(role["current_activity"], "Agent message received")
        self.assertEqual(role["last_activity_seconds_ago"], 0)
        self.assertEqual(role["recent_milestones"], before["roles"]["executor"]["recent_milestones"])
        self.assertEqual(after["seq"], before["seq"] + 1)

    def test_agent_note_paths_and_quoted_credentials(self):
        external = str(Path("/") / "Users" / "PRIVATE_NAME" / "PRIVATE_PARENT" / "outside.py")
        internal = os.path.join(self.workspace, "server", "job_progress.py")
        self.event("agent_message", text=f"Checked `{internal}` and file://{external}")
        self.assertIn(os.path.join("server", "job_progress.py"), self.role()["latest_agent_note"])
        self.assertIn("outside.py", self.role()["latest_agent_note"])
        self.assertNotIn("PRIVATE_", self.role()["latest_agent_note"])
        self.event("agent_message", text=r'password="DEMO\"SECRET" Bearer "DEMO TOKEN"')
        self.assertEqual(self.role()["latest_agent_note"], "password=[REDACTED] Bearer [REDACTED]")
        self.event("agent_message", text="Working\n*** Begin Patch\n+PRIVATE_PATCH")
        self.assertEqual(self.role()["latest_agent_note"], "Working")

    def test_file_changes_track_unique_relative_paths(self):
        self.event("file_change", changes=[
            {"path": os.path.join(self.workspace, "server", "job_progress.py"), "kind": "update"},
        ])
        rel = os.path.join("server", "job_progress.py")
        self.assertEqual(self.role()["current_activity"], "Updated " + rel)
        self.event("file_change", file_path=rel, kind="update", patch="PRIVATE_PATCH")
        self.assertEqual(self.role()["files_changed"], [rel])
        self.assertEqual(self.role()["files_changed_count"], 1)
        self.event("file_change", changes=[{"path": path, "kind": "add"} for path in ("a.py", "b.py", "c.py")])
        self.assertEqual(self.role()["current_activity"], "Changed 3 files: a.py, b.py, c.py")
        external = str(Path("/") / "Users" / "PRIVATE_NAME" / "PRIVATE_DIR" / "outside.py")
        self.event("file_change", path=external, kind="delete")
        self.assertEqual(self.role()["current_activity"], "Deleted outside.py")
        self.event("file_change", path=os.path.join("..", "private-parent", "other.py"))
        self.assertEqual(self.role()["files_changed"][-2:], ["outside.py", "other.py"])
        self.assertNotIn("PRIVATE_", json.dumps(self.role()))
        self.assertNotIn("private-parent", json.dumps(self.role()))
        for n in range(20):
            self.event("file_change", path=f"file{n}.py")
        self.assertEqual(self.role()["files_changed"], [f"file{n}.py" for n in range(5, 20)])
        self.assertEqual(self.role()["files_changed_count"], 26)
        self.event("file_change", path=rel)
        self.assertEqual(self.role()["files_changed"][-1], rel)
        self.assertEqual(self.role()["files_changed_count"], 26)
        snapshot = self.role()
        snapshot["files_changed"].clear()
        self.assertEqual(len(self.role()["files_changed"]), 15)

    def test_command_summary_targets_and_inline_payloads(self):
        target = os.path.join(self.workspace, "server", "job_progress.py")
        rel = os.path.join("server", "job_progress.py")
        for command, expected in [
            (f"cd {self.workspace} && python3 -B -m unittest server.tests", "python3 -B -m unittest server.tests"),
            (f"set -euo pipefail; cd {self.workspace}; git status --short", "git status --short"),
            ("set -e\nAPI_KEY=DEMO_KEY git status --short", "git status --short"),
            (f"cat > {target} <<'EOF'\nPRIVATE_BODY\nEOF", f"write {rel}"),
            (f"tee {target} <<'EOF'\nPRIVATE_BODY\nEOF", f"write {rel}"),
            ("python3 - <<'PY'\nPRIVATE_BODY\nPY", "python3 - (inline script)"),
            (f"git diff {target}", f"git diff {rel}"),
            ("/bin/zsh -lc 'git status --short'", "git status --short"),
            ("bash -c 'git status --short'", "git status --short"),
            ("/bin/zsh -lc 'python3 - <<PY\n" + "PRIVATE_BODY" * 1000 + "\nPY'", "python3 - (inline script)"),
        ]:
            with self.subTest(command=command):
                self.assertEqual(command_summary(command, self.workspace), expected)
        self.assertEqual(command_summary("git status --short"), "git status --short")
        self.assertLessEqual(len(command_summary("git diff " + "x" * 300)), 90)

    def test_command_summary_redacts_credentials_and_external_paths(self):
        external = str(Path("/") / "home" / "DEMO_NAME" / "DEMO_DIR" / "test.py")
        cases = [
            ("curl -H 'Authorization: Bearer DEMO_BEARER' https://example.org", "curl -H=[REDACTED]"),
            ("curl --header='Cookie: a=DEMO_COOKIE; b=DEMO_SECOND'", "curl --header=[REDACTED]"),
            ("curl -H 'X-API-Key: DEMO_HEADER'", "curl -H=[REDACTED]"),
            ("curl -HCookie: session=DEMO_HEADER", "curl -H=[REDACTED]"),
            ("curl --header 'Authorization: Bearer DEMO_HEADER'", "curl --header=[REDACTED]"),
            ("pytest --token=DEMO_TOKEN --password 'DEMO PASSWORD' --api-key DEMO_KEY --secret DEMO_SECRET", "pytest --token=[REDACTED]"),
            ("API_KEY='DEMO KEY' TOKEN=DEMO_TOKEN git status --short", "git status --short"),
            ("git clone https://DEMO_USER:DEMO_PASSWORD@example.org/repo", "https://[REDACTED]@example.org/repo"),
            ("pytest sk-DEMO_SK ghp_DEMO_GH AIzaDEMO_GOOGLE", "pytest [REDACTED] [REDACTED] [REDACTED]"),
            (f"python3 {external}", "python3 test.py"),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                summary = command_summary(command, self.workspace)
                self.assertIn(expected, summary)
                self.assertNotIn("DEMO", summary)
                self.assertLessEqual(len(summary), 90)

    def test_command_milestones_merge_by_id_and_move_to_tail(self):
        with patch("job_progress.time.monotonic", return_value=100):
            tracker = JobProgressTracker(["executor"])
        def event(event_type, item_id, **fields):
            tracker.event("executor", {"type": event_type, "item": {
                "type": "command_execution", "id": item_id, **fields}})
        with patch("job_progress.time.monotonic", return_value=101):
            event("item.started", "PRIVATE_ITEM_ID_A", command="git status --short")
        with patch("job_progress.time.monotonic", return_value=102):
            event("item.started", "PRIVATE_ITEM_ID_B", command="pytest")
        with patch("job_progress.time.monotonic", return_value=104):
            event("item.completed", "PRIVATE_ITEM_ID_A", exit_code=0)
        role = tracker.snapshot()["roles"]["executor"]
        self.assertEqual(role["commands_completed"], 1)
        self.assertEqual(len(role["recent_milestones"]), 2)
        self.assertEqual(role["recent_milestones"][0], {
            "elapsed_seconds": 2, "kind": "command_started",
            "summary": "run: pytest",
        })
        self.assertEqual(role["recent_milestones"][1], {
            "elapsed_seconds": 4, "kind": "command_completed",
            "summary": "ok: git status --short",
        })
        self.assertNotIn("PRIVATE_ITEM_ID", json.dumps(role))
        with patch("job_progress.time.monotonic", return_value=105):
            event("item.updated", "PRIVATE_ITEM_ID_B")  # Missing command in update.
            role = tracker.snapshot()["roles"]["executor"]
            self.assertEqual(role["current_activity"], "run: pytest")
            self.assertEqual([m["elapsed_seconds"] for m in role["recent_milestones"]], [4, 5])
            self.assertEqual(role["recent_milestones"][-1]["summary"], "run: pytest")

    def test_command_completion_prefixes(self):
        for code, prefix in ((0, "ok"), (2, "exit 2"), (-9, "exit -9"),
                             (None, "done"), ("0", "done"), (False, "done")):
            with self.subTest(code=code):
                self.event("command_execution", command="pytest", exit_code=code)
                self.assertEqual(self.role()["current_activity"], f"{prefix}: pytest")
                self.assertEqual(self.role()["recent_milestones"][-1]["kind"], "command_completed")

    def test_command_milestones_keep_eight_internally_export_four(self):
        self.event("command_execution", "item.started", id="long", command="pytest --token DEMO_SECRET")
        for n in range(7):
            self.event("command_execution", "item.started", id=f"cmd{n}", command="git status --short")
            self.event("command_execution", id=f"cmd{n}", command="git status --short", exit_code=n)
        milestones = self.tracker._roles["executor"]["recent_milestones"]
        self.assertEqual(milestones.maxlen, 8)
        self.assertEqual(len(milestones), 8)
        self.assertEqual(len(self.role()["recent_milestones"]), 4)
        # A start no longer visible in the public snapshot is still matched.
        self.event("command_execution", id="long")
        role = self.role()
        self.assertEqual(len(milestones), 8)
        self.assertEqual(role["recent_milestones"][-1]["summary"], "done: pytest --token=[REDACTED]")
        self.assertEqual(role["current_activity"], "done: pytest --token=[REDACTED]")
        self.assertEqual(role["commands_completed"], 8)
        self.assertNotIn("DEMO_SECRET", json.dumps(role))
        for n in range(10):
            self.event("command_execution", id=f"new{n}", command="git status --short", exit_code=n)
        role = self.role()
        self.assertEqual(role["commands_completed"], 18)
        self.assertEqual(len(role["recent_milestones"]), 4)
        self.assertEqual(role["recent_milestones"][0]["summary"], "exit 6: git status --short")
        self.assertTrue(all(m["kind"] == "command_completed" for m in role["recent_milestones"]))

    def test_running_snapshot_compact_stateless_and_bounded(self):
        import mcp_server

        note = ("I have reviewed the progress tracker and confirmed that command events contain enough information to recover safe summaries. "
                "Next I will update the snapshot format and run the full regression suite to verify compatibility.")
        commands = (
            "git status --short", "rg -n progress server", "cat server/job_progress.py",
            "git diff --stat", "python3 -B -m unittest discover -s server/tests",
            "git diff --check", "git status --short",
        )
        for roles, tool, limit in (
            (("executor",), "codex_execute", 1300),
            (("critic", "pragmatist"), "codex_council_discuss", 2300),
        ):
            with self.subTest(tool=tool):
                with patch("job_progress.time.monotonic", return_value=100):
                    tracker = JobProgressTracker(roles, workspace_dir="/workspace/project")
                    job = mcp_server._Job("job-12345678", tool, "/workspace/project", 100, tracker)
                for role in roles:
                    tracker.running(role)
                    for i, command in enumerate(commands, 1):
                        with patch("job_progress.time.monotonic", return_value=100 + i):
                            item = {"type": "command_execution", "id": str(i), "command": command}
                            tracker.event(role, {"type": "item.started", "item": item})
                            tracker.event(role, {"type": "item.completed", "item": {**item, "exit_code": 0}})
                    with patch("job_progress.time.monotonic", return_value=108):
                        tracker.event(role, {"type": "item.completed", "item": {
                            "type": "agent_message", "text": note}})
                        tracker.output(role)
                with patch.dict(mcp_server._JOBS, {job.job_id: job}):
                    payloads = []
                    for now in (109, 110):
                        with patch("job_progress.time.monotonic", return_value=now):
                            result = mcp_server.dispatch_tool("codex_job_status", {
                                "job_id": job.job_id, "wait_seconds": 0})
                        self.assertFalse(result["isError"])
                        raw = result["content"][0]["text"]
                        payload = json.loads(raw)
                        self.assertEqual(raw, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
                        self.assertNotIn("\n", raw)
                        self.assertLess(len(raw), limit)
                        self.assertEqual(payload["status"], "running")
                        self.assertEqual(payload["job_id"], job.job_id)
                        self.assertEqual(payload["message"], "Running in background. Briefly update the user in their primary language, then call codex_job_status.")
                        for role in roles:
                            snapshot = payload["progress"]["roles"][role]
                            self.assertEqual(snapshot["latest_agent_note"], note)
                            self.assertEqual(snapshot["current_activity"], "Status note updated")
                            self.assertEqual(snapshot["commands_completed"], 7)
                            self.assertEqual(len(snapshot["recent_milestones"]), 4)
                        payloads.append(payload)
                    self.assertEqual(payloads[0]["progress"]["seq"], payloads[1]["progress"]["seq"])
                    for role in roles:
                        first, second = (p["progress"]["roles"][role] for p in payloads)
                        self.assertEqual(first["recent_milestones"], second["recent_milestones"])
                        self.assertEqual(first["last_activity_seconds_ago"] + 1, second["last_activity_seconds_ago"])
                    job.result = {"ok": True, "response": note}
                    job.done_event.set()
                    final = mcp_server.dispatch_tool("codex_job_status", {"job_id": job.job_id, "wait_seconds": 0})
                    raw = final["content"][0]["text"]
                    self.assertEqual(raw, json.dumps(json.loads(raw), ensure_ascii=False, indent=2))


class ConfigLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.config_path = self.root / "models.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "codex_bin": "/mock/codex",
                    "discussion_max_rounds": 2,
                    "roles": {
                        "critic": {
                            "model": "gpt-6.2-astra",
                            "reasoning_effort": "high",
                            "sandbox": "danger-full-access",  # must be forced back to read-only
                        },
                        "pragmatist": {
                            "model": "default",
                            "reasoning_effort": "medium",
                            "sandbox": "read-only",
                        },
                        "executor": {
                            "model": "gpt-6.2-astra",
                            "reasoning_effort": "high",
                            "sandbox": "workspace-write",
                        },
                        "verifier": {
                            "model": "gpt-6.2-astra",
                            "reasoning_effort": "high",
                            "sandbox": "read-only",
                            "test_sandbox": "workspace-write",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_discussion_roles_forced_read_only(self) -> None:
        critic = get_role_config("critic", config_path=str(self.config_path))
        self.assertEqual(critic["sandbox"], "read-only")

    def test_hot_reload_and_workspace_override(self) -> None:
        ws = self.root / "repo"
        ws.mkdir()
        (ws / ".codex-companion.json").write_text(
            json.dumps({"roles": {"executor": {"model": "gpt-6.2-sol", "reasoning_effort": "xhigh"}}}),
            encoding="utf-8",
        )
        cfg = load_config(workspace_dir=str(ws), config_path=str(self.config_path))
        self.assertEqual(cfg["roles"]["executor"]["model"], "gpt-6.2-sol")
        self.assertEqual(cfg["roles"]["executor"]["reasoning_effort"], "xhigh")
        self.assertEqual(cfg["roles"]["executor"]["sandbox"], "workspace-write")

        # Update global config and verify immediate hot reload
        update_role_config(
            role="critic",
            model="gpt-6.2-sol",
            reasoning_effort="xhigh",
            config_path=str(self.config_path),
        )
        critic = get_role_config("critic", config_path=str(self.config_path))
        self.assertEqual(critic["model"], "gpt-6.2-sol")
        self.assertEqual(critic["reasoning_effort"], "xhigh")

    def test_reject_non_readonly_update_for_discussion_role(self) -> None:
        with self.assertRaises(ValueError):
            update_role_config(
                role="pragmatist",
                sandbox="workspace-write",
                config_path=str(self.config_path),
            )

    def test_auto_and_adaptive_config_and_fallbacks(self) -> None:
        for alias in ("auto", "adaptive"):
            for role, fallback in (("critic", 300), ("pragmatist", 300), ("executor", 900), ("verifier", 450)):
                with self.subTest(alias=alias, role=role):
                    update_role_config(
                        role=role, reasoning_effort=alias, timeout_seconds=alias,
                        config_path=str(self.config_path),
                    )
                    cfg = get_role_config(role, config_path=str(self.config_path))
                    self.assertEqual(cfg["reasoning_effort"], alias)
                    self.assertEqual(cfg["timeout_seconds"], alias)
                    self.assertEqual(resolve_role_runtime(role, cfg), {
                        "reasoning_effort": "high", "reasoning_effort_mode": "auto_fallback",
                        "timeout_seconds": fallback, "timeout_seconds_mode": "auto_fallback",
                    })
                    self.assertEqual(resolve_role_runtime(role, cfg, "xhigh", 720), {
                        "reasoning_effort": "xhigh", "reasoning_effort_mode": "auto",
                        "timeout_seconds": 720, "timeout_seconds_mode": "auto",
                    })

    def test_fixed_values_and_independent_auto_fields(self) -> None:
        for effort in ("", "default", "low", "medium", "high", "xhigh", "max", "ultra"):
            with self.subTest(effort=effort):
                cfg = {"reasoning_effort": effort, "timeout_seconds": 10}
                self.assertEqual(resolve_role_runtime("executor", cfg, "max", 500), {
                    "reasoning_effort": effort or "default", "reasoning_effort_mode": "fixed",
                    "timeout_seconds": 10, "timeout_seconds_mode": "fixed",
                })
        cfg = {"reasoning_effort": "auto", "timeout_seconds": 5000}
        self.assertEqual(resolve_role_runtime("executor", cfg, "medium", 90), {
            "reasoning_effort": "medium", "reasoning_effort_mode": "auto",
            "timeout_seconds": 5000, "timeout_seconds_mode": "fixed",
        })
        cfg = {"reasoning_effort": "low", "timeout_seconds": "adaptive"}
        self.assertEqual(resolve_role_runtime("executor", cfg, "high", 180), {
            "reasoning_effort": "low", "reasoning_effort_mode": "fixed",
            "timeout_seconds": 180, "timeout_seconds_mode": "auto",
        })

    def test_adaptive_validation_and_timeout_clamp(self) -> None:
        cfg = {"reasoning_effort": "auto", "timeout_seconds": "adaptive"}
        for requested, expected in ((-1, 60), (0, 60), (59, 60), (60, 60), (3600, 3600), (3601, 3600)):
            with self.subTest(requested=requested):
                self.assertEqual(resolve_role_runtime("critic", cfg, "low", requested)["timeout_seconds"], expected)
        for invalid in ("", "default", "auto", "adaptive", "invalid", 123):
            with self.subTest(effort=invalid), self.assertRaises(ValueError):
                resolve_role_runtime("critic", cfg, invalid, 300)
        for invalid in (True, False, 1.5, "300", "auto", "adaptive"):
            with self.subTest(timeout=invalid), self.assertRaises(ValueError):
                resolve_role_runtime("critic", cfg, "high", invalid)

    def test_invalid_config_updates_rejected_without_writing(self) -> None:
        original = self.config_path.read_bytes()
        for invalid in (0, -1, True, False, 1.5, "300", "invalid"):
            with self.subTest(timeout=invalid), self.assertRaises(ValueError):
                update_role_config("critic", timeout_seconds=invalid, config_path=str(self.config_path))
        with self.assertRaises(ValueError):
            update_role_config("critic", reasoning_effort="invalid", config_path=str(self.config_path))
        self.assertEqual(self.config_path.read_bytes(), original)


    def test_four_layer_precedence_and_metadata(self) -> None:
        shipped = self.root / "shipped.json"
        shipped.write_text(json.dumps({
            "codex_bin": "shipped-codex", "roles": {"executor": {
                "model": "shipped-model", "reasoning_effort": "low", "timeout_seconds": 123,
            }}
        }))
        self.config_path.write_text(json.dumps({
            "roles": {"executor": {"model": "user-model", "reasoning_effort": "medium"}}
        }))
        ws = self.root / "workspace"
        ws.mkdir()
        override = ws / ".codex-companion.json"
        override.write_text(json.dumps({"roles": {"executor": {"model": "workspace-model"}}}))
        cfg = load_config(str(ws), str(self.config_path), str(shipped))
        self.assertEqual(cfg["codex_bin"], "shipped-codex")
        self.assertEqual(cfg["default_timeout_seconds"], 600)
        role = cfg["roles"]["executor"]
        self.assertEqual(role["model"], "workspace-model")
        self.assertEqual(role["reasoning_effort"], "medium")
        self.assertEqual(role["timeout_seconds"], 123)
        self.assertEqual(role["sandbox"], "workspace-write")
        self.assertEqual(cfg["_meta"], {
            "config_path": str(self.config_path.resolve()),
            "user_config_path": str(self.config_path.resolve()),
            "shipped_config_path": str(shipped.resolve()),
            "loaded_sources": [str(shipped.resolve()), str(self.config_path.resolve()), str(override)],
        })
        same = load_config(config_path=str(shipped), shipped_config_path=str(shipped))
        self.assertEqual(same["_meta"]["loaded_sources"], [str(shipped.resolve())])
        missing = load_config(config_path=str(self.root / "missing"), shipped_config_path=str(self.root / "missing"))
        self.assertEqual(missing["_meta"]["loaded_sources"], [])
        self.assertEqual(missing["codex_bin"], "codex")

    def test_first_update_is_sparse_and_removes_empty_prompt(self) -> None:
        path = self.root / "user" / "models.json"
        original = SHIPPED_CONFIG_PATH.read_bytes()
        update_role_config("critic", model="custom-model", config_path=str(path))
        self.assertEqual(json.loads(path.read_text()), {"roles": {"critic": {"model": "custom-model"}}})
        cfg = load_config(config_path=str(path))
        for role in VALID_ROLES:
            self.assertEqual(cfg["roles"][role]["reasoning_effort"], "auto")
            self.assertEqual(cfg["roles"][role]["timeout_seconds"], "auto")
        self.assertEqual(cfg["roles"]["pragmatist"]["model"], "default")
        update_role_config("executor", system_prompt="Custom prompt", config_path=str(path))
        update_role_config("executor", system_prompt="", config_path=str(path))
        self.assertEqual(json.loads(path.read_text()), {"roles": {"critic": {"model": "custom-model"}}})
        path.unlink()
        update_role_config("verifier", system_prompt="Temporary", config_path=str(path))
        update_role_config("verifier", system_prompt="", config_path=str(path))
        self.assertEqual(json.loads(path.read_text()), {})
        with self.assertRaisesRegex(ValueError, "read-only shipped"):
            update_role_config("critic", model="custom-model", config_path=str(SHIPPED_CONFIG_PATH))
        self.assertEqual(SHIPPED_CONFIG_PATH.read_bytes(), original)

    def test_workspace_rejects_forbidden_keys_and_invalid_values(self) -> None:
        ws = self.root / "workspace"
        ws.mkdir()
        override = ws / ".codex-companion.json"
        cases = [
            {"codex_bin": "/mock/codex"},
            {"default_timeout_seconds": 5},
            {"unknown": True},
            {"roles": {"unknown-role": {"model": "default"}}},
            {"roles": []},
            {"roles": {"critic": []}},
        ]
        for field in ("sandbox", "test_sandbox", "extra_config", "system_prompt", "label", "unknown"):
            cases.append({"roles": {"executor": {field: "invalid"}}})
        for field, values in (
            ("model", (None, 123, "", "has spaces", "bad\"slug", [])),
            ("reasoning_effort", (None, 123, "invalid", [])),
            ("timeout_seconds", (None, False, 0, -1, 1.5, "123", [])),
        ):
            for value in values:
                cases.append({"roles": {"executor": {field: value}}})
        for case in cases:
            with self.subTest(case=case):
                override.write_text(json.dumps(case))
                with self.assertRaisesRegex(ValueError, r"\.codex-companion\.json"):
                    load_config(str(ws), str(self.config_path))

    def test_workspace_accepts_all_allowed_fields(self) -> None:
        ws = self.root / "workspace"
        ws.mkdir()
        (ws / ".codex-companion.json").write_text(json.dumps({"roles": {
            "critic": {"model": "default", "reasoning_effort": "", "timeout_seconds": "adaptive"},
            "executor": {"model": "custom/model-v2", "reasoning_effort": "xhigh", "timeout_seconds": 5000},
        }}))
        cfg = load_config(str(ws), str(self.config_path))
        self.assertEqual(cfg["roles"]["critic"]["sandbox"], "read-only")
        self.assertEqual(cfg["roles"]["critic"]["timeout_seconds"], "adaptive")
        self.assertEqual(cfg["roles"]["critic"]["reasoning_effort"], "")
        self.assertEqual(cfg["roles"]["executor"]["model"], "custom/model-v2")
        self.assertEqual(cfg["roles"]["executor"]["reasoning_effort"], "xhigh")
        self.assertEqual(cfg["roles"]["executor"]["timeout_seconds"], 5000)

    def test_user_configuration_path_precedence(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch("config_loader.Path.home", return_value=self.root):
            fallback = self.root / ".config/codex-companion/models.json"
            self.assertEqual(get_user_config_path(), fallback.resolve())
            self.assertEqual(get_config_path(), fallback.resolve())
            os.environ["PLUGIN_DATA"] = str(self.root / "plugin-data")
            self.assertEqual(get_user_config_path(), (self.root / "plugin-data/models.json").resolve())
            os.environ["CODEX_COMPANION_CONFIG"] = str(self.root / "custom.json")
            self.assertEqual(get_user_config_path(), (self.root / "custom.json").resolve())
            self.assertEqual(get_user_config_path(str(self.config_path)), self.config_path.resolve())

    def test_resolve_codex_bin_fallback_order_and_executability(self) -> None:
        candidates = [
            self.root / ".local/bin/codex", Path("/opt/homebrew/bin/codex"),
            Path("/usr/local/bin/codex"), self.root / ".npm-global/bin/codex",
        ]
        with patch("config_loader.Path.home", return_value=self.root), \
                patch("config_loader.shutil.which", return_value=None), \
                patch("config_loader.Path.is_file", return_value=True), \
                patch("config_loader.os.access", return_value=False) as access:
            with self.assertRaises(FileNotFoundError):
                resolve_codex_bin("codex")
            with self.assertRaises(FileNotFoundError):
                resolve_codex_bin("missing-codex-bin")
            for chosen in candidates:
                access.side_effect = lambda path, mode: path == chosen
                self.assertEqual(resolve_codex_bin("codex"), str(chosen))
            access.side_effect = None
            access.return_value = True
            self.assertEqual(resolve_codex_bin("codex"), str(candidates[0]))
        with patch("config_loader.shutil.which", return_value="/mock/codex"):
            self.assertEqual(resolve_codex_bin("codex"), "/mock/codex")
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertEqual(resolve_codex_bin("~/my-bin/codex"), str(self.root / "my-bin/codex"))
        self.assertEqual(resolve_codex_bin("/mock/custom-codex"), "/mock/custom-codex")

    def test_resolve_codex_bin_empty_relative_and_path_lookup(self) -> None:
        with patch("config_loader.shutil.which", return_value="relative-bin/codex") as which:
            for value in ("", " \t ", None, "codex"):
                with self.subTest(value=value):
                    self.assertEqual(resolve_codex_bin(value), os.path.abspath("relative-bin/codex"))
                    which.assert_called_with("codex")
        for value in ("./bin/codex", "tools/codex", "../codex"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "absolute path"):
                resolve_codex_bin(value)
        with patch("config_loader.shutil.which", return_value="/mock/custom-codex") as which:
            self.assertEqual(resolve_codex_bin("custom-codex"), "/mock/custom-codex")
            which.assert_called_once_with("custom-codex")

    @unittest.skipIf(config_loader.fcntl is None, "POSIX file locking is unavailable")
    def test_concurrent_config_updates_across_processes(self) -> None:
        # Both children wait for a shared start signal and pause after reading;
        # without locking the read/merge/replace sequence, one update is lost.
        self.config_path.write_text("{}")
        gate = self.root / "start"
        script = """
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import config_loader
import codex_runner
from job_progress import command_summary
path, role, gate, ready = sys.argv[2:]
original = config_loader._read_json_file
def slow_read(path):
    value = original(path)
    time.sleep(0.25)
    return value
config_loader._read_json_file = slow_read
Path(ready).touch()
while not Path(gate).exists():
    time.sleep(0.01)
config_loader.update_role_config(role, model=role + "-model", config_path=path)
"""
        processes = []
        ready_paths = []
        try:
            for role in ("executor", "verifier"):
                ready = self.root / (role + ".ready")
                ready_paths.append(ready)
                processes.append(subprocess.Popen(
                    [sys.executable, "-B", "-c", script, str(SERVER_DIR),
                     str(self.config_path), role, str(gate), str(ready)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ))
            deadline = time.monotonic() + 10
            while not all(path.exists() for path in ready_paths):
                if time.monotonic() > deadline:
                    self.fail("Concurrent writers did not become ready")
                time.sleep(0.01)
            gate.touch()
            for proc in processes:
                _, stderr = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(json.loads(self.config_path.read_text()), {"roles": {
                "executor": {"model": "executor-model"}, "verifier": {"model": "verifier-model"},
            }})
            self.assertTrue((self.config_path.parent / ".models.lock").is_file())
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()

    def test_concurrent_config_updates_non_posix_fallback(self) -> None:
        self.config_path.write_text("{}")
        barrier = threading.Barrier(2, timeout=5)
        original_read = config_loader._read_json_file

        def slow_read(path):
            result = original_read(path)
            time.sleep(0.1)
            return result

        def writer(role):
            barrier.wait()
            update_role_config(role, model=role + "-model", config_path=str(self.config_path))

        with patch("config_loader.fcntl", None), \
                patch("config_loader._read_json_file", side_effect=slow_read), \
                ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(writer, role) for role in ("executor", "verifier")]
            for future in futures:
                future.result(timeout=5)
        self.assertEqual(json.loads(self.config_path.read_text()), {"roles": {
            "executor": {"model": "executor-model"}, "verifier": {"model": "verifier-model"},
        }})


class FailureClassificationTests(unittest.TestCase):
    def test_network_symptoms_win_over_timeout(self) -> None:
        stderr = "ERROR failed to refresh available models: request timed out"
        self.assertEqual(codex_runner.classify_failure(None, stderr, timed_out=True), "network")

    def test_plain_timeout_and_other(self) -> None:
        self.assertEqual(codex_runner.classify_failure(None, "", timed_out=True), "timeout")
        self.assertEqual(codex_runner.classify_failure("boom", "oops"), "other")

    def test_auth(self) -> None:
        self.assertEqual(codex_runner.classify_failure(None, "Not logged in, run codex login"), "auth")

    def test_role_prompt_has_isolation_note(self) -> None:
        prompt = codex_runner._build_role_prompt("critic", "hi", {}, is_resume=False)
        self.assertIn("do not read or invoke", prompt)

    def test_verifier_prompt_checks_repo_conventions(self) -> None:
        self.assertIn("repository's own conventions", codex_runner.DEFAULT_ROLE_PROMPTS["verifier"])


class CommandBuilderTests(unittest.TestCase):
    def test_default_council_prompts_keep_complementary_burdens_of_proof(self) -> None:
        topic = "Review this design"
        critic = codex_runner._build_role_prompt("critic", topic, {}, is_resume=False)
        pragmatist = codex_runner._build_role_prompt("pragmatist", topic, {}, is_resume=False)
        self.assertIn("concrete evidence and failure scenarios", critic)
        self.assertIn("confirmed requirements would break under a simpler approach", critic)
        self.assertIn("simplest viable baseline using existing capabilities", pragmatist)
        self.assertIn("confirmed initial-scope goal or acceptance path would actually fail", pragmatist)
        for role in ("critic", "pragmatist"):
            self.assertEqual(codex_runner._build_role_prompt(role, topic, {}, is_resume=True), topic)

    def test_exec_command_omits_model_when_default_and_skips_git_check(self) -> None:
        cmd = build_exec_command(
            codex_bin="/bin/codex",
            cwd=Path("/tmp/work"),
            model="default",
            reasoning_effort="high",
            sandbox="read-only",
            last_message_file=Path("/tmp/out.md"),
            in_git_repo=False,
        )
        self.assertNotIn("-m", cmd)
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertIn("-s", cmd)
        self.assertIn("read-only", cmd)
        self.assertEqual(cmd[-1], "-")

    def test_resume_command_excludes_sandbox_and_cd_flags(self) -> None:
        cmd = build_exec_command(
            codex_bin="/bin/codex",
            cwd=Path("/tmp/work"),
            model="gpt-6.2-astra",
            reasoning_effort="xhigh",
            sandbox="workspace-write",
            last_message_file=Path("/tmp/out.md"),
            session_id="thread-abc",
            in_git_repo=True,
        )
        self.assertEqual(cmd[:3], ["/bin/codex", "exec", "resume"])
        self.assertNotIn("-s", cmd)
        self.assertNotIn("-C", cmd)
        self.assertIn("-m", cmd)
        self.assertEqual(cmd[-2:], ["thread-abc", "-"])

    def test_review_command_flags(self) -> None:
        cmd, stdin_text = build_review_command(
            codex_bin="/bin/codex",
            model="gpt-6.2-astra",
            reasoning_effort="high",
            uncommitted=True,
        )
        self.assertIn("--uncommitted", cmd)
        self.assertIn('model="gpt-6.2-astra"', cmd)
        self.assertIsNone(stdin_text)

    def test_jsonl_parser_extracts_thread_id_and_fallback_message(self) -> None:
        sample = "\n".join(
            [
                "non-json-noise",
                json.dumps({"type": "thread.started", "thread_id": "t-123"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": "final answer"},
                    }
                ),
            ]
        )
        sid, msg, errs = parse_jsonl_events(sample)
        self.assertEqual(sid, "t-123")
        self.assertEqual(msg, "final answer")
        self.assertEqual(errs, [])


class RepositoryScanTests(unittest.TestCase):
    def test_ci_scan_detects_all_path_formats_and_symlink_targets(self) -> None:
        workflow_path = SERVER_DIR.parents[3] / ".github/workflows/ci.yml"
        if not workflow_path.is_file():
            self.skipTest("Repository CI workflow is not included in standalone plugin copies")
        workflow = workflow_path.read_text()
        body = workflow.split("python3 -B - <<'PY'\n", 1)[1].rsplit("          PY", 1)[0]
        script = "\n".join(line[10:] for line in body.splitlines())

        # Construct synthetic samples without introducing forbidden paths into the repository.
        samples = {
            "mac.txt": "/" + "Users" + "/example/project",
            "uri.txt": "file:///" + "Users" + "/",
            "linux.txt": "/" + "home" + "/example/project",
            "windows-forward.txt": "C:/" + "Users" + "/example",
            "windows-back.txt": "D:\\" + "Users" + "\\example",
            "brew.txt": "/" + "opt/homebrew/bin/" + "python3",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()
            (checkout / "clean.txt").write_text("Portable configuration")
            clean = subprocess.run(
                [sys.executable, "-B", "-c", script], cwd=checkout,
                text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(clean.returncode, 0, clean.stderr)
            for name, sample in samples.items():
                (checkout / name).write_text(sample)
            # The targets exist outside the scanned tree. Only the link targets
            # themselves should be inspected, not their contents.
            target_dir = root / "Users" / "example" / "directory"
            target_dir.mkdir(parents=True)
            target_file = target_dir / "file.txt"
            target_file.write_text("clean")
            symlink_names = []
            if os.name == "posix":
                (checkout / "directory-link").symlink_to(target_dir, target_is_directory=True)
                (checkout / "file-link").symlink_to(target_file)
                (checkout / "dangling-link").symlink_to(target_dir / "missing")
                symlink_names = ["directory-link", "file-link", "dangling-link"]
            dirty = subprocess.run(
                [sys.executable, "-B", "-c", script], cwd=checkout,
                text=True, capture_output=True, timeout=10,
            )
            self.assertNotEqual(dirty.returncode, 0)
            for name in [*samples, *symlink_names]:
                with self.subTest(name=name):
                    self.assertIn(name, dirty.stderr)
            self.assertNotIn("clean.txt", dirty.stderr)


class MockCodexAndMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        env_patch = patch.dict(os.environ, {"CODEX_COMPANION_SYNC_WAIT_SECONDS": "45", "MOCK_CODEX_DELAY": "0"})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.ws = self.root / "workspace"
        self.ws.mkdir()

        self.mock_bin = self.root / "mock_codex.py"
        self.mock_bin.write_text(
            MOCK_CODEX_SCRIPT.replace("{python_bin}", sys.executable),
            encoding="utf-8",
        )
        self.mock_bin.chmod(self.mock_bin.stat().st_mode | stat.S_IXUSR)

        self.config_path = self.root / "models.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "codex_bin": str(self.mock_bin),
                    "default_timeout_seconds": 30,
                    "discussion_max_rounds": 2,
                    "roles": {
                        "critic": {
                            "label": "Critic",
                            "model": "gpt-6.2-astra",
                            "reasoning_effort": "high",
                            "sandbox": "read-only",
                        },
                        "pragmatist": {
                            "label": "Pragmatist",
                            "model": "gpt-6.2-sol",
                            "reasoning_effort": "medium",
                            "sandbox": "read-only",
                        },
                        "executor": {
                            "label": "Executor",
                            "model": "gpt-6.2-astra",
                            "reasoning_effort": "high",
                            "sandbox": "workspace-write",
                        },
                        "verifier": {
                            "label": "Verifier",
                            "model": "gpt-6.2-astra",
                            "reasoning_effort": "high",
                            "sandbox": "read-only",
                            "test_sandbox": "workspace-write",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_council_runs_in_parallel_and_enforces_readonly(self) -> None:
        old_delay = os.environ.get("MOCK_CODEX_DELAY")
        os.environ["MOCK_CODEX_DELAY"] = "0.35"
        try:
            started = time.monotonic()
            res = run_council(
                topic_prompt="评估一个本地缓存设计方案",
                workspace_dir=str(self.ws),
                config_path=str(self.config_path),
            )
            elapsed = time.monotonic() - started
        finally:
            if old_delay is None:
                os.environ.pop("MOCK_CODEX_DELAY", None)
            else:
                os.environ["MOCK_CODEX_DELAY"] = old_delay

        self.assertTrue(res["ok"])
        critic_payload = json.loads(res["critic"]["response"].removeprefix("MOCK_OK:"))
        prag_payload = json.loads(res["pragmatist"]["response"].removeprefix("MOCK_OK:"))
        # Verify the two executions actually overlapped in wall-clock time (impossible sequentially)
        overlap = min(critic_payload["ended_at"], prag_payload["ended_at"]) - max(
            critic_payload["started_at"], prag_payload["started_at"]
        )
        self.assertGreater(overlap, 0.1, f"Expected parallel overlap, got {overlap:.3f}s (elapsed={elapsed:.2f}s)")
        self.assertEqual(res["critic"]["sandbox"], "read-only")
        self.assertEqual(res["pragmatist"]["sandbox"], "read-only")
        self.assertTrue(res["critic"]["session_id"].startswith("sess-"))
        self.assertTrue(res["pragmatist"]["session_id"].startswith("sess-"))

    def test_executor_and_resume_and_verify_modes(self) -> None:
        exec_res = run_role(
            role="executor",
            prompt="实现 foo()",
            workspace_dir=str(self.ws),
            config_path=str(self.config_path),
        )
        self.assertTrue(exec_res["ok"])
        self.assertEqual(exec_res["sandbox"], "workspace-write")
        self.assertFalse(exec_res["resumed"])

        resume_res = run_role(
            role="executor",
            prompt="修复一个边界测试",
            workspace_dir=str(self.ws),
            session_id=exec_res["session_id"],
            config_path=str(self.config_path),
        )
        self.assertTrue(resume_res["ok"])
        self.assertTrue(resume_res["resumed"])
        self.assertIn('"is_resume": true', resume_res["response"])

        verify_ro = run_verify(
            prompt="请审查实现",
            workspace_dir=str(self.ws),
            mode="review",
            config_path=str(self.config_path),
        )
        self.assertTrue(verify_ro["ok"])
        self.assertEqual(verify_ro["sandbox"], "read-only")

        verify_test = run_verify(
            prompt="请独立运行测试并审查",
            workspace_dir=str(self.ws),
            mode="test_and_review",
            config_path=str(self.config_path),
        )
        self.assertTrue(verify_test["ok"])
        self.assertEqual(verify_test["sandbox"], "workspace-write")

    def test_readonly_resume_requires_same_role_workspace_and_sandbox(self) -> None:
        def invoke(role, session_id=None, workspace=None):
            return run_role(
                role=role, prompt="Review this plan", workspace_dir=str(workspace or self.ws),
                session_id=session_id, config_path=str(self.config_path),
            )

        executor = invoke("executor")
        self.assertTrue(executor["ok"])
        critic = invoke("critic")
        self.assertTrue(critic["ok"])
        other_workspace = self.root / "other-workspace"
        other_workspace.mkdir()
        for role, session_id, workspace in (
            ("critic", executor["session_id"], self.ws),
            ("pragmatist", critic["session_id"], self.ws),
            ("critic", critic["session_id"], other_workspace),
            ("critic", "unknown-session", self.ws),
        ):
            with self.subTest(role=role, session_id=session_id, workspace=workspace):
                result = invoke(role, session_id, workspace)
                self.assertTrue(result["ok"], result)
                self.assertFalse(result["resumed"])
                self.assertNotEqual(result["session_id"], session_id)
                self.assertIn("read-only", result["resume_fallback_reason"])
                payload = json.loads(result["response"].removeprefix("MOCK_OK:"))
                self.assertFalse(payload["is_resume"])
                argv = payload["args"]
                self.assertEqual(argv[argv.index("-s") + 1], "read-only")

        resumed = invoke("critic", critic["session_id"])
        self.assertTrue(resumed["ok"], resumed)
        self.assertTrue(resumed["resumed"])
        self.assertNotIn("resume_fallback_reason", resumed)
        payload = json.loads(resumed["response"].removeprefix("MOCK_OK:"))
        self.assertTrue(payload["is_resume"])
        self.assertNotIn("-s", payload["args"])

    def test_verifier_review_forces_readonly_even_with_writable_config(self) -> None:
        update_role_config("verifier", sandbox="workspace-write", config_path=str(self.config_path))
        for mode, expected in (("review", "read-only"), ("test_and_review", "workspace-write")):
            with self.subTest(mode=mode):
                result = run_verify(
                    prompt="Review the change", workspace_dir=str(self.ws),
                    config_path=str(self.config_path), mode=mode,
                )
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["sandbox"], expected)
                argv = json.loads(result["response"].removeprefix("MOCK_OK:"))["args"]
                self.assertEqual(argv[argv.index("-s") + 1], expected)

    def test_git_review_reports_ignored_prompt_for_each_scope(self) -> None:
        for scope, expected in (
            ({}, ["--uncommitted"]),
            ({"base_branch": "main"}, ["--base", "main"]),
            ({"commit_sha": "abc123"}, ["--commit", "abc123"]),
        ):
            with self.subTest(scope=scope), patch("codex_runner.is_git_repo", return_value=True):
                result = run_verify(
                    prompt="Focus on tricky edge cases", workspace_dir=str(self.ws),
                    config_path=str(self.config_path), mode="git_review", **scope,
                )
                self.assertTrue(result["ok"], result)
                self.assertIs(result["prompt_applied"], False)
                self.assertIn("test_and_review", result["note"])
                payload = json.loads(result["response"])
                self.assertEqual(payload["mock_review_args"][-len(expected):], expected)
                self.assertEqual(payload["stdin"], "")

    def test_adaptive_runner_argv_timeout_and_resume(self) -> None:
        update_role_config("executor", reasoning_effort="adaptive", timeout_seconds="auto",
                           config_path=str(self.config_path))
        with patch("codex_runner.is_git_repo", return_value=False), \
                patch("codex_runner._stream_process", wraps=codex_runner._stream_process) as run:
            for session_id, requested, expected in ((None, 15, 60), ("sess-old", 4000, 3600)):
                with self.subTest(session_id=session_id):
                    result = run_role(
                        role="executor", prompt="实现", workspace_dir=str(self.ws),
                        session_id=session_id, config_path=str(self.config_path),
                        reasoning_effort="xhigh", timeout_seconds=requested,
                    )
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["reasoning_effort"], "xhigh")
                    self.assertEqual(result["timeout_seconds"], expected)
                    self.assertEqual(result["timeout_seconds_mode"], "auto")
                    payload = json.loads(result["response"].removeprefix("MOCK_OK:"))
                    self.assertIn('model_reasoning_effort="xhigh"', payload["args"])
                    self.assertEqual(run.call_args.kwargs["timeout"], expected)

            # Older direct Python callers can still use timeout_override.
            result = run_role(
                role="executor", prompt="实现", workspace_dir=str(self.ws),
                config_path=str(self.config_path), timeout_override=180,
            )
            self.assertEqual(result["timeout_seconds"], 180)
            self.assertEqual(result["reasoning_effort_mode"], "auto_fallback")

    def test_adaptive_verifier_all_modes(self) -> None:
        update_role_config("verifier", reasoning_effort="auto", timeout_seconds="adaptive",
                           config_path=str(self.config_path))
        with patch("codex_runner.is_git_repo", return_value=True), \
                patch("codex_runner._stream_process", wraps=codex_runner._stream_process) as run:
            for mode in ("review", "test_and_review", "git_review"):
                with self.subTest(mode=mode):
                    result = run_verify(
                        prompt="审查", workspace_dir=str(self.ws), mode=mode,
                        config_path=str(self.config_path), reasoning_effort="max", timeout_seconds=700,
                    )
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["reasoning_effort"], "max")
                    self.assertEqual(result["timeout_seconds"], 700)
                    self.assertIn('model_reasoning_effort="max"', run.call_args.args[0])
                    self.assertEqual(run.call_args.kwargs["timeout"], 700)

    def test_runtime_metadata_on_subprocess_failure(self) -> None:
        update_role_config("verifier", reasoning_effort="auto", timeout_seconds="auto",
                           config_path=str(self.config_path))
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired("codex", 60)):
            with patch("codex_runner.is_git_repo", return_value=True), \
                    patch("codex_runner._stream_process", side_effect=failure):
                for mode in ("review", "git_review"):
                    with self.subTest(failure=type(failure).__name__, mode=mode):
                        result = run_verify(
                            prompt="审查", workspace_dir=str(self.ws), mode=mode,
                            config_path=str(self.config_path), reasoning_effort="medium", timeout_seconds=1,
                        )
                        self.assertFalse(result["ok"])
                        self.assertEqual(result["reasoning_effort"], "medium")
                        self.assertEqual(result["timeout_seconds"], 60)
                        self.assertEqual(result["timeout_seconds_mode"], "auto")
                        if mode == "git_review":
                            self.assertIs(result["prompt_applied"], False)
                            self.assertIn("test_and_review", result["note"])

    def test_mcp_stdio_end_to_end_handshake_and_tools(self) -> None:
        mcp_script = SERVER_DIR / "mcp_server.py"
        env = os.environ.copy()
        env["CODEX_COMPANION_CONFIG"] = str(self.config_path)

        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "codex_get_config", "arguments": {"workspace_dir": str(self.ws)}},
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "codex_council_discuss",
                    "arguments": {"topic_prompt": "讨论插件结构", "workspace_dir": str(self.ws)},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "codex_set_role_model",
                    "arguments": {"role": "executor", "model": "gpt-6.2-sol", "reasoning_effort": "xhigh"},
                },
            },
        ]

        stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, "-B", str(mcp_script)],
            input=stdin_payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}")

        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        # 6 requests with id + 1 notification (must NOT produce a response) => 6 responses
        self.assertEqual(len(lines), 6, msg=f"Unexpected stdout lines: {lines}")

        responses = [json.loads(line) for line in lines]
        by_id = {resp["id"]: resp for resp in responses}

        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "codex-companion")
        self.assertEqual(by_id[1]["result"]["serverInfo"]["version"], "0.3.1")
        self.assertEqual(by_id[2]["result"], {})

        tool_names = [t["name"] for t in by_id[3]["result"]["tools"]]
        council_tool = next(t for t in by_id[3]["result"]["tools"] if t["name"] == "codex_council_discuss")
        topic_description = council_tool["inputSchema"]["properties"]["topic_prompt"]["description"]
        for distinction in ("user-confirmed goals/outcomes", "proposed implementation options/inferences",
                            "open initial-scope questions"):
            self.assertIn(distinction, topic_description)
        verify_tool = next(t for t in by_id[3]["result"]["tools"] if t["name"] == "codex_verify")
        self.assertIn("custom prompts are not applied", verify_tool["description"])
        self.assertIn("custom prompts are not applied",
                      verify_tool["inputSchema"]["properties"]["prompt"]["description"])
        self.assertEqual(
            tool_names,
            [
                "codex_council_discuss",
                "codex_ask_role",
                "codex_execute",
                "codex_verify",
                "codex_get_config",
                "codex_set_role_model",
                "codex_job_status",
            ],
        )

        cfg_payload = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertTrue(cfg_payload["ok"])
        self.assertFalse(by_id[4]["result"]["isError"])
        self.assertEqual(cfg_payload["user_config_path"], str(self.config_path.resolve()))
        self.assertEqual(cfg_payload["shipped_config_path"], str(SHIPPED_CONFIG_PATH.resolve()))
        self.assertIn("codex_cli_defaults", cfg_payload)
        self.assertIn("available_codex_models", cfg_payload)

        council_payload = json.loads(by_id[5]["result"]["content"][0]["text"])
        self.assertTrue(council_payload["ok"])
        self.assertTrue(council_payload["critic"]["ok"])
        self.assertTrue(council_payload["pragmatist"]["ok"])

        update_payload = json.loads(by_id[6]["result"]["content"][0]["text"])
        self.assertTrue(update_payload["ok"])
        self.assertEqual(update_payload["updated_role_config"]["model"], "gpt-6.2-sol")

    def test_mcp_stdio_adaptive_settings_and_dispatch(self) -> None:
        env = {**os.environ, "CODEX_COMPANION_CONFIG": str(self.config_path)}
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]

        def call(name, **arguments):
            req_id = len(requests) + 1
            requests.append({
                "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return req_id

        def set_auto(role, alias="auto"):
            return call("codex_set_role_model", role=role, reasoning_effort=alias, timeout_seconds=alias)

        ws = {"workspace_dir": str(self.ws)}
        auto = {"reasoning_effort": "xhigh", "timeout_seconds": 4000}
        critic_update = set_auto("critic", "adaptive")
        council_id = call("codex_council_discuss", topic_prompt="讨论", **ws, **auto)
        ask_id = call("codex_ask_role", role="critic", prompt="追问", **ws,
                      reasoning_effort="low", timeout_seconds=180)
        fallback_id = call("codex_ask_role", role="critic", prompt="追问", **ws)
        executor_update = set_auto("executor")
        execute_id = call("codex_execute", task_prompt="实现", **ws,
                          reasoning_effort="medium", timeout_seconds=1)
        verifier_update = set_auto("verifier")
        verify_id = call("codex_verify", prompt="审查", **ws, **auto)
        invalid_id = call("codex_ask_role", role="critic", prompt="追问", **ws,
                          reasoning_effort="auto")
        invalid_update = call("codex_set_role_model", role="executor", timeout_seconds=True)

        proc = subprocess.run(
            [sys.executable, "-B", str(SERVER_DIR / "mcp_server.py")],
            input="\n".join(json.dumps(r) for r in requests) + "\n",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        results = {r["id"]: r["result"] for r in map(json.loads, proc.stdout.splitlines())}
        self.assertEqual(len(results), len(requests))
        schemas = {t["name"]: t["inputSchema"] for t in results[1]["tools"]}
        for name in ("codex_council_discuss", "codex_ask_role", "codex_execute", "codex_verify"):
            schema = schemas[name]
            self.assertEqual(schema["properties"]["reasoning_effort"]["enum"],
                             ["low", "medium", "high", "xhigh", "max", "ultra"])
            self.assertEqual(schema["properties"]["timeout_seconds"]["type"], "integer")
            self.assertNotIn("reasoning_effort", schema["required"])
            self.assertNotIn("timeout_seconds", schema["required"])
        setter = schemas["codex_set_role_model"]["properties"]
        self.assertIn("auto", setter["reasoning_effort"]["enum"])
        self.assertIn("adaptive", setter["reasoning_effort"]["enum"])
        self.assertIn({"type": "string", "enum": ["auto", "adaptive"]}, setter["timeout_seconds"]["oneOf"])

        def payload(req_id):
            return json.loads(results[req_id]["content"][0]["text"])

        for req_id, alias in ((critic_update, "adaptive"), (executor_update, "auto"), (verifier_update, "auto")):
            self.assertFalse(results[req_id]["isError"])
            updated = payload(req_id)["updated_role_config"]
            self.assertEqual(updated["reasoning_effort"], alias)
            self.assertEqual(updated["timeout_seconds"], alias)

        council = payload(council_id)
        for result, effort, timeout, effort_mode, timeout_mode in (
            (council["critic"], "xhigh", 3600, "auto", "auto"),
            (council["pragmatist"], "medium", 3600, "fixed", "auto"),
            (payload(ask_id), "low", 180, "auto", "auto"),
            (payload(fallback_id), "high", 300, "auto_fallback", "auto_fallback"),
            (payload(execute_id), "medium", 60, "auto", "auto"),
            (payload(verify_id), "xhigh", 3600, "auto", "auto"),
        ):
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["reasoning_effort"], effort)
            self.assertEqual(result["timeout_seconds"], timeout)
            self.assertEqual(result["reasoning_effort_mode"], effort_mode)
            self.assertEqual(result["timeout_seconds_mode"], timeout_mode)
            argv = json.loads(result["response"].removeprefix("MOCK_OK:"))["args"]
            self.assertIn(f'model_reasoning_effort="{effort}"', argv)

        for req_id in (invalid_id, invalid_update):
            self.assertTrue(results[req_id]["isError"])
            self.assertFalse(payload(req_id)["ok"])

    def test_mcp_stdio_async_job_continuation(self) -> None:
        env = {
            **os.environ,
            "CODEX_COMPANION_CONFIG": str(self.config_path),
            "MOCK_CODEX_DELAY": "0.35",
        }
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SERVER_DIR / "mcp_server.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None

        def rpc(req: dict) -> dict:
            proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            self.assertTrue(line, "MCP server closed stdout unexpectedly")
            return json.loads(line)

        try:
            init_resp = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}},
                }
            )
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "codex-companion")

            # 1) Long-running job with wait_seconds=0 immediately hands off a job_id
            start_resp = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_execute",
                        "arguments": {
                            "task_prompt": "模拟耗时任务",
                            "workspace_dir": str(self.ws),
                            "wait_seconds": 0,
                        },
                    },
                }
            )
            self.assertFalse(start_resp["result"]["isError"])
            start_payload = json.loads(start_resp["result"]["content"][0]["text"])
            self.assertEqual(start_payload["status"], "running")
            self.assertTrue(start_payload["ok"])
            job_id = start_payload["job_id"]
            self.assertTrue(job_id.startswith("job-"))
            self.assertIn("call codex_job_status", start_payload["message"])

            # 2) Poll with codex_job_status(wait_seconds=5) and receive final completed result
            poll_resp = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_job_status",
                        "arguments": {"job_id": job_id, "wait_seconds": 5},
                    },
                }
            )
            self.assertFalse(poll_resp["result"]["isError"])
            poll_payload = json.loads(poll_resp["result"]["content"][0]["text"])
            self.assertEqual(poll_payload["status"], "completed")
            self.assertEqual(poll_payload["job_id"], job_id)
            self.assertTrue(poll_payload["ok"])
            self.assertIn("MOCK_OK:", poll_payload["response"])

            # 3) Unknown job_id returns isError=True + not_found
            missing_resp = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_job_status",
                        "arguments": {"job_id": "job-missing", "wait_seconds": 0},
                    },
                }
            )
            self.assertTrue(missing_resp["result"]["isError"])
            missing_payload = json.loads(missing_resp["result"]["content"][0]["text"])
            self.assertEqual(missing_payload["status"], "not_found")

            # 4) Fast job finishing within wait_seconds completes in a single round trip
            fast_resp = rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_ask_role",
                        "arguments": {
                            "role": "critic",
                            "prompt": "快速校验",
                            "workspace_dir": str(self.ws),
                            "wait_seconds": 5,
                        },
                    },
                }
            )
            self.assertFalse(fast_resp["result"]["isError"])
            fast_payload = json.loads(fast_resp["result"]["content"][0]["text"])
            self.assertEqual(fast_payload["status"], "completed")
            self.assertTrue(fast_payload["ok"])
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
            self.assertEqual(proc.returncode, 0)


    def _install_stream_mock(self, mode):
        self.mock_bin.write_text(STREAM_CODEX_SCRIPT.replace("{python_bin}", sys.executable))
        self.gate = self.root / "gate"
        env = {
            "STREAM_MODE": mode,
            "STREAM_GATE": str(self.gate),
            "STREAM_PID": str(self.root / "pid"),
            "CODEX_COMPANION_CONFIG": str(self.config_path),
        }
        return env

    @contextmanager
    def _stream_mcp(self, mode):
        env = self._install_stream_mock(mode)
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SERVER_DIR / "mcp_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env={**os.environ, **env},
        )
        responses = queue.Queue()

        def read_responses():
            for line in proc.stdout:
                responses.put(line)

        reader = threading.Thread(target=read_responses, daemon=True)
        reader.start()
        req_id = 0

        def call(name, **arguments):
            nonlocal req_id
            req_id += 1
            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }) + "\n")
            proc.stdin.flush()
            response = json.loads(responses.get(timeout=10))
            self.assertEqual(response["id"], req_id)
            return json.loads(response["result"]["content"][0]["text"])

        try:
            yield call
        finally:
            self.gate.touch()
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(timeout=2)
            proc.stdout.close()
            errors = proc.stderr.read()
            proc.stderr.close()
            self.assertEqual(proc.returncode, 0, errors)
            self.assertEqual(errors, "")

    def _wait_for_progress(self, call, job_id, predicate):
        deadline = time.monotonic() + 5
        last = None
        while time.monotonic() < deadline:
            last = call("codex_job_status", job_id=job_id, wait_seconds=0)
            self.assertEqual(last["status"], "running", last)
            if predicate(last["progress"]):
                return last["progress"]
            time.sleep(0.02)
        self.fail(f"Expected progress not observed: {last}")

    def test_mcp_running_command_progress_and_final_file_priority(self):
        with self._stream_mcp("gate") as call:
            started = call("codex_execute", task_prompt="implement", workspace_dir=str(self.ws), wait_seconds=0)
            self.assertEqual(started["status"], "running")
            self.assertIn("executor", started["progress"]["roles"])
            self.assertIn("primary language", started["message"])
            job_id = started["job_id"]
            progress = self._wait_for_progress(call, job_id, lambda p:
                p["roles"]["executor"]["phase"] == "running_command")
            role = progress["roles"]["executor"]
            self.assertGreaterEqual(progress["seq"], started["progress"]["seq"])
            self.assertGreater(progress["seq"], 0)
            self.assertEqual(role["state"], "running")
            self.assertEqual(role["current_activity"], "run: pytest --token=[REDACTED]")
            self.assertEqual(role["latest_agent_note"], "Checking tests. token=[REDACTED]")
            self.assertEqual(role["files_changed"], [str(Path("server") / "test.py")])
            self.assertEqual(role["files_changed_count"], 1)
            self.assertIsNotNone(role["last_activity_seconds_ago"])
            self.assertIsNotNone(role["last_output_seconds_ago"])
            self.assertNotIn("DEMO_PRIVATE_VALUE", json.dumps(progress))
            self.gate.touch()
            final = call("codex_job_status", job_id=job_id, wait_seconds=5)
            self.assertEqual(final["status"], "completed")
            self.assertTrue(final["ok"], final)
            self.assertEqual(final["session_id"], "stream-session")
            self.assertEqual(final["response"], "file result")

    def test_silent_subprocess_hard_timeout_and_reap(self):
        env = self._install_stream_mock("silent")
        for role, mode in (("executor", None), ("verifier", "git_review")):
            with self.subTest(role=role), patch.dict(os.environ, env), \
                    patch("codex_runner.is_git_repo", return_value=True):
                update_role_config(role, timeout_seconds=1, config_path=str(self.config_path))
                tracker = JobProgressTracker([role])
                started = time.monotonic()
                kwargs = dict(prompt="Z" * 500000, workspace_dir=str(self.ws),
                              config_path=str(self.config_path), progress_tracker=tracker)
                result = run_role(role=role, **kwargs) if mode is None else run_verify(mode=mode, **kwargs)
                elapsed = time.monotonic() - started
                self.assertFalse(result["ok"], result)
                self.assertIn("timed out after 1s", result["error"])
                self.assertGreaterEqual(elapsed, 0.9)
                self.assertLess(elapsed, 4.0)
                state = tracker.snapshot()["roles"][role]
                self.assertEqual(state["state"], "timed_out")
                self.assertIsNone(state["last_output_seconds_ago"])
                if os.name == "posix":
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int((self.root / "pid").read_text()), 0)

    def test_large_stderr_oversized_jsonl_and_large_prompt(self):
        env = self._install_stream_mock("stress")
        tracker = JobProgressTracker(["executor"])
        with patch.dict(os.environ, env):
            result = run_role(
                role="executor", prompt="P" * (2 * 1024 * 1024),
                workspace_dir=str(self.ws), config_path=str(self.config_path),
                progress_tracker=tracker,
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["session_id"], "stream-session")
        self.assertEqual(result["response"], "fallback result")
        progress = tracker.snapshot()
        role = progress["roles"]["executor"]
        self.assertEqual(role["state"], "completed")
        self.assertEqual(role["commands_completed"], 1)
        self.assertLessEqual(len(role["recent_milestones"]), 4)
        self.assertLess(len(json.dumps(progress)), 2000)
        self.assertEqual(role["latest_agent_note"], "fallback result")
        for private in ("private stderr", "private stdout", "private patch"):
            self.assertNotIn(private, json.dumps(progress))

    def test_reconnecting_is_nonterminal_and_final_success(self):
        with self._stream_mcp("reconnect") as call:
            start = call("codex_ask_role", role="critic", prompt="review", workspace_dir=str(self.ws), wait_seconds=0)
            job_id = start["job_id"]
            progress = self._wait_for_progress(call, job_id, lambda p:
                p["roles"]["critic"]["phase"] == "reconnecting")
            role = progress["roles"]["critic"]
            self.assertEqual(role["state"], "running")
            self.assertGreaterEqual(role["reconnect_count"], 1)
            self.assertEqual(role["current_activity"], "Reconnecting... 2/5")
            self.gate.touch()
            final = call("codex_job_status", job_id=job_id, wait_seconds=5)
            self.assertEqual(final["status"], "completed")
            self.assertTrue(final["ok"], final)

    def test_turn_completed_is_nonterminal_until_process_exit(self):
        with self._stream_mcp("turn") as call:
            start = call("codex_ask_role", role="critic", prompt="review", workspace_dir=str(self.ws), wait_seconds=0)
            job_id = start["job_id"]
            progress = self._wait_for_progress(call, job_id, lambda p:
                any(m["kind"] == "turn_completed" for m in p["roles"]["critic"]["recent_milestones"]))
            self.assertEqual(progress["roles"]["critic"]["state"], "running")
            self.gate.touch()
            self.assertTrue(call("codex_job_status", job_id=job_id, wait_seconds=5)["ok"])

    def test_council_role_completes_independently_in_live_snapshot(self):
        with self._stream_mcp("council") as call:
            start = call("codex_council_discuss", topic_prompt="review", workspace_dir=str(self.ws), wait_seconds=0)
            job_id = start["job_id"]
            self.assertEqual(set(start["progress"]["roles"]), {"critic", "pragmatist"})
            progress = self._wait_for_progress(call, job_id, lambda p:
                p["roles"]["pragmatist"]["state"] == "completed" and
                p["roles"]["critic"]["phase"] == "running_command")
            self.assertEqual(progress["roles"]["critic"]["state"], "running")
            self.assertEqual(progress["roles"]["pragmatist"]["commands_completed"], 1)
            self.gate.touch()
            final = call("codex_job_status", job_id=job_id, wait_seconds=5)
            self.assertTrue(final["critic"]["ok"])
            self.assertTrue(final["pragmatist"]["ok"])

    def test_command_summary_redaction_and_snapshot_isolation(self):
        tracker = JobProgressTracker(["executor"])
        tracker.running("executor")
        commands = [
            "pytest --token DEMO_PRIVATE_VALUE",
            "/bin/zsh -lc 'curl -H \"Authorization: Bearer DEMO_BEARER_VALUE\" --data " + "L" * 10000 + "'",
            "/tmp/DEMO_UNKNOWN_EXECUTABLE --password DEMO_PASSWORD",
        ]
        serialized = []
        for command in commands * 4:
            for event_type in ("item.started", "item.completed"):
                tracker.event("executor", {"type": event_type, "item": {
                    "type": "command_execution", "command": command, "exit_code": 0,
                    "aggregated_output": "DEMO_OUTPUT",
                }})
                serialized.append(json.dumps(tracker.snapshot()))
        self.assertIn("run: pytest", serialized[0])
        self.assertIn("run: curl", serialized[2])
        tracker.event("executor", {"type": "item.started", "item": {
            "type": "command_execution", "command": "/bin/zsh -lc 'pytest'",
        }})
        self.assertEqual(tracker.snapshot()["roles"]["executor"]["current_activity"], "run: pytest")
        for snapshot in serialized:
            for secret in ("DEMO_PRIVATE_VALUE", "DEMO_BEARER_VALUE", "DEMO_UNKNOWN_EXECUTABLE",
                           "DEMO_PASSWORD", "DEMO_OUTPUT", "Authorization", "L" * 80):
                self.assertNotIn(secret, snapshot)
        snapshot = tracker.snapshot()
        role = snapshot["roles"]["executor"]
        self.assertEqual(role["commands_completed"], 12)
        self.assertEqual(len(role["recent_milestones"]), 4)
        self.assertTrue(all(len(m["summary"]) <= 108 for m in role["recent_milestones"]))
        role["recent_milestones"][0]["summary"] = "altered"
        self.assertNotIn("altered", json.dumps(tracker.snapshot()))

    def test_git_review_streaming_full_stdout_and_stderr_fallback(self):
        for mode in ("review_stdout", "review_stderr"):
            with self.subTest(mode=mode):
                env = self._install_stream_mock(mode)
                self.gate.unlink(missing_ok=True)
                tracker = JobProgressTracker(["verifier"])
                with patch.dict(os.environ, env), patch("codex_runner.is_git_repo", return_value=True), \
                        ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(run_verify, prompt="review", workspace_dir=str(self.ws),
                                         mode="git_review", config_path=str(self.config_path),
                                         progress_tracker=tracker)
                    try:
                        deadline = time.monotonic() + 5
                        while tracker.snapshot()["roles"]["verifier"]["last_output_seconds_ago"] is None:
                            if time.monotonic() > deadline:
                                self.fail("Git review did not stream output")
                            time.sleep(0.02)
                        self.assertFalse(future.done())
                        self.assertEqual(tracker.snapshot()["roles"]["verifier"]["state"], "running")
                    finally:
                        self.gate.touch()
                    result = future.result(timeout=5)
                self.assertTrue(result["ok"])
                self.assertEqual(result["response"], "review starting\n" + "R" * (2 * 1024 * 1024))
                self.assertEqual(tracker.snapshot()["roles"]["verifier"]["state"], "completed")

    @unittest.skipUnless(os.name == "posix", "POSIX pipe and FD checks")
    def test_child_exit_with_inherited_pipes_does_not_wait_for_eof_or_leak(self):
        env = self._install_stream_mock("orphan_pipe")
        original_popen = subprocess.Popen
        spawned = []
        descriptors = []
        threads_before = threading.active_count()
        fd_dir = Path("/dev/fd")
        fd_count = len(list(fd_dir.iterdir())) if fd_dir.is_dir() else None

        def record_popen(*args, **kwargs):
            proc = original_popen(*args, **kwargs)
            spawned.append(proc)
            descriptors.extend(pipe.fileno() for pipe in (proc.stdin, proc.stdout, proc.stderr))
            return proc

        for _ in range(2):
            self.gate.unlink(missing_ok=True)
            self.gate.with_suffix(".done").unlink(missing_ok=True)
            tracker = JobProgressTracker(["critic"])
            try:
                with patch.dict(os.environ, env), patch("codex_runner.is_git_repo", return_value=False), \
                        patch("codex_runner.subprocess.Popen", side_effect=record_popen):
                    started = time.monotonic()
                    result = run_role(
                        role="critic", prompt="P" * (2 * 1024 * 1024), workspace_dir=str(self.ws),
                        config_path=str(self.config_path), progress_tracker=tracker,
                    )
                self.assertLess(time.monotonic() - started, 5)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["response"], "file result")
                self.assertEqual(tracker.snapshot()["roles"]["critic"]["state"], "completed")
                self.assertFalse(self.gate.with_suffix(".done").exists(), "Descendant exited prematurely")
                for proc in spawned:
                    self.assertTrue(all(pipe.closed for pipe in (proc.stdin, proc.stdout, proc.stderr)))
                    self.assertIsNotNone(proc.poll())
                for fd in descriptors:
                    with self.assertRaises(OSError):
                        os.fstat(fd)
                self.assertEqual(threading.active_count(), threads_before)
                if fd_count is not None:
                    self.assertEqual(len(list(fd_dir.iterdir())), fd_count)
                self.assertFalse(codex_runner._ACTIVE_PROCESSES)
            finally:
                self.gate.touch()
                deadline = time.monotonic() + 2
                while not self.gate.with_suffix(".done").exists():
                    if time.monotonic() > deadline:
                        self.fail("Inherited-pipe descendant did not exit after gate release")
                    time.sleep(0.01)

    def test_oversized_final_message_cannot_reuse_old_fallback(self):
        for mode, expected in (("oversized_final", None),
                               ("oversized_final_file", "authoritative file result"),
                               ("oversized_then_new", "new fallback result")):
            with self.subTest(mode=mode), patch.dict(os.environ, self._install_stream_mock(mode)):
                result = run_role(role="critic", prompt="review", workspace_dir=str(self.ws),
                                  config_path=str(self.config_path))
                if expected is None:
                    self.assertFalse(result["ok"], result)
                    self.assertEqual(result["exit_code"], 0)
                    self.assertIn("JSONL fallback line buffer limit", result["error"])
                    self.assertIn("-o message file is empty", result["error"])
                    self.assertEqual(result["response"], "")
                else:
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["response"], expected)

    def test_oversized_command_completion_updates_live_progress(self):
        for mode, summary in (("oversized_command", "ok: pytest --token=[REDACTED]"),
                              ("oversized_command_no_code", "done: pytest --token=[REDACTED]")):
            with self.subTest(mode=mode):
                (self.root / "gate").unlink(missing_ok=True)
                with self._stream_mcp(mode) as call:
                    start = call("codex_ask_role", role="critic", prompt="review",
                                 workspace_dir=str(self.ws), wait_seconds=0)
                    job_id = start["job_id"]
                    progress = self._wait_for_progress(call, job_id,
                        lambda p: p["roles"]["critic"]["commands_completed"] == 1)
                    role = progress["roles"]["critic"]
                    self.assertEqual(role["state"], "running")
                    self.assertEqual(role["phase"], "working")
                    self.assertEqual(role["current_activity"], summary)
                    command_milestones = [m for m in role["recent_milestones"] if m["kind"].startswith("command_")]
                    self.assertEqual(len(command_milestones), 1)
                    self.assertEqual(command_milestones[0]["kind"], "command_completed")
                    snapshot_text = json.dumps(progress)
                    self.assertNotIn("SECRET_PAYLOAD", snapshot_text)
                    self.assertNotIn("DEMO_PRIVATE_VALUE", snapshot_text)
                    self.gate.touch()
                    final = call("codex_job_status", job_id=job_id, wait_seconds=5)
                    self.assertTrue(final["ok"], final)
                    self.assertEqual(final["response"], "fallback after command")

    @unittest.skipUnless(os.name == "posix", "POSIX process group shutdown")
    def test_mcp_eof_terminates_active_process_group(self):
        env = self._install_stream_mock("shutdown")
        env["TMPDIR"] = str(self.root)
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SERVER_DIR / "mcp_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env={**os.environ, **env},
        )
        responses = queue.Queue()
        reader = threading.Thread(target=lambda: responses.put(proc.stdout.readline()), daemon=True)
        reader.start()
        pid = None
        shutdown_ok = False
        try:
            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "codex_execute", "arguments": {
                    "task_prompt": "implement", "workspace_dir": str(self.ws), "wait_seconds": 0,
                }},
            }) + "\n")
            proc.stdin.flush()
            payload = json.loads(json.loads(responses.get(timeout=5))["result"]["content"][0]["text"])
            self.assertEqual(payload["status"], "running")
            pid_file = self.root / "pid"
            deadline = time.monotonic() + 5
            while not (pid_file.exists() and pid_file.read_text().strip()
                       and self.gate.with_suffix(".child-ready").exists()):
                if time.monotonic() > deadline:
                    self.fail("CLI or its descendant failed to start")
                time.sleep(0.01)
            pid = int(pid_file.read_text())
            os.kill(pid, 0)
            proc.stdin.close()
            proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0, proc.stderr.read())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
            self.gate.touch()
            time.sleep(0.25)
            self.assertFalse(self.gate.with_suffix(".parent-wrote").exists())
            self.assertFalse(self.gate.with_suffix(".descendant-wrote").exists())
            self.assertEqual(list(self.root.glob("codex-*.md")), [])
            shutdown_ok = True
        finally:
            if not proc.stdin.closed:
                proc.stdin.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            # Ensure no mock CLI remains if an assertion detects a regression.
            if pid is None and (self.root / "pid").exists():
                pid = int((self.root / "pid").read_text())
            if pid is not None and not shutdown_ok:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            reader.join(timeout=2)
            proc.stdout.close()
            proc.stderr.close()

    @unittest.skipUnless(os.name == "posix", "POSIX selector initialization")
    def test_selector_initialization_failure_reaps_process_and_closes_pipes(self):
        env = self._install_stream_mock("silent")
        tracker = JobProgressTracker(["critic"])
        original_popen = subprocess.Popen
        spawned = []

        def record_popen(*args, **kwargs):
            proc = original_popen(*args, **kwargs)
            spawned.append(proc)
            return proc

        selector = codex_runner.selectors.DefaultSelector()
        original_register = selector.register
        def fail_after_first_registration(*args, **kwargs):
            if selector.get_map():
                raise RuntimeError("registration failed")
            return original_register(*args, **kwargs)

        with patch.dict(os.environ, env), patch("codex_runner.is_git_repo", return_value=False), \
                patch("codex_runner.subprocess.Popen", side_effect=record_popen), \
                patch("codex_runner.selectors.DefaultSelector", return_value=selector), \
                patch.object(selector, "register", side_effect=fail_after_first_registration):
            with self.assertRaisesRegex(RuntimeError, "registration failed"):
                run_role(role="critic", prompt="review", workspace_dir=str(self.ws),
                         config_path=str(self.config_path), progress_tracker=tracker)
        self.assertIsNone(selector.get_map())
        self.assertEqual(len(spawned), 1)
        child = spawned[0]
        self.assertIsNotNone(child.poll())
        with self.assertRaises(ProcessLookupError):
            os.kill(child.pid, 0)
        self.assertTrue(all(pipe.closed for pipe in (child.stdin, child.stdout, child.stderr)))
        self.assertFalse(codex_runner._ACTIVE_PROCESSES)
        self.assertFalse(codex_runner._ACTIVE_MESSAGE_FILES)
        self.assertEqual(tracker.snapshot()["roles"]["critic"]["state"], "failed")

    def test_council_exception_marks_role_failed_while_other_is_running(self):
        env = self._install_stream_mock("council")
        tracker = JobProgressTracker(["critic", "pragmatist"])
        original_get_role_config = codex_runner.get_role_config

        def get_role_config_or_fail(role, **kwargs):
            if role == "pragmatist":
                raise ValueError("mock role configuration error")
            return original_get_role_config(role, **kwargs)

        with patch.dict(os.environ, env), \
                patch("codex_runner.get_role_config", side_effect=get_role_config_or_fail), \
                ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_council, topic_prompt="review", workspace_dir=str(self.ws),
                                 config_path=str(self.config_path), progress_tracker=tracker)
            try:
                deadline = time.monotonic() + 5
                while True:
                    roles = tracker.snapshot()["roles"]
                    if (roles["pragmatist"]["state"] == "failed" and
                            roles["critic"]["phase"] == "running_command"):
                        break
                    if time.monotonic() > deadline:
                        self.fail(f"Expected independently failed role: {roles}")
                    time.sleep(0.02)
                self.assertFalse(future.done())
            finally:
                self.gate.touch()
            result = future.result(timeout=5)
        self.assertTrue(result["ok"])
        self.assertEqual(result["critic"]["response"], "file result")
        self.assertEqual(result["pragmatist"], {"ok": False, "role": "pragmatist",
                                               "error": "mock role configuration error"})

    def test_council_critic_exception_preserves_pragmatist_success(self):
        env = self._install_stream_mock("council")
        tracker = JobProgressTracker(["critic", "pragmatist"])
        original = codex_runner.get_role_config

        def get_role_config_or_fail(role, **kwargs):
            if role == "critic":
                raise ValueError("critic configuration error")
            return original(role, **kwargs)

        with patch.dict(os.environ, env), patch("codex_runner.get_role_config", side_effect=get_role_config_or_fail):
            result = run_council(topic_prompt="review", workspace_dir=str(self.ws),
                                 config_path=str(self.config_path), progress_tracker=tracker)
        self.assertTrue(result["ok"])
        self.assertEqual(result["pragmatist"]["response"], "file result")
        self.assertTrue(result["pragmatist"]["ok"])
        self.assertEqual(result["critic"], {"ok": False, "role": "critic", "error": "critic configuration error"})
        self.assertEqual(tracker.snapshot()["roles"]["critic"]["state"], "failed")
        self.assertEqual(tracker.snapshot()["roles"]["pragmatist"]["state"], "completed")

    def test_git_status_preserves_first_column(self):
        with patch("codex_runner.is_git_repo", return_value=True), \
                patch("codex_runner.subprocess.run", return_value=subprocess.CompletedProcess(
                    ["git", "status", "--short"], 0, " M a\n", "")):
            self.assertEqual(codex_runner.get_git_status_summary(self.ws), " M a")

    def test_temporary_directory_error_is_not_reconnect(self):
        tracker = JobProgressTracker(["executor"])
        tracker.running("executor")
        tracker.event("executor", {"type": "error",
            "message": "Could not create a temporary directory: permission denied"})
        role = tracker.snapshot()["roles"]["executor"]
        self.assertEqual(role["reconnect_count"], 0)
        self.assertEqual(role["phase"], "working")
        self.assertEqual(role["current_activity"], "Codex reported an error")
        self.assertEqual(role["recent_milestones"][-1]["kind"], "error")
        for message in ("Connection reset by peer", "Retrying network request", "Reconnecting... 2/5"):
            tracker.event("executor", {"type": "error", "message": message})
        self.assertEqual(tracker.snapshot()["roles"]["executor"]["reconnect_count"], 3)

    def test_default_sync_wait_and_override(self):
        from mcp_server import _resolve_wait_seconds
        with patch.dict(os.environ, {"CODEX_COMPANION_SYNC_WAIT_SECONDS": ""}):
            self.assertEqual(_resolve_wait_seconds(None), 45)
        with patch.dict(os.environ, {"CODEX_COMPANION_SYNC_WAIT_SECONDS": "7"}):
            self.assertEqual(_resolve_wait_seconds(None), 7)
            self.assertEqual(_resolve_wait_seconds(0), 0)
            self.assertEqual(_resolve_wait_seconds(999), 150)


if __name__ == "__main__":
    unittest.main()
