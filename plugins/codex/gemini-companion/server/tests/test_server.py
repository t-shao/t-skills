"""Unit and real stdio integration tests using a local mock agy executable."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

SERVER = Path(__file__).resolve().parent.parent
PLUGIN = SERVER.parent
ROOT = PLUGIN.parents[2]
sys.path.insert(0, str(SERVER))

import agy_runner as runner
import config_loader as config
import mcp_server as mcp
from job_progress import JobProgressTracker

MOCK_AGY = r'''
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

args = sys.argv[1:]
mode = os.environ.get("MOCK_MODE", "")
counter = os.environ.get("MOCK_COUNTER")
if args in (["--version"], ["models"]):
    if counter:
        with open(counter, "a") as f:
            f.write(args[0] + "\n")
    if args == ["--version"]:
        print("agy 1.5.25")
    elif mode == "auth":
        print("Please sign in to Antigravity.")
    elif mode == "invalid_models":
        print("No models available")
    else:
        print("\x1b[2K\r⠋ Loading models...\r\x1b[0m"
              "gemini-4-neon-high      Gemini 4 Neon (High)\n"
              "gemini-4-neon-low       Gemini 4 Neon (Low)")
    sys.exit(0)

if mode == "auth_early":
    print("Please sign in before continuing.")
    sys.exit(0)

data = sys.stdin.buffer.read()
event = json.loads(data)
assert event["event"] == "user" and data.count(b"\n") == 1
prompt = event["message"]["content"]
sid = args[args.index("--conversation") + 1] if "--conversation" in args else "session-" + str(os.getpid())

def emit(kind, **fields):
    print(json.dumps({"event": kind, **fields}, ensure_ascii=False), flush=True)

emit("init", conversation_id=sid, init={"cwd": os.getcwd(), "tools": ["read_file"]})
emit("step_update", step_update={"step_index": 1, "state": "ACTIVE", "step_type": "tool",
    "tool_name": "read_file", "tool_info": {"parameters": {"path": "PRIVATE_PATH", "data": "PRIVATE_CONTENT"}}})
emit("step_update", step_update={"step_index": 2, "state": "ERROR", "step_type": "tool",
    "tool_name": "write_file", "tool_info": {"error": {"type": "TOOL_ERROR", "message": "Permission denied PRIVATE_PATH"}}})
emit("step_update", step_update={"step_index": 3, "state": "ACTIVE", "step_type": "agent_response",
    "text_delta": "PRIVATE_PROSE"})
if mode == "auth":
    print("Please sign in to Antigravity.", file=sys.stderr)
    sys.exit(0)
if mode in ("spawn", "inherited_pipe", "detached_pipe", "detached_timeout"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             start_new_session=mode.startswith("detached"))
    Path(os.environ["MOCK_CHILD"]).write_text(str(child.pid))
if mode in ("hold", "spawn", "detached_timeout"):
    gate = Path(os.environ["MOCK_GATE"])
    until = time.monotonic() + 30
    while not gate.exists() and time.monotonic() < until:
        time.sleep(.02)
if mode == "oversized":
    print("x" * (5 * 1024 * 1024), flush=True)
if mode == "oversized_final":
    emit("result", result={"status": "SUCCESS", "response": "x" * (5 * 1024 * 1024)})
    sys.exit(0)
response = json.dumps({"args": args, "cwd": os.getcwd(), "prompt_suffix": prompt[-100:],
    "prompt_length": len(prompt), "digest": hashlib.sha256(prompt.encode()).hexdigest()})
emit("result", result={"conversation_id": sid, "status": "FAILURE" if mode == "failure" else "SUCCESS",
    "response": response, "error": {"message": "model failed"} if mode == "error_field" else None,
    "denied_actions": ["write_file"], "num_turns": 1, "usage": {"tokens": 5}})
if mode == "exit_failure":
    sys.exit(4)
'''


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.user = self.root / "user.json"
        self.gate = self.root / "gate"
        self.child = self.root / "child"
        self.counter = self.root / "counter"
        self.agy = self.root / "agy"
        self.agy.write_text("#!" + sys.executable + "\n" + MOCK_AGY, encoding="utf-8")
        self.agy.chmod(0o755)
        write_json(self.user, {"agy_bin": str(self.agy)})
        self.env = patch.dict(os.environ, {"GEMINI_COMPANION_CONFIG": str(self.user),
            "MOCK_COUNTER": str(self.counter), "MOCK_MODE": "", "MOCK_GATE": str(self.gate),
            "MOCK_CHILD": str(self.child), "GEMINI_COMPANION_SYNC_WAIT_SECONDS": "35"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.gate.touch)
        with runner._SESSION_LOCK:
            runner._SESSIONS.clear()
            runner._BUSY_SESSIONS.clear()
        with runner._CACHE_LOCK:
            runner._MODEL_CACHE.clear()
            runner._VERSION_CACHE.clear()

    def role(self, role="communicator", prompt="Explain this.", **kwargs):
        return runner.run_role(role=role, prompt=prompt, workspace_dir=str(self.workspace), **kwargs)


class ConfigTests(Fixture):
    def test_four_layers_and_hot_reload(self):
        shipped = self.root / "shipped.json"
        write_json(shipped, {"roles": {"writer": {"model": "shipped", "reasoning_effort": "auto"}}})
        write_json(self.user, {"agy_bin": str(self.agy), "roles": {"writer": {"model": "user", "timeout_seconds": 123}}})
        ws = self.workspace / ".gemini-companion.json"
        write_json(ws, {"roles": {"writer": {"model": "workspace"}}})
        cfg = config.load_config(str(self.workspace), shipped_config_path=shipped)
        self.assertEqual(cfg["roles"]["writer"]["model"], "workspace")
        self.assertEqual(cfg["roles"]["writer"]["timeout_seconds"], 123)
        self.assertEqual(cfg["roles"]["writer"]["reasoning_effort"], "auto")
        self.assertEqual(cfg["roles"]["reviewer"]["timeout_seconds"], 360)
        self.assertEqual(cfg["_meta"]["loaded_sources"], list(map(str, (shipped, self.user, ws))))
        ws.unlink()
        self.assertEqual(config.load_config(str(self.workspace), shipped_config_path=shipped)["roles"]["writer"]["model"], "user")

    def test_config_paths(self):
        self.assertEqual(config.get_user_config_path(), self.user)
        self.assertEqual(config.get_user_config_path(str(self.root / "explicit")), self.root / "explicit")
        with patch.dict(os.environ, {"GEMINI_COMPANION_CONFIG": "", "PLUGIN_DATA": str(self.root)}):
            self.assertEqual(config.get_user_config_path(), self.root / "models.json")
        with patch.dict(os.environ, {"GEMINI_COMPANION_CONFIG": "", "PLUGIN_DATA": ""}):
            self.assertEqual(config.get_user_config_path(), (Path.home() / ".config/gemini-companion/models.json").resolve())

    def test_workspace_whitelist(self):
        ws = self.workspace / ".gemini-companion.json"
        write_json(ws, {"roles": {role: {"model": "gemini-test", "reasoning_effort": "xhigh",
                   "timeout_seconds": "adaptive"} for role in config.VALID_ROLES}})
        for role in config.load_config(str(self.workspace))["roles"].values():
            self.assertEqual(role["sandbox"], "read-only")
            self.assertEqual(role["model"], "gemini-test")
        for layer in ({"agy_bin": "other"}, {"default_timeout_seconds": 1}, {"permissions": {}},
                      {"roles": {"unknown": {}}}, {"roles": []}, {"roles": {"writer": []}},
                      *({"roles": {"writer": {key: value}}} for key, value in (
                          ("system_prompt", "override"), ("sandbox", "write"), ("permissions", {}),
                          ("model", ""), ("model", "--settings"), ("reasoning_effort", "ultra"),
                          ("timeout_seconds", True), ("timeout_seconds", 0), ("unknown", 1)))):
            with self.subTest(layer=layer):
                write_json(ws, layer)
                with self.assertRaises(ValueError):
                    config.load_config(str(self.workspace))

    def test_atomic_delta_and_removal(self):
        config.update_role_config("writer", model="gemini-test", system_prompt="Custom")
        config.update_role_config("writer", timeout_seconds=123)
        config.update_role_config("writer", system_prompt="")
        raw = json.loads(self.user.read_text())
        self.assertEqual(raw, {"agy_bin": str(self.agy), "roles": {"writer": {"model": "gemini-test", "timeout_seconds": 123}}})
        with self.assertRaises(ValueError):
            config.update_role_config("writer", config_path=str(config.SHIPPED_CONFIG_PATH), model="x")
        self.assertEqual(list(self.root.glob(".models.*.tmp")), [])

    def test_concurrent_atomic_writes(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(config.update_role_config, role, **field)
                       for role in config.VALID_ROLES for field in ({"model": "gemini-test"}, {"timeout_seconds": 77})]
            for f in futures:
                f.result()
        raw = json.loads(self.user.read_text())
        for role in config.VALID_ROLES:
            self.assertEqual(raw["roles"][role], {"model": "gemini-test", "timeout_seconds": 77})

    def test_adaptive_runtime(self):
        for role, effort, timeout in (("communicator", "medium", 180), ("writer", "high", 450), ("reviewer", "high", 360)):
            cfg = config.get_role_config(role)
            fallback = config.resolve_role_runtime(role, cfg)
            self.assertEqual((fallback["reasoning_effort"], fallback["timeout_seconds"]), (effort, timeout))
            self.assertEqual(fallback["timeout_seconds_mode"], "auto_fallback")
            adaptive = config.resolve_role_runtime(role, cfg, "max", 700)
            self.assertEqual((adaptive["reasoning_effort"], adaptive["timeout_seconds"]), ("max", 700))
        config.update_role_config("writer", reasoning_effort="low")
        fixed = config.resolve_role_runtime("writer", config.get_role_config("writer"), "high", 900)
        self.assertEqual((fixed["reasoning_effort"], fixed["timeout_seconds"]), ("low", 900))
        self.assertEqual(fixed["reasoning_effort_mode"], "fixed")

    def test_workspace_hook_setting_is_trusted_user_only(self):
        self.assertFalse(config.load_config()["allow_workspace_hooks"])
        for invalid in (1, "true", None):
            write_json(self.user, {"allow_workspace_hooks": invalid})
            with self.assertRaisesRegex(ValueError, "boolean"):
                config.load_config()
        write_json(self.user, {"allow_workspace_hooks": True})
        self.assertTrue(config.get_role_config("writer")["allow_workspace_hooks"])
        override = self.workspace / ".gemini-companion.json"
        for setting in (True, False):
            write_json(override, {"allow_workspace_hooks": setting})
            with self.assertRaisesRegex(ValueError, "allow_workspace_hooks"):
                config.load_config(str(self.workspace))
        override.unlink()
        shipped = self.root / "shipped.json"
        write_json(shipped, {"allow_workspace_hooks": True})
        with self.assertRaisesRegex(ValueError, "trusted user"):
            config.load_config(shipped_config_path=shipped)

    def test_global_timeout_precedence(self):
        def runtime(role, requested=None):
            return config.resolve_role_runtime(role, config.get_role_config(role, str(self.workspace)),
                                               timeout_seconds=requested)
        self.assertEqual(runtime("communicator")["timeout_seconds"], 180)
        write_json(self.user, {"agy_bin": str(self.agy), "default_timeout_seconds": 777})
        for role in config.VALID_ROLES:
            self.assertEqual(runtime(role)["timeout_seconds"], 777)
            self.assertEqual(runtime(role, 120)["timeout_seconds"], 120)
        config.update_role_config("writer", timeout_seconds=222)
        self.assertEqual(runtime("writer", 120)["timeout_seconds"], 222)
        config.update_role_config("writer", timeout_seconds="default")
        self.assertEqual(runtime("writer", 120)["timeout_seconds"], 777)
        self.assertEqual(runtime("writer")["timeout_seconds_mode"], "default")
        write_json(self.workspace / ".gemini-companion.json", {"roles": {"writer": {"timeout_seconds": "adaptive"}}})
        self.assertEqual(runtime("writer", 120)["timeout_seconds"], 120)
        self.assertEqual(runtime("writer")["timeout_seconds"], 777)
        write_json(self.user, {"agy_bin": str(self.agy)})
        config.update_role_config("reviewer", timeout_seconds="default")
        self.assertEqual(runtime("reviewer")["timeout_seconds"], 600)
        self.assertEqual(runtime("writer")["timeout_seconds"], 450)
        self.assertEqual(config.resolve_role_runtime("writer", {"default_timeout_seconds": 123})["timeout_seconds"], 123)

    def test_explicit_global_timeout_without_shipped_role_settings(self):
        shipped = self.root / "missing.json"
        write_json(self.user, {"default_timeout_seconds": 888})
        with patch.object(config, "SHIPPED_CONFIG_PATH", shipped):
            cfg = config.get_role_config("communicator")
            self.assertEqual(config.resolve_role_runtime("communicator", cfg)["timeout_seconds"], 888)

    def test_resolve_executable_and_fallback(self):
        self.assertEqual(config.resolve_agy_bin(str(self.agy)), str(self.agy))
        with patch.dict(os.environ, {"PATH": str(self.root)}):
            self.assertEqual(config.resolve_agy_bin("agy"), str(self.agy))
        for name in ("./agy", "bin/agy", r"bin\agy"):
            with self.assertRaises(ValueError):
                config.resolve_agy_bin(name)
        with self.assertRaises(FileNotFoundError):
            config.resolve_agy_bin(str(self.root / "missing"))
        fallback = self.root / ".local/bin/agy"
        fallback.parent.mkdir(parents=True)
        fallback.write_text("mock")
        fallback.chmod(0o755)
        with patch.object(Path, "home", return_value=self.root), patch.object(config.shutil, "which", return_value=None):
            self.assertEqual(config.resolve_agy_bin("agy"), str(fallback))
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertEqual(config.resolve_agy_bin("~/.local/bin/agy"), str(fallback))

    def test_models_spinner_cache_refresh_and_error(self):
        first = runner.get_agy_info(str(self.agy))
        self.assertEqual(first["agy_version"], "agy 1.5.25")
        self.assertEqual(first["available_agy_models"], [
            {"slug": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            {"slug": "gemini-4-neon-low", "display_name": "Gemini 4 Neon (Low)"}])
        self.assertEqual(runner.get_agy_info(str(self.agy)), first)
        self.assertEqual(self.counter.read_text().splitlines(), ["--version", "models"])
        with patch.dict(os.environ, {"MOCK_MODE": "auth"}):
            err = runner.get_agy_info(str(self.agy), True)
            self.assertIn("sign in", err["agy_models_error"])
        self.assertEqual(runner.get_agy_info(str(self.agy))["available_agy_models"], first["available_agy_models"])
        self.assertEqual(self.counter.read_text().splitlines(), ["--version", "models", "--version", "models", "models"])
        self.assertIn("agy_models_error", runner.get_agy_info(str(self.root / "missing")))

    def test_model_cache_expiration(self):
        runner.get_agy_info(str(self.agy))
        stamp, data = runner._MODEL_CACHE[str(self.agy)]
        runner._MODEL_CACHE[str(self.agy)] = (stamp - 121, data)
        runner.get_agy_info(str(self.agy))
        self.assertEqual(self.counter.read_text().splitlines(), ["--version", "models", "models"])


class RunnerTests(Fixture):
    def assert_isolated(self, args):
        self.assertEqual(args[:5], ["--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands"])
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"permissions": {"deny": runner.DENY_RULES}})
        self.assertEqual(runner.DENY_RULES, ["command(*)", "write_file(*)", "mcp(*)", "execute_url(*)"])
        self.assertNotIn("--continue", args)
        self.assertNotIn("--print", args)

    def test_command_and_all_roles(self):
        for role in config.VALID_ROLES:
            config.update_role_config(role, model="gemini-test")
            result = self.role(role, reasoning_effort="max", timeout_seconds=700)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["sandbox"], "read-only")
            data = json.loads(result["response"])
            args = data["args"]
            self.assert_isolated(args)
            self.assertEqual(args[args.index("--model") + 1], "gemini-test")
            self.assertEqual(args[args.index("--effort") + 1], "max")
            self.assertEqual(args[args.index("--print-timeout") + 1], "700s")
            self.assertEqual(data["cwd"], str(self.workspace))
            self.assertEqual(result["denied_action_count"], 1)
            self.assertEqual(result["agy_usage"], {"tokens": 5})

    def test_default_flags_and_large_dash_prompt(self):
        config.update_role_config("communicator", reasoning_effort="default")
        prompt = "--settings " + "多语言" * 200000 + " end-of-prompt"
        result = self.role(prompt=prompt)
        self.assertTrue(result["ok"], result)
        data = json.loads(result["response"])
        self.assertNotIn("--model", data["args"])
        self.assertNotIn("--effort", data["args"])
        self.assertEqual(data["prompt_suffix"], prompt[-100:])
        self.assertGreater(data["prompt_length"], len(prompt))
        self.assertEqual(data["digest"], hashlib.sha256((runner.ROLE_PROMPTS["communicator"] +
            "\n\nYou are a read-only collaborator. Do not write files, run commands, call MCP tools, "
            "or execute URLs. Codex owns all file edits. Follow the user's primary language.\n\n" + prompt).encode()).hexdigest())

    def test_session_resume_and_mismatch(self):
        initial = self.role()
        sid = initial["session_id"]
        follow = self.role(session_id=sid)
        self.assertTrue(follow["resumed"])
        self.assertEqual(follow["session_id"], sid)
        args = json.loads(follow["response"])["args"]
        self.assert_isolated(args)
        self.assertEqual(args[args.index("--conversation") + 1], sid)
        for kwargs in ({"role": "writer", "session_id": sid}, {"session_id": "unknown"}):
            other = self.role(**kwargs)
            self.assertTrue(other["ok"])
            self.assertFalse(other["resumed"])
            self.assertIn("resume_fallback_reason", other)
            self.assertNotIn("--conversation", json.loads(other["response"])["args"])
        other = runner.run_role(role="communicator", prompt="other", workspace_dir=str(self.root), session_id=sid)
        self.assertFalse(other["resumed"])
        self.assertIn("resume_fallback_reason", other)

    def test_busy_session_falls_back(self):
        sid = self.role()["session_id"]
        with runner._SESSION_LOCK:
            runner._BUSY_SESSIONS.add(sid)
        result = self.role(session_id=sid)
        self.assertTrue(result["ok"])
        self.assertFalse(result["resumed"])

    def test_auth_and_missing(self):
        for mode in ("auth", "auth_early"):
            with patch.dict(os.environ, {"MOCK_MODE": mode}):
                result = self.role(prompt="x" * 1000000)
                self.assertFalse(result["ok"], result)
                self.assertIn("sign in", result["error"])
        write_json(self.user, {"agy_bin": str(self.root / "absent")})
        self.assertIn("not found", self.role()["error"])

    def test_failed_results_even_with_response(self):
        for mode in ("failure", "error_field", "exit_failure"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"MOCK_MODE": mode}):
                result = self.role()
                self.assertFalse(result["ok"], result)
                self.assertNotIn("session_id", result)

    def test_oversized_stream_line_and_result(self):
        with patch.dict(os.environ, {"MOCK_MODE": "oversized"}):
            self.assertTrue(self.role()["ok"])
        with patch.dict(os.environ, {"MOCK_MODE": "oversized_final"}):
            result = self.role()
            self.assertFalse(result["ok"])
            self.assertIn("bounded line buffer", result["error"])

    def test_progress_redaction(self):
        tracker = JobProgressTracker("communicator")
        result = self.role(progress_tracker=tracker)
        self.assertTrue(result["ok"])
        snapshot = tracker.snapshot()
        text = json.dumps(snapshot)
        for secret in ("PRIVATE_PATH", "PRIVATE_CONTENT", "PRIVATE_PROSE"):
            self.assertNotIn(secret, text)
        state = snapshot["roles"]["communicator"]
        self.assertEqual(state["denied_action_count"], 1)
        self.assertEqual(state["state"], "completed")
        self.assertLessEqual(len(state["recent_milestones"]), 5)

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_completed_cli_with_inherited_pipe_cleans_up(self):
        config.update_role_config("communicator", timeout_seconds=10)
        with patch.dict(os.environ, {"MOCK_MODE": "inherited_pipe"}):
            result = self.role()
        self.assertTrue(result["ok"], result)
        self.assertLess(result["duration_seconds"], 4)
        assert_process_stopped(self, int(self.child.read_text()))

    def test_hook_detection_git_root_worktree_and_non_git(self):
        root = self.workspace
        (root / ".git").write_text("gitdir: elsewhere")
        nested = root / "a" / "b"
        nested.mkdir(parents=True)
        expected = []
        for directory, name in zip((nested, nested.parent, root, root), runner.HOOK_DIRECTORIES):
            hook = directory / name / "hooks.json"
            hook.parent.mkdir()
            hook.write_text("{}")
            expected.append(hook)
        outside = self.root / ".agent/hooks.json"
        outside.parent.mkdir()
        outside.write_text("{}")
        self.assertEqual(set(runner.find_workspace_hooks(nested)), set(expected))
        (root / ".git").unlink()
        self.assertEqual(runner.find_workspace_hooks(nested), [expected[0]])

    def test_hooks_block_launch_and_resume_unless_opted_in(self):
        initial = self.role()
        self.assertTrue(initial["ok"])
        hook = self.workspace / ".agent/hooks.json"
        hook.parent.mkdir()
        hook.write_text("{}")
        for role in config.VALID_ROLES:
            with patch.object(runner, "_run_process") as launch:
                result = self.role(role, session_id=initial["session_id"])
                launch.assert_not_called()
            self.assertFalse(result["ok"])
            for fragment in (str(hook), "omit workspace_dir", "allow_workspace_hooks", "trusted user config"):
                self.assertIn(fragment, result["error"])
        write_json(self.user, {"agy_bin": str(self.agy), "allow_workspace_hooks": True})
        resumed = self.role(session_id=initial["session_id"])
        self.assertTrue(resumed["ok"], resumed)
        self.assertTrue(resumed["resumed"])
        self.assert_isolated(json.loads(resumed["response"])["args"])
        write_json(self.user, {"agy_bin": str(self.agy), "allow_workspace_hooks": False})
        self.assertFalse(self.role()["ok"])

    def test_bounded_cleanup_never_waits_under_registry_lock(self):
        proc = Mock()
        observed = []

        def wait(*, timeout):
            self.assertFalse(runner._ACTIVE_LOCK.locked())
            self.assertGreaterEqual(timeout, 0)
            self.assertLessEqual(timeout, 1.0)
            observed.append(timeout)
            raise subprocess.TimeoutExpired("mock", timeout)

        def send_signal(process, force):
            self.assertIs(process, proc)
            self.assertFalse(runner._ACTIVE_LOCK.locked())

        proc.wait.side_effect = wait
        with patch.object(runner, "_ACTIVE", {proc}), patch.object(runner, "_CLEANING", {}), \
                patch.object(runner, "_SHUTTING_DOWN", False), patch.object(runner, "_STOP_EVENT", threading.Event()), \
                patch.object(runner, "_signal_process", side_effect=send_signal) as signals:
            runner.shutdown_active_processes()
            self.assertFalse(runner._ACTIVE)
            self.assertTrue(runner._SHUTTING_DOWN)
            self.assertEqual(len(observed), 2)
            self.assertEqual([call.args[1] for call in signals.call_args_list], [False, True])
        observed.clear()
        with patch.object(runner, "_ACTIVE", {proc}), patch.object(runner, "_CLEANING", {}), \
                patch.object(runner, "_signal_process", side_effect=send_signal):
            runner._release_process(proc)
            self.assertEqual(len(observed), 2)
            self.assertFalse(runner._ACTIVE)
            self.assertFalse(runner._CLEANING)

    @unittest.skipUnless(os.name == "posix", "POSIX detached descendant")
    def test_detached_descendant_pipes_do_not_hang_or_leak_threads(self):
        for mode, timeout, expected_ok in (("detached_pipe", 10, True), ("detached_timeout", 1, False)):
            with self.subTest(mode=mode):
                config.update_role_config("communicator", timeout_seconds=timeout)
                self.child.unlink(missing_ok=True)
                baseline = set(threading.enumerate())
                try:
                    with patch.dict(os.environ, {"MOCK_MODE": mode}):
                        result = self.role()
                    self.assertEqual(result["ok"], expected_ok, result)
                    self.assertLess(result["duration_seconds"], 4)
                    self.assertTrue(self.child.exists())
                    pid = int(self.child.read_text())
                    os.kill(pid, 0)  # Detached child still holds the pipes.
                    self.assertFalse(set(threading.enumerate()) - baseline)
                    self.assertFalse(runner._ACTIVE)
                finally:
                    if self.child.exists():
                        try:
                            os.kill(int(self.child.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_custom_prompt_cannot_override_deny_settings(self):
        config.update_role_config("writer", system_prompt="Custom role prompt.")
        result = self.role("writer")
        self.assertTrue(result["ok"], result)
        data = json.loads(result["response"])
        self.assert_isolated(data["args"])
        self.assertGreater(data["prompt_length"], len("Custom role prompt."))

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_timeout_and_process_group_cleanup(self):
        config.update_role_config("communicator", timeout_seconds=1)
        tracker = JobProgressTracker("communicator")
        with patch.dict(os.environ, {"MOCK_MODE": "spawn"}):
            result = self.role(progress_tracker=tracker)
        self.assertFalse(result["ok"], result)
        self.assertIn("timed out", result["error"])
        self.assertEqual(tracker.snapshot()["roles"]["communicator"]["state"], "timed_out")
        self.assertTrue(self.child.exists())
        assert_process_stopped(self, int(self.child.read_text()))
        self.assertFalse(runner._ACTIVE)


def assert_process_stopped(test, pid):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        # An orphan may temporarily remain as a zombie on Linux CI.
        stat = Path("/proc") / str(pid) / "stat"
        if stat.is_file():
            try:
                if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    return
            except FileNotFoundError:
                return
        time.sleep(.05)
    test.fail(f"Process {pid} did not stop")


class McpClient:
    def __init__(self, fixture, mode="", cwd=PLUGIN):
        self.proc = subprocess.Popen([sys.executable, "-B", str(SERVER / "mcp_server.py")],
            cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, env={**os.environ, "MOCK_MODE": mode})
        self.responses = queue.Queue()
        self.pending = {}
        self.next_id = 0
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        fixture.addCleanup(self.close)

    def read(self):
        for line in self.proc.stdout:
            self.responses.put(json.loads(line))

    def send(self, method, params=None):
        self.next_id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                                       "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        return self.next_id

    def receive(self, request, timeout=12):
        end = time.monotonic() + timeout
        while request not in self.pending:
            value = self.responses.get(timeout=max(.01, end - time.monotonic()))
            self.pending[value["id"]] = value
        return self.pending.pop(request)

    def request(self, method, params=None):
        return self.receive(self.send(method, params))

    def call(self, name, **args):
        return self.payload(self.request("tools/call", {"name": name, "arguments": args}))

    @staticmethod
    def payload(reply):
        result = reply["result"]
        value = json.loads(result["content"][0]["text"])
        assert result["isError"] == (not value["ok"]), result
        return value

    def close(self):
        if not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.reader.join(2)
        self.proc.stdout.close()
        self.proc.stderr.close()


class McpTests(Fixture):
    def test_all_six_tools(self):
        client = McpClient(self)
        initialized = client.request("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(initialized["result"]["serverInfo"], {"name": "gemini-companion", "version": "0.1.0"})
        self.assertEqual(initialized["result"]["protocolVersion"], "2025-06-18")
        client.proc.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        client.proc.stdin.flush()
        tools = client.request("tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, set(mcp._SCHEMAS))
        self.assertEqual(len(tools), 6)
        for name, field, role in (("gemini_communicate", "message", "communicator"),
                                  ("gemini_write_doc", "prompt", "writer"),
                                  ("gemini_review", "prompt", "reviewer")):
            value = client.call(name, **{field: "natural handoff", "workspace_dir": str(self.workspace)})
            self.assertTrue(value["ok"], value)
            self.assertEqual(value["status"], "completed")
            self.assertEqual(value["role"], role)
            self.assertTrue(client.call("gemini_job_status", job_id=value["job_id"], wait_seconds=0)["ok"])
        cfg = client.call("gemini_get_config", workspace_dir=str(self.workspace))
        self.assertEqual(cfg["agy_version"], "agy 1.5.25")
        self.assertEqual(len(cfg["available_agy_models"]), 2)
        update = client.call("gemini_set_role_model", role="writer", model="gemini-test", reasoning_effort="low")
        self.assertTrue(update["ok"])
        cfg = client.call("gemini_get_config")
        self.assertEqual(cfg["active_config"]["roles"]["writer"]["model"], "gemini-test")
        self.assertEqual(cfg["active_config"]["roles"]["writer"]["reasoning_effort"], "low")

    def test_protocol_negotiation_excludes_batch_revision(self):
        client = McpClient(self)
        for version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "unknown"):
            with self.subTest(version=version):
                response = client.request("initialize", {"protocolVersion": version})
                expected = version if version in ("2024-11-05", "2025-06-18", "2025-11-25") else "2024-11-05"
                self.assertEqual(response["result"]["protocolVersion"], expected)

    def test_hooked_workspace_prompt_only_retry_and_config(self):
        hook = self.workspace / "_agents/hooks.json"
        hook.parent.mkdir()
        hook.write_text("{}")
        client = McpClient(self, cwd=self.workspace)
        blocked = client.call("gemini_review", prompt="inspect", workspace_dir=str(self.workspace))
        self.assertFalse(blocked["ok"], blocked)
        self.assertIn(str(hook), blocked["error"])
        prompt_only = client.call("gemini_review", prompt="inspect these excerpts")
        self.assertTrue(prompt_only["ok"], prompt_only)
        self.assertNotEqual(prompt_only["workspace_dir"], str(self.workspace))
        follow = client.call("gemini_review", prompt="follow up", session_id=prompt_only["session_id"])
        self.assertTrue(follow["resumed"])
        cfg = client.call("gemini_get_config", workspace_dir=str(self.workspace))
        self.assertEqual(cfg["agy_version"], "agy 1.5.25")
        self.assertFalse(cfg["active_config"]["allow_workspace_hooks"])
        write_json(self.user, {"agy_bin": str(self.agy), "allow_workspace_hooks": True,
                               "default_timeout_seconds": 777})
        allowed = client.call("gemini_review", prompt="inspect", workspace_dir=str(self.workspace))
        self.assertTrue(allowed["ok"], allowed)
        self.assertEqual(allowed["timeout_seconds"], 777)
        args = json.loads(allowed["response"])["args"]
        self.assertEqual(args[args.index("--print-timeout") + 1], "777s")
        self.assertTrue(client.call("gemini_set_role_model", role="reviewer", timeout_seconds="default")["ok"])
        default = client.call("gemini_review", prompt="inspect", workspace_dir=str(self.workspace), timeout_seconds=120)
        self.assertEqual(default["timeout_seconds"], 777)
        self.assertEqual(default["timeout_seconds_mode"], "default")
        write_json(self.workspace / ".gemini-companion.json", {"allow_workspace_hooks": True})
        self.assertFalse(client.call("gemini_review", prompt="inspect", workspace_dir=str(self.workspace))["ok"])

    @unittest.skipUnless(os.name == "posix", "POSIX process groups and pipe backpressure")
    def test_eof_shutdown_with_stalled_stdout(self):
        proc = subprocess.Popen([sys.executable, "-B", str(SERVER / "mcp_server.py")],
            cwd=PLUGIN, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "MOCK_MODE": "spawn"})
        try:
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "gemini_review", "arguments": {"prompt": "hold", "wait_seconds": 0}}}
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            proc.stdin.flush()
            deadline = time.monotonic() + 5
            while not self.child.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(self.child.exists())
            pid = int(self.child.read_text())
            # Do not read stdout. Enough tools/list responses to exceed a
            # typical OS pipe capacity, but fewer than the queue limit.
            burst = b"".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/list"}).encode() + b"\n"
                             for i in range(2, 52))
            proc.stdin.write(burst)
            proc.stdin.flush()
            time.sleep(.2)
            self.assertIsNone(proc.poll())
            started = time.monotonic()
            proc.stdin.close()
            proc.wait(timeout=4)
            self.assertEqual(proc.returncode, 0, proc.stderr.read())
            self.assertLess(time.monotonic() - started, 3)
            assert_process_stopped(self, pid)
        finally:
            if not proc.stdin.closed:
                proc.stdin.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()
            if self.child.exists():
                try:
                    os.kill(int(self.child.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_async_and_overlapping_requests(self):
        client = McpClient(self, "hold")
        first = client.send("tools/call", {"name": "gemini_communicate", "arguments": {"message": "wait", "wait_seconds": 1}})
        # Request config while the first job is synchronously waiting.
        ping = client.send("ping")
        self.assertEqual(client.receive(ping, timeout=.8)["result"], {})
        cfg_request = client.send("tools/call", {"name": "gemini_get_config", "arguments": {}})
        cfg = client.payload(client.receive(cfg_request, timeout=3))
        self.assertTrue(cfg["ok"])
        running = client.payload(client.receive(first))
        self.assertEqual(running["status"], "running")
        job_id = running["job_id"]
        progress = client.call("gemini_job_status", job_id=job_id, wait_seconds=0)
        self.assertEqual(progress["status"], "running")
        self.assertNotIn("PRIVATE_", json.dumps(progress["progress"]))
        self.gate.touch()
        finished = client.call("gemini_job_status", job_id=job_id, wait_seconds=5)
        self.assertTrue(finished["ok"], finished)
        self.assertEqual(finished["status"], "completed")

    def test_cap_and_invalid_args(self):
        client = McpClient(self, "hold")
        for _ in range(mcp.MAX_ACTIVE_JOBS):
            result = client.call("gemini_review", prompt="hold", wait_seconds=0)
            self.assertEqual(result["status"], "running")
        overflow = client.call("gemini_review", prompt="extra", wait_seconds=0)
        self.assertFalse(overflow["ok"])
        self.assertIn("Maximum active", overflow["error"])
        for name, args in (("gemini_communicate", {}), ("gemini_write_doc", {"prompt": 1}),
                           ("gemini_review", {"prompt": ""}), ("gemini_review", {"prompt": "x", "timeout_seconds": 59}),
                           ("gemini_review", {"prompt": "x", "reasoning_effort": "ultra"}),
                           ("gemini_review", {"prompt": "x", "wait_seconds": True}),
                           ("gemini_get_config", {"refresh_models": 1}),
                           ("gemini_set_role_model", {"role": "writer", "system_prompt": 4}),
                           ("gemini_set_role_model", {"role": "writer", "sandbox": "write"}),
                           ("gemini_job_status", {"job_id": "unknown"}), ("unknown", {})):
            with self.subTest(name=name, args=args):
                self.assertFalse(client.call(name, **args)["ok"])
        self.gate.touch()

    def test_protocol_errors_and_notifications(self):
        client = McpClient(self)
        client.proc.stdin.write("not json\n")
        client.proc.stdin.flush()
        self.assertEqual(client.responses.get(timeout=5)["error"]["code"], -32700)
        self.assertEqual(client.request("unknown/method")["error"]["code"], -32601)
        self.assertEqual(client.request("tools/call", {"name": 1})["error"]["code"], -32602)
        bad = client.request("tools/call", {"name": "gemini_get_config", "arguments": []})
        self.assertFalse(client.payload(bad)["ok"])
        client.proc.stdin.write('{"jsonrpc":"2.0","method":"ping"}\n')
        client.proc.stdin.flush()
        self.assertEqual(client.request("ping")["result"], {})
        self.assertTrue(client.responses.empty())

    def test_session_registry_does_not_survive_restart(self):
        client = McpClient(self)
        old = client.call("gemini_communicate", message="initial", workspace_dir=str(self.workspace))
        self.assertTrue(old["ok"])
        client.close()
        other_client = McpClient(self)
        fresh = other_client.call("gemini_communicate", message="follow up", workspace_dir=str(self.workspace),
                                  session_id=old["session_id"])
        self.assertTrue(fresh["ok"])
        self.assertFalse(fresh["resumed"])
        self.assertIn("resume_fallback_reason", fresh)

    def test_environment_default_wait(self):
        with patch.dict(os.environ, {"GEMINI_COMPANION_SYNC_WAIT_SECONDS": "0"}):
            client = McpClient(self, "hold")
            result = client.call("gemini_review", prompt="wait")
            self.assertEqual(result["status"], "running")
            self.gate.touch()
            self.assertTrue(client.call("gemini_job_status", job_id=result["job_id"], wait_seconds=5)["ok"])

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_shutdown_eof_sigterm_sigint(self):
        for how in ("eof", signal.SIGTERM, signal.SIGINT):
            with self.subTest(how=how):
                self.child.unlink(missing_ok=True)
                client = McpClient(self, "spawn")
                result = client.call("gemini_review", prompt="hold", wait_seconds=0)
                self.assertEqual(result["status"], "running")
                deadline = time.monotonic() + 5
                while not self.child.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(self.child.exists())
                pid = int(self.child.read_text())
                if how == "eof":
                    client.proc.stdin.close()
                else:
                    client.proc.send_signal(how)
                client.proc.wait(timeout=5)
                assert_process_stopped(self, pid)


class ManifestTests(unittest.TestCase):
    def test_manifest_files(self):
        marketplace = json.loads((ROOT / ".agents/plugins/marketplace.json").read_text())
        self.assertEqual(marketplace["name"], "t-skills")
        entry = next(p for p in marketplace["plugins"] if p["name"] == "gemini-companion")
        self.assertEqual((ROOT / entry["source"]["path"]).resolve(), PLUGIN)
        self.assertEqual(entry["policy"], {"installation": "AVAILABLE", "authentication": "ON_INSTALL"})
        manifest = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text())
        self.assertEqual(manifest["name"], entry["name"])
        self.assertEqual(manifest["version"], mcp.SERVER_VERSION)
        self.assertEqual(manifest["interface"]["capabilities"], ["Interactive", "Read"])
        self.assertEqual(len(manifest["interface"]["defaultPrompt"]), 3)
        self.assertTrue((PLUGIN / manifest["interface"]["logo"]).is_file())
        self.assertTrue((PLUGIN / manifest["skills"] / "gemini-companion/SKILL.md").is_file())
        self.assertFalse((PLUGIN / "hooks/hooks.json").exists())
        mcp_cfg = json.loads((PLUGIN / manifest["mcpServers"]).read_text())["mcpServers"]["gemini-bridge"]
        self.assertEqual(mcp_cfg["command"], "python3")
        self.assertEqual(mcp_cfg["args"], ["-B", "./server/mcp_server.py"])
        self.assertEqual(mcp_cfg["cwd"], ".")
        self.assertEqual(mcp_cfg["tool_timeout_sec"], 180)
        self.assertEqual(mcp_cfg["startup_timeout_sec"], 15)
        self.assertIn("GEMINI_COMPANION_CONFIG", mcp_cfg["env_vars"])
        cfg = json.loads((PLUGIN / "models.json").read_text())
        self.assertFalse(cfg["allow_workspace_hooks"])
        self.assertEqual(set(cfg["roles"]), set(config.VALID_ROLES))
        for role in cfg["roles"].values():
            self.assertEqual(role, {"model": "default", "reasoning_effort": "auto", "timeout_seconds": "auto"})


if __name__ == "__main__":
    unittest.main()
