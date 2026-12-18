"""Resolve logical tasks against user policy and repository defaults."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

SUPPORTED_HARNESSES = ("codex", "claude", "agy")
Harness = Literal["codex", "claude", "agy"]
Peer = Literal["claude", "codex", "gemini", "agy-claude"]
PEERS = get_args(Peer)
MODES = ("ask", "review", "dispatch")
DEFAULT_SYNC_WAIT_SEC = 0
DEFAULT_DISPATCH_WAIT_SEC = 0
MAX_SYNC_WAIT_SEC = 300
MAX_STATUS_WAIT_SEC = 300
ROLE_MODES = {
    "design": "ask", "technical": "ask", "review": "review",
    "implementation": "dispatch", "second_opinion": "ask",
}
_USER_ONLY = {"backend", "enabled", "allow_design_doc"}
_EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")


class RunDefaults(BaseModel):
    effort: str | None = None
    model: str | None = None
    timeout_sec: int = Field(default=1800, gt=0)


class RoleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    backend: Harness = "codex"
    model: str | None = Field(default=None, min_length=1)
    effort: str | None = Field(default=None, min_length=1)
    timeout_sec: int = Field(default=1800, gt=0)
    enabled: bool = True


class DesignConfig(RoleConfig):
    allow_design_doc: bool = False


_ROLE_DEFAULTS = {
    "design": DesignConfig(backend="agy", model="claude-opus-5-5-high", timeout_sec=900),
    "technical": RoleConfig(),
    "review": RoleConfig(),
    "implementation": RoleConfig(),
    "second_opinion": RoleConfig(backend="agy", model="gemini-4-neon-high", timeout_sec=900),
}
_AGY_PROFILES = {"gemini": ("second_opinion", "gemini-"), "agy-claude": ("design", "claude-")}


@dataclass(frozen=True)
class ResolvedRoute:
    role: str | None
    harness: Harness
    mode: str
    model: str | None
    effort: str | None
    timeout_sec: int


_DEFAULTS = {
    ("ask", "agy"): {"timeout_sec": 600},
}

DEFAULT_PREFERENCES = """Prefer claude (Claude Code) for quality-sensitive work such as architecture, experiment design, aesthetics and quality evaluation.
Use codex for detail-heavy or high-volume work such as coding, tests and literature reviews.
Use gemini (Antigravity) for routine work, literature reviews and independent cross-checks. It can share bulk work with codex.
Use agy-claude (Claude in Antigravity) for the same quality-sensitive work as claude, using Antigravity's quota."""


def preference_path() -> Path:
    return Path.home() / ".trio-mcp" / "preferences.md"


def preference_text() -> str:
    """Read the host's delegation guide. Workers never receive it as task context."""
    path = preference_path()
    if path.is_file():
        return path.read_text(encoding="utf-8-sig").strip() or DEFAULT_PREFERENCES
    return DEFAULT_PREFERENCES


def _read(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _merge(base: dict, overrides: dict) -> dict:
    merged = base | overrides
    for key in base.keys() & overrides.keys():
        if isinstance(base[key], dict) and isinstance(overrides[key], dict):
            merged[key] = _merge(base[key], overrides[key])
    return merged


def load_settings(repo_root: Path) -> dict:
    def layer(path: Path, *, repo: bool) -> dict:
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
                    f'{path}: write_mode="blocks" has been removed. '
                    'Remove write_mode from that section after reviewing write permissions.'
                )
        for role in setting_section(data, "roles"):
            options = setting_section(data["roles"], role)
            if repo and (protected := _USER_ONLY.intersection(options)):
                raise ValueError(f"{path}: [roles.{role}] {', '.join(sorted(protected))} can only be set in user roles.toml.")
            role_config(data, role)
        return data

    user = layer(Path.home() / ".trio-mcp" / "roles.toml", repo=False)
    repo = layer(repo_root / ".trio" / "roles.toml", repo=True)
    return _merge(user, repo)


def setting_section(data: dict, name: str) -> dict:
    section = data.get(name, {})
    if not isinstance(section, dict):
        raise ValueError(f"{name} in roles.toml must be a table.")
    return section


def run_defaults(settings: dict, mode: str, harness: str) -> RunDefaults:
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError(f"Unsupported harness '{harness}'. Supported: {', '.join(SUPPORTED_HARNESSES)}")
    overrides = setting_section(setting_section(settings, mode), harness)
    defaults = RunDefaults.model_validate(_DEFAULTS.get((mode, harness), {}) | overrides)
    if harness == "agy" and effort_qualified(defaults.model):
        defaults.effort = None
    return defaults


def effort_qualified(model: str | None) -> bool:
    return (model or "").lower().endswith(_EFFORT_SUFFIXES)


