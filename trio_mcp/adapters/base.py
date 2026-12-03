"""Base models for harness health and multi-turn CLI results."""

from __future__ import annotations

from pydantic import BaseModel, Field


class AdapterHealth(BaseModel):
    name: str
    installed: bool
    binary_path: str | None = None
    version: str | None = None
    authenticated: bool = False
    auth_detail: str = ""


class TurnResult(BaseModel):
    adapter_name: str
    ok: bool
    model: str | None = None
    session_id: str | None = None
    response_text: str = ""
    raw_error: str | None = None
    error_code: str | None = None
    returncode: int | None = None
    duration_sec: float = 0.0
    stdout_log: str | None = None
    stderr_log: str | None = None
    cli_log: str | None = None
    denied_actions: list[str] = Field(default_factory=list)
    timed_out: bool = False
    usage: dict = Field(default_factory=dict)
