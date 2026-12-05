"""Four-layer hot-reloaded configuration; workspace settings cannot change permissions."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import stat
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

SHIPPED_CONFIG_PATH = Path(__file__).resolve().parent.parent / "models.json"
VALID_ROLES = ("communicator", "writer", "reviewer")
FIXED_EFFORTS = ("low", "medium", "high", "xhigh", "max")
AUTO_VALUES = ("auto", "adaptive")
TIMEOUT_VALUES = AUTO_VALUES + ("default",)
VALID_EFFORTS = ("", "default") + AUTO_VALUES + FIXED_EFFORTS
ROLE_FALLBACKS = {
    "communicator": {"reasoning_effort": "medium", "timeout_seconds": 180},
    "writer": {"reasoning_effort": "high", "timeout_seconds": 450},
    "reviewer": {"reasoning_effort": "high", "timeout_seconds": 360},
}
_CLI_FIELDS = ("model", "reasoning_effort", "timeout_seconds")
BUILTIN_DEFAULT_CONFIG = {
    "agy_bin": "agy",
    "default_timeout_seconds": 600,
    "allow_workspace_hooks": False,
    "roles": {
        role: {"model": "default", "reasoning_effort": "auto", "timeout_seconds": "auto",
               "label": label, "sandbox": "read-only"}
        for role, label in (
            ("communicator", "Communicator / Clear Explanation & Reporting"),
            ("writer", "Writer / Docs & Proposals"),
            ("reviewer", "Reviewer / Independent Second Perspective"),
        )
    },
}
_WRITE_LOCK = threading.Lock()


def get_user_config_path(explicit_path=None):
    path = explicit_path or os.environ.get("GEMINI_COMPANION_CONFIG")
    if path:
        return Path(path).expanduser().resolve()
    data = os.environ.get("PLUGIN_DATA")
    return ((Path(data).expanduser() if data else Path.home() / ".config/gemini-companion")
            / "models.json").resolve()


def resolve_agy_bin(agy_bin="agy"):
    if not isinstance(agy_bin, str):
        raise ValueError("agy_bin must be a string.")
    expanded = os.path.expanduser(agy_bin.strip() or "agy")
    if not os.path.isabs(expanded) and ("/" in expanded or "\\" in expanded):
        raise ValueError("agy_bin must be a bare command name or an absolute path.")
    found = shutil.which(expanded)
    if found:
        return os.path.abspath(found)
    if expanded == "agy":
        for candidate in (
            Path.home() / ".local/bin/agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
            Path.home() / ".npm-global/bin/agy",
            Path("/Applications/Gemini.app/Contents/Helpers/agy"),
            Path("/Applications/Antigravity.app/Contents/Helpers/agy"),
            Path.home() / "Applications/Gemini.app/Contents/Helpers/agy",
            Path.home() / "Applications/Antigravity.app/Contents/Helpers/agy",
        ):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    raise FileNotFoundError(f"agy executable not found: {expanded}. Check PATH or set agy_bin in your user config.")


def resolve_workspace_dir(workspace_dir=None):
    if workspace_dir is None:
        return Path.cwd().resolve()
    path = Path(workspace_dir).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("workspace_dir must be an existing absolute directory.")
    return path.resolve()


def _read(path):
    with path.open(encoding="utf-8") as file:
        value = json.load(file)
    if not isinstance(value, dict):
        raise ValueError(f"Config must be a JSON object: {path}")
    return value


def _validate_field(key, value, workspace=False):
    if key == "model":
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", value):
            raise ValueError("model must be a non-empty model slug or 'default'.")
    elif key == "reasoning_effort":
        if value not in VALID_EFFORTS:
            raise ValueError("Invalid reasoning_effort (agy supports low, medium, high, xhigh, max).")
    elif key == "timeout_seconds":
        if value not in TIMEOUT_VALUES and (type(value) is not int or value <= 0):
            raise ValueError("timeout_seconds must be a positive integer, auto/adaptive, or default.")
    elif key == "system_prompt" and not workspace:
        if not isinstance(value, str):
            raise ValueError("system_prompt must be a string.")
    else:
        raise ValueError(f"Field '{key}' is not allowed.")


def _validate_layer(layer, workspace=False):
    for key, value in layer.items():
        if key == "roles":
            if not isinstance(value, dict):
                raise ValueError("roles must be an object.")
            for role, fields in value.items():
                if role not in VALID_ROLES or not isinstance(fields, dict):
                    raise ValueError(f"Invalid role '{role}' or role settings.")
                for field, setting in fields.items():
                    _validate_field(field, setting, workspace)
        elif not workspace and key in ("agy_bin", "_readme"):
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string.")
        elif not workspace and key == "allow_workspace_hooks":
            if type(value) is not bool:
                raise ValueError("allow_workspace_hooks must be a boolean.")
        elif not workspace and key == "default_timeout_seconds":
            if type(value) is not int or value <= 0:
                raise ValueError("default_timeout_seconds must be a positive integer.")
        else:
            raise ValueError(f"Top-level key '{key}' is not allowed.")


def load_config(workspace_dir=None, config_path=None, shipped_config_path=None):
    user = get_user_config_path(config_path)
    shipped = Path(shipped_config_path or SHIPPED_CONFIG_PATH).expanduser().resolve()
    cfg = copy.deepcopy(BUILTIN_DEFAULT_CONFIG)
    sources = []
    user_default_timeout_explicit = False
    role_sources = {role: dict.fromkeys(_CLI_FIELDS, "builtin") for role in VALID_ROLES}
    layers = [(shipped, "shipped")]
    if user != shipped:
        layers.append((user, "user"))
    if workspace_dir is not None:
        layers.append((resolve_workspace_dir(workspace_dir) / ".gemini-companion.json", "workspace"))
    for path, source in layers:
        if path.is_file():
            layer = _read(path)
            try:
                _validate_layer(layer, source == "workspace")
                if source == "shipped" and layer.get("allow_workspace_hooks", False):
                    raise ValueError("allow_workspace_hooks may only be enabled in trusted user config.")
            except ValueError as exc:
                raise ValueError(f"{path.name}: {exc}") from exc
            if source == "user":
                user_default_timeout_explicit = "default_timeout_seconds" in layer
            for key, value in layer.items():
                if key == "roles":
                    for role, settings in value.items():
                        cfg["roles"][role].update(settings)
                        for field in settings.keys() & role_sources[role].keys():
                            role_sources[role][field] = source
                else:
                    cfg[key] = value
            sources.append(str(path))
    cfg["_meta"] = {"user_default_timeout_explicit": user_default_timeout_explicit,
                   "user_config_path": str(user), "shipped_config_path": str(shipped),
                    "loaded_sources": sources, "role_sources": role_sources}
    return cfg


def get_role_config(role, workspace_dir=None, config_path=None):
    if role not in VALID_ROLES:
        raise ValueError(f"Unknown role: {role}")
    return role_config(role, load_config(workspace_dir, config_path))


def role_config(role, cfg):
    return {**cfg["roles"][role], "agy_bin": cfg["agy_bin"],
            "allow_workspace_hooks": cfg["allow_workspace_hooks"],
            "default_timeout_seconds": cfg["default_timeout_seconds"],
            "user_default_timeout_explicit": cfg["_meta"]["user_default_timeout_explicit"],
            "sources": cfg["_meta"]["role_sources"][role]}


def resolve_role_runtime(role, role_cfg, reasoning_effort=None, timeout_seconds=None):
    if reasoning_effort is not None and reasoning_effort not in FIXED_EFFORTS:
        raise ValueError("Invalid adaptive reasoning_effort.")
    if timeout_seconds is not None and (type(timeout_seconds) is not int or not 60 <= timeout_seconds <= 3600):
        raise ValueError("Adaptive timeout_seconds must be an integer between 60 and 3600.")
    result = {}
    for key, requested in (("reasoning_effort", reasoning_effort), ("timeout_seconds", timeout_seconds)):
        value = role_cfg.get(key, "default" if key == "timeout_seconds" else "")
        mode = "fixed"
        if key == "timeout_seconds" and value in ("default", None):
            value = role_cfg.get("default_timeout_seconds", BUILTIN_DEFAULT_CONFIG["default_timeout_seconds"])
            mode = "default"
        elif value in AUTO_VALUES:
            fallback = ROLE_FALLBACKS[role][key]
            if key == "timeout_seconds" and role_cfg.get("user_default_timeout_explicit"):
                fallback = role_cfg["default_timeout_seconds"]
            value = requested if requested is not None else fallback
            mode = "auto" if requested is not None else "auto_fallback"
        result[key] = value if value != "" else "default"
        result[key + "_mode"] = mode
    return result


def describe_effective_cli(role_cfg, runtime):
    def configured_source(field):
        layer = role_cfg["sources"][field]
        return layer if layer == "builtin" else layer + "_config"

    model = role_cfg["model"]
    effort = runtime["reasoning_effort"]
    effort_mode = runtime["reasoning_effort_mode"]
    timeout_mode = runtime["timeout_seconds_mode"]
    return {
        "model": {"arg": None if model == "default" else f"--model {model}",
                  "source": "agy_default" if model == "default" else configured_source("model")},
        "effort": {"arg": None if effort == "default" else f"--effort {effort}",
                   "source": "agy_default" if effort == "default" else {
                       "auto": "per_call", "auto_fallback": "plugin_fallback",
                       "fixed": configured_source("reasoning_effort"),
                   }[effort_mode]},
        "timeout": {"arg": f"--print-timeout {runtime['timeout_seconds']}s",
                    "source": {
                        "auto": "per_call",
                        "auto_fallback": ("user_global_fallback" if role_cfg["user_default_timeout_explicit"]
                                          else "plugin_fallback"),
                        "default": "global_default_timeout",
                        "fixed": configured_source("timeout_seconds"),
                    }[timeout_mode]},
    }


def read_agy_cli_model(settings_path=None):
    """Best-effort display only; never use this value as a CLI selector."""
    limit = 1024 * 1024
    try:
        path = Path(settings_path or os.environ.get("AGY_SETTINGS_PATH")
                    or Path.home() / ".gemini/antigravity-cli/settings.json").expanduser()
        if not path.is_file():
            return "unknown (managed by agy)"
        # Nonblocking open avoids hanging on a FIFO in place of settings.json.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if stat.S_ISREG(info.st_mode) and info.st_size <= limit:
                data = file.read(limit + 1)
                if len(data) <= limit:
                    settings = json.loads(data)
                    model = settings.get("model") if isinstance(settings, dict) else None
                    if isinstance(model, str) and model.strip() and model.isprintable():
                        return model
    except (OSError, ValueError, RuntimeError):
        pass
    return "unknown (managed by agy)"


@contextmanager
def _config_write_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK:
        if fcntl is None:
            yield
        else:
            with (path.parent / ".models.lock").open("a+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)


def update_role_config(role, model=None, reasoning_effort=None, timeout_seconds=None,
                       system_prompt=None, config_path=None):
    if role not in VALID_ROLES:
        raise ValueError(f"Unknown role: {role}")
    delta = {k: v for k, v in dict(model=model, reasoning_effort=reasoning_effort,
                                  timeout_seconds=timeout_seconds, system_prompt=system_prompt).items()
             if v is not None}
    for key, value in delta.items():
        _validate_field(key, value)
    path = get_user_config_path(config_path)
    if path == SHIPPED_CONFIG_PATH.resolve():
        raise ValueError("Cannot update shipped configuration.")
    with _config_write_lock(path):
        raw = _read(path) if path.is_file() else {}
        _validate_layer(raw)
        if not delta:
            return {"config_path": str(path), "role": role,
                    "updated_role_config": raw.get("roles", {}).get(role, {})}
        roles = raw.setdefault("roles", {})
        entry = roles.setdefault(role, {})
        entry.update(delta)
        if entry.get("system_prompt") == "":
            entry.pop("system_prompt")
        if not entry:
            roles.pop(role)
        if not roles:
            raw.pop("roles")
        fd, tmp = tempfile.mkstemp(prefix=".models.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(raw, file, ensure_ascii=False, indent=2)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return {"config_path": str(path), "role": role, "updated_role_config": entry}