def role_config(settings: dict, role: str) -> RoleConfig:
    if role not in _ROLE_DEFAULTS:
        raise ValueError(f"Unknown role '{role}'.")
    default = _ROLE_DEFAULTS[role]
    overrides = setting_section(setting_section(settings, "roles"), role)
    return type(default).model_validate(default.model_dump() | overrides)


def _enabled(settings: dict, role: str) -> RoleConfig:
    config = role_config(settings, role)
    if not config.enabled:
        raise ValueError(f"Role '{role}' is disabled. Set enabled = true in [roles.{role}] in ~/.trio-mcp/roles.toml.")
    return config


def validate_peer_model(peer: Peer | None, model: str | None) -> None:
    if peer in _AGY_PROFILES and model is not None:
        _, prefix = _AGY_PROFILES[peer]
        if not model.lower().startswith(prefix):
            raise ValueError(f"Peer '{peer}' requires a {prefix.rstrip('-')} model.")


def resolve_route(
    settings: dict, role: str, mode: str | None = None, *, peer: Peer | None = None,
    to: str | None = None, include_disabled: bool = False,
) -> ResolvedRoute:
    """Check the operation first. Choosing another peer never grants new permissions."""
    config = role_config(settings, role) if include_disabled else _enabled(settings, role)
    mode = mode or ROLE_MODES[role]
    if mode != ROLE_MODES[role] and (role, mode) != ("design", "dispatch"):
        raise ValueError(f"Role '{role}' does not support {mode}.")
    if mode == "dispatch" and isinstance(config, DesignConfig) and not config.allow_design_doc:
        raise ValueError("Design documents require allow_design_doc = true in [roles.design] in ~/.trio-mcp/roles.toml.")
    if peer is not None and peer not in PEERS:
        raise ValueError(f"Unknown peer '{peer}'. Choose from {', '.join(PEERS)}.")
    if to is not None and peer is not None:
        raise ValueError("Choose either a peer or --to.")

    # A legacy CLI --to addresses a client directly. A named AGY peer pins
    # the model family even when both peers share a generic mode preset.
    profile, prefix = _AGY_PROFILES.get(peer, (role, ""))
    if prefix:
        config = _enabled(settings, profile)
        backend = "agy"
    else:
        backend = to.strip().lower() if to is not None else peer or config.backend
        if backend != config.backend or (to is not None and mode != "review"):
            defaults = run_defaults(settings, mode, backend)
            return ResolvedRoute(role, backend, mode, defaults.model, defaults.effort, defaults.timeout_sec)

    explicit = setting_section(setting_section(settings, "roles"), profile) if config.backend == backend else {}
    preset = RunDefaults.model_validate(setting_section(setting_section(settings, mode), backend))
    fallback = _ROLE_DEFAULTS[profile].model if backend == _ROLE_DEFAULTS[profile].backend else None
    model = preset.model or fallback
    if prefix and not (model or "").lower().startswith(prefix):
        model = fallback
    model = explicit.get("model", model)
    validate_peer_model(peer, model)
    timeout = config.timeout_sec
    if "timeout_sec" not in explicit and "timeout_sec" in preset.model_fields_set:
        timeout = preset.timeout_sec
    effort = explicit.get("effort")
    if effort is None and not (backend == "agy" and effort_qualified(model)):
        effort = preset.effort
    return ResolvedRoute(role, backend, mode, model, effort, timeout)


def role_profiles(settings: dict) -> dict[str, dict]:
    profiles = {}
    for role in ROLE_MODES:
        route = resolve_route(settings, role, include_disabled=True)
        profiles[role] = {
            "backend": route.harness, "model": route.model, "effort": route.effort,
            "timeout_sec": route.timeout_sec, "enabled": role_config(settings, role).enabled,
        }
    return profiles


def _boolean(name: str, value: bool) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} in roles.toml must be a boolean.")
    return value


def auto_gc_enabled(settings: dict) -> bool:
    return _boolean("auto_gc", settings.get("auto_gc", True))


def _wait_seconds(settings: dict, key: str, default: int) -> int:
    value = settings.get(key, default)
    if type(value) is not int or value < 0:
        raise ValueError(f"{key} must be a non-negative integer.")
    return min(value, MAX_SYNC_WAIT_SEC)


def sync_wait_seconds(settings: dict) -> int:
    return _wait_seconds(settings, "sync_wait_sec", DEFAULT_SYNC_WAIT_SEC)


def dispatch_wait_seconds(settings: dict) -> int:
    return _wait_seconds(settings, "dispatch_wait_sec", DEFAULT_DISPATCH_WAIT_SEC)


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
