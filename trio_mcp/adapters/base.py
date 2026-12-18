"""Base models for harness health and multi-turn CLI results."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

from trio_mcp.adapters.process import ProcessResult


HOST_LIMIT = "host_limit"
# Match short host notices and specific API errors. Generic mentions of rate limits are ordinary output.
_LIMIT_PATTERNS = {
    "claude": r"(?:you(?:['’]ve| have)\s+)?hit (?:your |the )?(?:session|usage) limit|usage limit (?:reached|exceeded)|usage limit(?=\s*(?:$|[·:—-]|resets?\b))",
    "codex": r"(?:you(?:['’]ve| have)\s+)?hit (?:your |the )?usage limit|rate limit (?:reached|exceeded)|(?:usage|rate)_limit_(?:reached|exceeded)",
    "agy": r"RESOURCE_EXHAUSTED|quota (?:has been )?exceeded|(?:you exceeded your |exceeded (?:your |the ))(?:current )?quota",
}
_HTTP_LIMIT = r"(?:\b(?:http(?: status)?|status(?: code)?|api error)[:= ]+429\b|\b429\s+too many requests\b)"
_RESET_HINT = re.compile(r"\b(?:resets?|try again|retry[-_ ]after|retry in)\b", re.IGNORECASE)


def host_limit_error(
    harness: str, response: str, *, stderr: str = "", returncode: int | None = None, diagnostic: str = "",
    response_fallback: str = "",
) -> str | None:
    notice = _LIMIT_PATTERNS.get(harness)
    if notice is None:
        return None
    final = response.strip()
    candidate = final or response_fallback.strip()
    matches = []
    if len(candidate) < 400 and re.match(rf"(?:error:\s*)?(?:{notice}|{_HTTP_LIMIT})\b", candidate, re.IGNORECASE):
        matches.append(candidate)
    diagnostic_lines: tuple[str, ...] = ()
    if returncode or not final:
        diagnostic_lines = (*diagnostic.splitlines(), *stderr.splitlines())
        matches.extend(
            line.strip() for line in diagnostic_lines
            if re.search(rf"\b(?:{notice}|{_HTTP_LIMIT})\b", line, re.IGNORECASE)
        )
    if not matches and returncode != 429:
        return None
    message = next((line for line in matches if _RESET_HINT.search(line)), "")
    if not message:
        message = matches[0] if matches else "Host rate limit reached (exit code 429)."
        hint = next((line.strip() for line in diagnostic_lines if _RESET_HINT.match(line.strip())), "")
        if hint:
            message = f"{message[:400]}\n{hint}"
    return message[:800]


def process_error(name: str, result: ProcessResult, timeout_sec: int, diagnostic: str = "") -> str | None:
    if not result.returncode and not diagnostic:
        return None
    if result.timed_out:
        return f"{name} timed out after {timeout_sec}s"
    return diagnostic or f"{name} exited {result.returncode}: {(result.stderr or result.stdout)[:500]}"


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

    @classmethod
    def from_process(
        cls, name: str, result: ProcessResult, *, model: str | None, session_id: str | None,
        response_text: str, error: str | None, limit: str | None, usage: dict,
        cli_log: str | None = None, denied_actions: list[str] | None = None,
    ) -> TurnResult:
        return cls(
            adapter_name=name, ok=error is None, model=model, session_id=session_id,
            response_text=response_text, raw_error=error, error_code=HOST_LIMIT if limit else None,
            returncode=result.returncode, duration_sec=result.duration_sec, timed_out=result.timed_out,
            stdout_log=str(result.stdout_log) if result.stdout_log else None,
            stderr_log=str(result.stderr_log) if result.stderr_log else None,
            cli_log=cli_log, denied_actions=denied_actions or [], usage=usage,
        )
