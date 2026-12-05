"""Hot-reloaded model & role configuration loader for codex-companion."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Union

try:
    import fcntl
except ImportError:  # Non-POSIX: serialize writes within this process.
    fcntl = None

_CONFIG_WRITE_LOCK = threading.Lock()

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SHIPPED_CONFIG_PATH = PLUGIN_ROOT / "models.json"
CODEX_HOME = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))

VALID_ROLES = ("critic", "pragmatist", "executor", "verifier")
READ_ONLY_ROLES = ("critic", "pragmatist")
VALID_SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
FIXED_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
AUTO_VALUES = ("auto", "adaptive")
VALID_EFFORTS = ("", "default") + FIXED_EFFORTS + AUTO_VALUES
MIN_AUTO_TIMEOUT = 60
MAX_AUTO_TIMEOUT = 3600

BUILTIN_DEFAULT_CONFIG: Dict[str, Any] = {
    "codex_bin": "codex",
    "default_timeout_seconds": 600,
    "discussion_max_rounds": 2,
    "roles": {
        "critic": {
            "label": "Critic / Architecture Challenger",
            "model": "default",
            "reasoning_effort": "high",
            "sandbox": "read-only",
            "timeout_seconds": 300,
            "extra_config": [],
        },
        "pragmatist": {
            "label": "Pragmatist / Scope and Direction",
            "model": "default",
            "reasoning_effort": "high",
            "sandbox": "read-only",
            "timeout_seconds": 300,
            "extra_config": [],
        },
        "executor": {
            "label": "Executor / Implementation",
            "model": "default",
            "reasoning_effort": "high",
            "sandbox": "workspace-write",
            "timeout_seconds": 900,
            "extra_config": [],
        },
        "verifier": {
            "label": "Verifier / Independent Review",
            "model": "default",
            "reasoning_effort": "high",
            "sandbox": "read-only",
            "test_sandbox": "workspace-write",
            "timeout_seconds": 450,
            "extra_config": [],
        },
    },
}


def get_user_config_path(explicit_path: Optional[str] = None) -> Path:
    if explicit_path:
        return Path(explicit_path).expanduser().resolve()
    env_path = os.environ.get("CODEX_COMPANION_CONFIG")
    if env_path:
        return Path(env_path).expanduser().resolve()
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data:
        return (Path(plugin_data).expanduser() / "models.json").resolve()
    return (Path.home() / ".config" / "codex-companion" / "models.json").resolve()


# Compatibility alias: configuration writes now target the user layer.
get_config_path = get_user_config_path


def resolve_codex_bin(codex_bin: Optional[str]) -> str:
    """Resolve the executable before changing the subprocess working directory."""
    expanded = os.path.expanduser((codex_bin or "").strip() or "codex")
    if os.path.isabs(expanded):
        return expanded
    if any(separator in expanded for separator in ("/", os.sep, os.altsep) if separator):
        raise ValueError("codex_bin must be a bare command name or an absolute path, not a relative path.")
    found = shutil.which(expanded)
    if found:
        return os.path.abspath(found)
    if expanded != "codex":
        raise FileNotFoundError(expanded)
    for candidate in (
        Path.home() / ".local/bin/codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        Path.home() / ".npm-global/bin/codex",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise FileNotFoundError(expanded)


@contextmanager
def _config_write_lock(path: Path) -> Iterator[None]:
    """Keep the lock inode stable across atomic replacements of the config."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        with _CONFIG_WRITE_LOCK:
            yield
        return
    with (path.parent / ".models.lock").open("a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _deep_merge_config(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if key == "roles" and isinstance(value, dict):
            roles_map = merged.setdefault("roles", {})
            for role_name, role_override in value.items():
                if isinstance(role_override, dict) and isinstance(roles_map.get(role_name), dict):
                    roles_map[role_name] = {**roles_map[role_name], **role_override}
                else:
                    roles_map[role_name] = copy.deepcopy(role_override)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _read_json_file(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a JSON object: {path}")
    return data


def load_config(
    workspace_dir: Optional[str] = None,
    config_path: Optional[str] = None,
    shipped_config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Merge built-in, shipped, user and validated workspace settings on every call."""
    path = get_user_config_path(config_path)
    shipped = Path(shipped_config_path or SHIPPED_CONFIG_PATH).expanduser().resolve()
    cfg = copy.deepcopy(BUILTIN_DEFAULT_CONFIG)
    sources: List[str] = []

    if shipped.is_file():
        cfg = _deep_merge_config(cfg, _read_json_file(shipped))
        sources.append(str(shipped))

    if path != shipped and path.is_file():
        cfg = _deep_merge_config(cfg, _read_json_file(path))
        sources.append(str(path))

    if workspace_dir:
        ws_override = Path(workspace_dir).expanduser() / ".codex-companion.json"
        if ws_override.is_file():
            override = _read_json_file(ws_override)
            _validate_workspace_override(override)
            cfg = _deep_merge_config(cfg, override)
            sources.append(str(ws_override))

    # Enforce read-only sandbox for discussion roles regardless of overrides
    roles = cfg.setdefault("roles", {})
    for ro_role in READ_ONLY_ROLES:
        if ro_role in roles and isinstance(roles[ro_role], dict):
            roles[ro_role]["sandbox"] = "read-only"

    cfg["_meta"] = {
        "config_path": str(path),
        "user_config_path": str(path),
        "shipped_config_path": str(shipped),
        "loaded_sources": sources,
    }
    return cfg


def get_role_config(
    role: str,
    workspace_dir: Optional[str] = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    if role not in VALID_ROLES:
        raise ValueError(f"Unknown role '{role}'. Valid roles: {', '.join(VALID_ROLES)}")

    cfg = load_config(workspace_dir=workspace_dir, config_path=config_path)
    role_cfg = copy.deepcopy(cfg["roles"].get(role, {}))
    role_cfg.setdefault("model", "default")
    role_cfg.setdefault("reasoning_effort", "")
    role_cfg.setdefault(
        "sandbox",
        "read-only" if role in READ_ONLY_ROLES or role == "verifier" else "workspace-write",
    )
    role_cfg.setdefault("timeout_seconds", cfg.get("default_timeout_seconds", 600))
    role_cfg.setdefault("extra_config", [])

    if role in READ_ONLY_ROLES:
        role_cfg["sandbox"] = "read-only"

    sandbox = role_cfg["sandbox"]
    if sandbox not in VALID_SANDBOXES:
        raise ValueError(
            f"Invalid sandbox '{sandbox}' for role '{role}'. Must be one of: {', '.join(VALID_SANDBOXES)}"
        )

    _validate_effort(role_cfg["reasoning_effort"])
    _validate_timeout(role_cfg["timeout_seconds"])
    role_cfg["codex_bin"] = cfg.get("codex_bin", "codex")
    role_cfg["discussion_max_rounds"] = cfg.get("discussion_max_rounds", 2)
    return role_cfg


def _validate_effort(value: str) -> None:
    if value not in VALID_EFFORTS:
        raise ValueError(
            f"Invalid reasoning_effort '{value}'. "
            f"Valid values: {', '.join(e or '<empty>' for e in VALID_EFFORTS)}"
        )


def _validate_timeout(value: Union[int, str]) -> None:
    if value not in AUTO_VALUES and (type(value) is not int or value <= 0):
        raise ValueError("timeout_seconds must be a positive integer, 'auto', or 'adaptive'.")


def _validate_workspace_override(override: Dict[str, Any]) -> None:
    """Untrusted project configuration may only select models and runtime settings."""
    for key in override:
        if key != "roles":
            raise ValueError(f".codex-companion.json: top-level key '{key}' is not allowed; only 'roles' is permitted.")
    roles = override.get("roles", {})
    if not isinstance(roles, dict):
        raise ValueError(".codex-companion.json: 'roles' must be an object.")
    for role, fields in roles.items():
        if role not in VALID_ROLES:
            raise ValueError(f".codex-companion.json: unknown role '{role}'.")
        if not isinstance(fields, dict):
            raise ValueError(f".codex-companion.json: role '{role}' must be an object.")
        for field, value in fields.items():
            try:
                if field == "model":
                    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", value):
                        raise ValueError("model must be a non-empty model slug or 'default'.")
                elif field == "reasoning_effort":
                    _validate_effort(value)
                elif field == "timeout_seconds":
                    _validate_timeout(value)
                else:
                    raise ValueError(f"field '{field}' is not allowed.")
            except ValueError as exc:
                raise ValueError(f".codex-companion.json: role '{role}', field '{field}': {exc}") from exc


def resolve_role_runtime(
    role: str,
    role_cfg: Dict[str, Any],
    reasoning_effort: Optional[str] = None,
    timeout_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    """Resolve per-call settings independently, respecting fixed role configuration."""
    defaults = BUILTIN_DEFAULT_CONFIG["roles"][role]
    effort = role_cfg["reasoning_effort"]
    timeout = role_cfg["timeout_seconds"]
    effort_mode = timeout_mode = "fixed"

    if effort in AUTO_VALUES:
        if reasoning_effort is None:
            effort = defaults["reasoning_effort"]
            effort_mode = "auto_fallback"
        else:
            if reasoning_effort not in FIXED_EFFORTS:
                raise ValueError(
                    f"Adaptive reasoning_effort must be one of: {', '.join(FIXED_EFFORTS)}."
                )
            effort = reasoning_effort
            effort_mode = "auto"

    if timeout in AUTO_VALUES:
        if timeout_seconds is None:
            timeout = defaults["timeout_seconds"]
            timeout_mode = "auto_fallback"
        else:
            if type(timeout_seconds) is not int:
                raise ValueError("Adaptive timeout_seconds must be an integer.")
            timeout = max(MIN_AUTO_TIMEOUT, min(MAX_AUTO_TIMEOUT, timeout_seconds))
            timeout_mode = "auto"

    return {
        "reasoning_effort": effort or "default",
        "reasoning_effort_mode": effort_mode,
        "timeout_seconds": timeout,
        "timeout_seconds_mode": timeout_mode,
    }


def read_codex_defaults(codex_home: Optional[Path] = None) -> Dict[str, Optional[str]]:
    """Read default model and reasoning effort from ~/.codex/config.toml (stdlib-only)."""
    home = codex_home or CODEX_HOME
    toml_path = home / "config.toml"
    result: Dict[str, Optional[str]] = {
        "config_toml_path": str(toml_path),
        "model": None,
        "model_reasoning_effort": None,
        "sandbox_mode": None,
    }
    if not toml_path.is_file():
        return result

    try:
        text = toml_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result

    # Only read top-level keys before the first [section] header
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            break
        match = re.match(r'^([A-Za-z0-9_]+)\s*=\s*"([^"]*)"', line)
        if not match:
            continue
        key, val = match.group(1), match.group(2)
        if key in ("model", "model_reasoning_effort", "sandbox_mode"):
            result[key] = val
    return result


def list_available_codex_models(codex_home: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Read locally cached models from ~/.codex/models_cache.json."""
    home = codex_home or CODEX_HOME
    cache_path = home / "models_cache.json"
    if not cache_path.is_file():
        return []

    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    models: List[Dict[str, Any]] = []
    for item in data.get("models", []):
        if not isinstance(item, dict) or not item.get("slug"):
            continue
        efforts = [
            lvl.get("effort")
            for lvl in item.get("supported_reasoning_levels", [])
            if isinstance(lvl, dict) and lvl.get("effort")
        ]
        models.append(
            {
                "slug": item["slug"],
                "display_name": item.get("display_name") or item["slug"],
                "supported_reasoning_efforts": efforts,
            }
        )
    return models


def update_role_config(
    role: str,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    sandbox: Optional[str] = None,
    timeout_seconds: Optional[Union[int, str]] = None,
    system_prompt: Optional[str] = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Atomically persist only explicitly supplied role fields in the user layer."""
    if role not in VALID_ROLES:
        raise ValueError(f"Unknown role '{role}'. Valid roles: {', '.join(VALID_ROLES)}")

    if reasoning_effort is not None:
        _validate_effort(reasoning_effort)

    if sandbox is not None:
        if sandbox not in VALID_SANDBOXES:
            raise ValueError(
                f"Invalid sandbox '{sandbox}'. Must be one of: {', '.join(VALID_SANDBOXES)}"
            )
        if role in READ_ONLY_ROLES and sandbox != "read-only":
            raise ValueError(
                f"Role '{role}' is a discussion role and must stay 'read-only'."
            )

    if timeout_seconds is not None:
        _validate_timeout(timeout_seconds)

    path = get_user_config_path(config_path)
    if path == SHIPPED_CONFIG_PATH.resolve():
        raise ValueError("Cannot update the read-only shipped configuration; choose a separate user config path.")
    with _config_write_lock(path):
        raw = _read_json_file(path) if path.is_file() else {}

        roles = raw.setdefault("roles", {})
        role_entry = roles.setdefault(role, {})

        if model is not None:
            role_entry["model"] = model.strip() or "default"
        if reasoning_effort is not None:
            role_entry["reasoning_effort"] = reasoning_effort
        if sandbox is not None:
            role_entry["sandbox"] = sandbox
        if timeout_seconds is not None:
            role_entry["timeout_seconds"] = timeout_seconds
        if system_prompt is not None:
            if system_prompt.strip() == "":
                role_entry.pop("system_prompt", None)
            else:
                role_entry["system_prompt"] = system_prompt

        if not role_entry:
            roles.pop(role, None)
        if not roles:
            raw.pop("roles", None)

        fd, tmp_name = tempfile.mkstemp(prefix=".models.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    return {
        "config_path": str(path),
        "role": role,
        "updated_role_config": role_entry,
    }
