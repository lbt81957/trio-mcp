"""User and repository defaults keyed by mode and harness."""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, Field

SUPPORTED_HARNESSES = ("codex", "claude", "agy")
MODES = ("ask", "review", "dispatch")
MAX_SYNC_WAIT_SEC = 50


class RunDefaults(BaseModel):
    effort: str | None = None
    model: str | None = None
    timeout_sec: int = Field(default=1800, gt=0)


_DEFAULTS = {
    ("ask", "agy"): {"timeout_sec": 600},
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
    settings = {}
    for path in (Path.home() / ".trio-mcp" / "roles.toml", repo_root / ".trio" / "roles.toml"):
        data = _read(path)
        # Validate each layer before merging: an override must never hide an old safety policy.
        if "harnesses" in data:
            raise ValueError(
                f"{path}: [harnesses] was removed. Move settings to [ask.<h>], [review.<h>], "
                "or [dispatch.<h>]; set [dispatch.<h>] allow_unsandboxed_write = false "
                "to preserve a write opt-out."
            )
        dispatch = setting_section(data, "dispatch")
        for section in (dispatch, *(value for value in dispatch.values() if isinstance(value, dict))):
            if section.get("write_mode") == "blocks":
                raise ValueError(
                    f'{path}: write_mode="blocks" has been removed. To switch explicitly to direct writes, '
                    'set write_mode = "direct" in that section, or remove write_mode after reviewing write permissions.'
                )
        settings = _merge(settings, data)
    return settings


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
    dispatch = setting_section(settings, "dispatch")
    default = dispatch.get("allow_unsandboxed_write", harness in {"claude", "agy"})
    override = setting_section(dispatch, harness).get("allow_unsandboxed_write", default)
    return _boolean("allow_unsandboxed_write", override)


def snapshot_limit(settings: dict) -> int:
    value = setting_section(settings, "dispatch").get("snapshot_max_mb", 200)
    if type(value) is not int or value < 0:
        raise ValueError("snapshot_max_mb must be a non-negative integer.")
    return value * 1024 * 1024
