"""Windows-hardened subprocess execution for official AI CLIs."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

STRIPPED_ENV_KEYS = {"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"}
STRIPPED_ENV_PREFIXES = ("ANTIGRAVITY_", "CLAUDE_CODE_")


@dataclass
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    duration_sec: float
    stdout_log: Path | None = None
    stderr_log: Path | None = None


def build_clean_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a clean child env stripping nested host agent variables and enforcing UTF-8."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in STRIPPED_ENV_KEYS or any(k.startswith(p) for p in STRIPPED_ENV_PREFIXES):
            continue
        env[k] = v
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)
    return env


def resolve_cli_command(binary_name: str, args: list[str]) -> tuple[list[str], str | None]:
    """Resolve Windows executables (.exe / .cmd / .ps1) respecting PATH order."""
    found = shutil.which(binary_name)
    if not found and os.name == "nt" and "." not in Path(binary_name).name:
        for ext in (".exe", ".cmd", ".bat", ".ps1"):
            found = shutil.which(f"{binary_name}{ext}")
            if found:
                break

    if not found:
        return [], None

    # On Windows, if shutil.which picked an extensionless POSIX shim (e.g. npm's `codex`),
    # prefer its sibling .exe / .cmd / .ps1 in the same directory.
    found_path = Path(found)
    if os.name == "nt" and found_path.suffix == "":
        for ext in (".exe", ".cmd", ".bat", ".ps1"):
            sib = found_path.with_suffix(ext)
            if sib.exists():
                found = str(sib)
                found_path = sib
                break

    lower = found.lower()
    if lower.endswith(".ps1"):
        sibling_cmd = found_path.with_suffix(".cmd")
        if sibling_cmd.exists():
            return ["cmd.exe", "/c", str(sibling_cmd), *args], str(sibling_cmd)
        return [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            found,
            *args,
        ], found
    if lower.endswith(".cmd") or lower.endswith(".bat"):
        return ["cmd.exe", "/c", found, *args], found
    return [found, *args], found


def run_cli_subprocess(
    *,
    argv: list[str],
    cwd: Path,
    stdin_text: str | None = None,
    timeout_sec: int = 300,
    logs_dir: Path | None = None,
    run_id: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> ProcessResult:
    """Run a CLI subprocess with stdin prompt passing and separated stdout/stderr logs."""
    env = build_clean_env(extra_env)
    start = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            input=stdin_text.encode("utf-8") if stdin_text is not None else None,
            env=env,
            capture_output=True,
            timeout=timeout_sec,
            check=False,
        )
        duration = time.monotonic() - start
        stdout = proc.stdout.decode("utf-8", errors="replace")
        stderr = proc.stderr.decode("utf-8", errors="replace")
        rc = proc.returncode
    except subprocess.TimeoutExpired as exc:
        duration = time.monotonic() - start
        stdout = (
            (exc.stdout or b"").decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr_raw = (
            (exc.stderr or b"").decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        stderr = f"{stderr_raw}\n[trio-mcp] Process timed out after {timeout_sec}s".strip()
        rc = -1

    stdout_log_path: Path | None = None
    stderr_log_path: Path | None = None
    if logs_dir is not None and run_id:
        logs_dir.mkdir(parents=True, exist_ok=True)
        stdout_log_path = logs_dir / f"{run_id}.stdout.log"
        stderr_log_path = logs_dir / f"{run_id}.stderr.log"
        stdout_log_path.write_text(stdout, encoding="utf-8")
        stderr_log_path.write_text(stderr, encoding="utf-8")

    return ProcessResult(
        returncode=rc,
        stdout=stdout,
        stderr=stderr,
        duration_sec=duration,
        stdout_log=stdout_log_path,
        stderr_log=stderr_log_path,
    )
