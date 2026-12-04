"""User and repository defaults keyed by mode and harness."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from pydantic import BaseModel, Field

SUPPORTED_HARNESSES = ("codex", "claude", "agy")
MODES = ("ask", "review", "dispatch")
MAX_SYNC_WAIT_SEC = 50


class RunDefaults(BaseModel):
    effort: str = "high"
    model: str | None = None
    timeout_sec: int = Field(default=1800, gt=0)
    clean_context: bool = False


_DEFAULTS = {
    ("dispatch", "codex"): {"effort": "xhigh"},
    ("ask", "agy"): {"effort": "medium", "timeout_sec": 600, "clean_context": True},
}


def _read(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _merge(base: dict, overrides: dict) -> dict:
    merged = base | overrides
    for key in base.keys() & overrides.keys():
        if isinstance(base[key], dict) and isinstance(overrides[key], dict):
            merged[key] = _merge(base[key], overrides[key])
    return merged


def load_settings(repo_root: Path) -> dict:
    return _merge(
        _read(Path.home() / ".trio-mcp" / "roles.toml"),
        _read(repo_root / ".trio" / "roles.toml"),
    )


def setting_section(data: dict, name: str) -> dict:
    section = data.get(name, {})
    if not isinstance(section, dict):
        raise ValueError(f"{name} in roles.toml must be a table.")
    return section


def run_defaults(settings: dict, mode: str, harness: str) -> RunDefaults:
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError(f"Unsupported harness '{harness}'. Supported: {', '.join(SUPPORTED_HARNESSES)}")
    overrides = setting_section(setting_section(settings, mode), harness)
    return RunDefaults.model_validate(_DEFAULTS.get((mode, harness), {}) | overrides)


def _boolean(name: str, value: bool) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} in roles.toml must be a boolean.")
    return value


def auto_gc_enabled(settings: dict) -> bool:
    return _boolean("auto_gc", settings.get("auto_gc", True))


def sync_wait_seconds(settings: dict) -> int:
    value = settings.get("sync_wait_sec", MAX_SYNC_WAIT_SEC)
    if type(value) is not int or value < 0:
        raise ValueError("sync_wait_sec must be a non-negative integer.")
    return min(value, MAX_SYNC_WAIT_SEC)


def allow_write_default(settings: dict, harness: str) -> bool:
    value = os.environ.get("TRIO_ALLOW_UNSANDBOXED_WRITE")
    if value is not None:
        value = value.strip().lower()
        if value in {"1", "true", "yes", "on"}:
            return True
        if value in {"0", "false", "no", "off"}:
            return False
        raise ValueError("TRIO_ALLOW_UNSANDBOXED_WRITE must be a boolean.")
    dispatch = setting_section(settings, "dispatch")
    default = dispatch.get("allow_unsandboxed_write", harness in {"claude", "agy"})
    # Honor existing repository opt-outs from Windows writes.
    legacy = setting_section(setting_section(settings, "harnesses"), harness)
    default = legacy.get("allow_unsandboxed_write", default)
    override = setting_section(dispatch, harness).get("allow_unsandboxed_write", default)
    return _boolean("allow_unsandboxed_write", override)


def snapshot_limit(settings: dict) -> int:
    configured = setting_section(settings, "dispatch").get("snapshot_max_mb", 200)
    value = os.environ.get("TRIO_SNAPSHOT_MAX_MB", configured)
    if isinstance(value, str):
        value = int(value) if value.isascii() and value.isdecimal() else None
    if type(value) is not int or value < 0:
        raise ValueError("snapshot_max_mb must be a non-negative integer.")
    return value * 1024 * 1024
