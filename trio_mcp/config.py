"""Role presets and optional TOML override loading (~/.trio-mcp/roles.toml)."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from pydantic import BaseModel

SUPPORTED_HARNESSES = ("claude", "codex", "agy")


class RoleConfig(BaseModel):
    """Execution profile for a logical collaboration role."""

    harness: str
    effort: str | None = None
    model: str | None = None
    timeout_sec: int = 300
    clean_context: bool = False
    use_worktree: bool = False


DEFAULT_ROLES: dict[str, RoleConfig] = {
    "strategist": RoleConfig(
        harness="agy",
        effort="medium",
        timeout_sec=600,
        clean_context=True,
    ),
    "coder": RoleConfig(
        harness="codex",
        effort="xhigh",
        timeout_sec=1800,
        use_worktree=True,
    ),
    "reviewer": RoleConfig(
        harness="codex",
        effort="high",
        timeout_sec=1800,
        clean_context=False,
    ),
    "architect": RoleConfig(
        harness="claude",
        effort="high",
        timeout_sec=1800,
        clean_context=False,
    ),
}


def _merge_toml_file(roles: dict[str, RoleConfig], path: Path) -> None:
    if not path.is_file():
        return
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    section = data.get("roles", data)
    if not isinstance(section, dict):
        return
    for name, raw_cfg in section.items():
        if not isinstance(raw_cfg, dict):
            continue
        key = str(name).strip().lower()
        base = roles.get(key)
        merged = base.model_dump() if base else {}
        merged.update({k: v for k, v in raw_cfg.items() if v is not None})
        if "harness" not in merged:
            continue
        merged["harness"] = str(merged["harness"]).strip().lower()
        roles[key] = RoleConfig(**merged)


def load_roles(repo_root: Path | None = None) -> dict[str, RoleConfig]:
    """Load default roles merged with ~/.trio-mcp/roles.toml and <repo>/.trio/roles.toml."""
    roles = {k: v.model_copy() for k, v in DEFAULT_ROLES.items()}
    _merge_toml_file(roles, Path.home() / ".trio-mcp" / "roles.toml")
    if repo_root is not None:
        _merge_toml_file(roles, Path(repo_root) / ".trio" / "roles.toml")
    return roles


def repo_settings(repo_root: Path) -> dict:
    path = repo_root / ".trio" / "roles.toml"
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def setting_section(data: dict, name: str) -> dict:
    section = data.get(name, {})
    if not isinstance(section, dict):
        raise ValueError(f"[{name}] in .trio/roles.toml must be a table.")
    return section


def bool_default(name: str, configured: bool = False) -> bool:
    value = os.environ.get(f"TRIO_{name.upper()}")
    if value is None:
        if not isinstance(configured, bool):
            raise ValueError(f"{name} in .trio/roles.toml must be a boolean.")
        return configured
    value = value.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"TRIO_{name.upper()} must be a boolean.")


def allow_write_default(settings: dict, harness: str) -> bool:
    default = setting_section(settings, "dispatch").get("allow_unsandboxed_write", harness in {"claude", "agy"})
    harness_config = setting_section(setting_section(settings, "harnesses"), harness)
    return bool_default("allow_unsandboxed_write", harness_config.get("allow_unsandboxed_write", default))


def snapshot_limit(settings: dict) -> int:
    configured = setting_section(settings, "dispatch").get("snapshot_max_mb", 200)
    value = os.environ.get("TRIO_SNAPSHOT_MAX_MB", configured)
    if isinstance(value, str):
        value = int(value) if value.isascii() and value.isdecimal() else None
    if type(value) is not int or value < 0:
        raise ValueError("snapshot_max_mb must be a non-negative integer.")
    return value * 1024 * 1024


def resolve_target(
    to: str | None,
    role: str | None,
    repo_root: Path | None = None,
) -> tuple[str, str | None, RoleConfig]:
    """Resolve (harness_name, normalized_role_name, RoleConfig) from explicit target and/or role."""
    roles = load_roles(repo_root)
    norm_role = role.strip().lower() if role and role.strip() else None
    norm_to = to.strip().lower() if to and to.strip() else None

    if norm_role:
        if norm_role not in roles:
            raise ValueError(f"Unknown role '{norm_role}'. Available: {', '.join(sorted(roles))}")
        cfg = roles[norm_role].model_copy()
        if norm_to:
            if norm_to not in SUPPORTED_HARNESSES:
                raise ValueError(
                    f"Unsupported harness '{norm_to}'. Supported: {', '.join(SUPPORTED_HARNESSES)}"
                )
            cfg.harness = norm_to
        if cfg.harness not in SUPPORTED_HARNESSES:
            raise ValueError(
                f"Role '{norm_role}' points to unsupported harness '{cfg.harness}'."
            )
        return cfg.harness, norm_role, cfg

    if norm_to:
        if norm_to not in SUPPORTED_HARNESSES:
            raise ValueError(
                f"Unsupported harness '{norm_to}'. Supported: {', '.join(SUPPORTED_HARNESSES)}"
            )
        return norm_to, None, RoleConfig(harness=norm_to)

    raise ValueError("Specify at least one of 'role' or 'to'.")
