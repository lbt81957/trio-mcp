"""Windows-hardened subprocess execution for official AI CLIs."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

STRIPPED_ENV_KEYS = {
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_CODE_PARENT_PID",
}
SOURCE_ROOT = Path(__file__).resolve().parents[2]
ORIGINAL_PYTHONPATH = "TRIO_ORIGINAL_PYTHONPATH"


@dataclass
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    duration_sec: float
    stdout_log: Path | None = None
    stderr_log: Path | None = None
    timed_out: bool = False


def build_clean_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a clean child env stripping nested host agent variables and enforcing UTF-8."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in STRIPPED_ENV_KEYS or k.startswith("ANTIGRAVITY_"):
            continue
        env[k] = v
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)
    env.pop(ORIGINAL_PYTHONPATH, None)
    python_path = env.get("PYTHONPATH")
    if python_path is not None:
        entries = python_path.split(os.pathsep)
        filtered = [entry for entry in entries if not entry or Path(os.path.normpath(entry)) != SOURCE_ROOT]
        if filtered != entries:
            if filtered:
                env["PYTHONPATH"] = os.pathsep.join(filtered)
            else:
                env.pop("PYTHONPATH")
    return env


_NPM_SHIM_RE = re.compile(r'"%(?:~)?dp0%[\\/]+([^"]+\.(?:[cm]?js))"\s+%\*', re.IGNORECASE)


def _unwrap_npm_cmd_shim(cmd_path: Path) -> tuple[str, Path] | None:
    """Resolve an npm-generated .cmd/.bat shim directly to (node_exe, js_entrypoint)."""
    if os.name != "nt":
        return None
    try:
        text = cmd_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _NPM_SHIM_RE.search(text)
    if not match:
        return None
    rel_js = match.group(1).replace("\\", os.sep).replace("/", os.sep).lstrip(os.sep)
    js_path = (cmd_path.parent / rel_js).resolve()
    if not js_path.is_file():
        return None
    sibling_node = cmd_path.parent / "node.exe"
    node_exe = str(sibling_node) if sibling_node.is_file() else (shutil.which("node") or shutil.which("node.exe"))
    if not node_exe:
        return None
    return node_exe, js_path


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
            unwrapped = _unwrap_npm_cmd_shim(sibling_cmd)
            if unwrapped:
                node_exe, js_path = unwrapped
                return [node_exe, str(js_path), *args], str(js_path)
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
        unwrapped = _unwrap_npm_cmd_shim(found_path)
        if unwrapped:
            node_exe, js_path = unwrapped
            return [node_exe, str(js_path), *args], str(js_path)
        return ["cmd.exe", "/c", found, *args], found
    return [found, *args], found


def terminate_process_group(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=False,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if proc.poll() is None:
        proc.kill()


def _windows_batch_command(argv: list[str], env: dict[str, str]) -> str:
    # Expand literal arguments once, inside quotes, with delayed expansion disabled.
    references = []
    for index, arg in enumerate(argv[2:]):
        if any(char in arg for char in '"\r\n'):
            raise ValueError("A Windows batch launcher argument contains a quote or newline.")
        key = f"TRIO_MCP_BATCH_ARG_{index}"
        env[key] = arg
        references.append(f'"%{key}%"')
    command = " ".join(references)
    return f'cmd.exe /d /v:off /s /c "{command}"'


def run_cli_subprocess(
    *,
    argv: list[str],
    cwd: Path | None = None,
    stdin_text: str | None = None,
    timeout_sec: int = 300,
    logs_dir: Path | None = None,
    run_id: str | None = None,
    extra_env: dict[str, str] | None = None,
    strip_env_prefixes: tuple[str, ...] = (),
) -> ProcessResult:
    """Run a CLI subprocess with stdin prompt passing and separated stdout/stderr logs."""
    start = time.monotonic()
    rc, stdout, stderr = -1, "", ""
    timed_out = False
    stdout_log_path = stderr_log_path = None
    if logs_dir is not None and run_id is not None:
        logs_dir.mkdir(parents=True, exist_ok=True)
        stdout_log_path = logs_dir / f"{run_id}.stdout.log"
        stderr_log_path = logs_dir / f"{run_id}.stderr.log"
    if cwd is None or not Path(cwd).is_dir():
        stderr = f"[trio-mcp] Working directory does not exist or is not a directory: {cwd}"
        if stdout_log_path and stderr_log_path:
            stdout_log_path.write_bytes(b"")
            stderr_log_path.write_text(stderr, encoding="utf-8")
    else:
        # File-backed streams let us collect output even if a descendant keeps its handles open.
        with (
            tempfile.TemporaryFile() as stdin_file,
            (stdout_log_path.open("w+b", buffering=0) if stdout_log_path else tempfile.TemporaryFile()) as stdout_file,
            (stderr_log_path.open("w+b", buffering=0) if stderr_log_path else tempfile.TemporaryFile()) as stderr_file,
        ):
            if stdin_text is not None:
                stdin_file.write(stdin_text.encode("utf-8"))
                stdin_file.flush()
                stdin_file.seek(0)
            env = {
                key: value for key, value in build_clean_env(extra_env).items()
                if not key.upper().startswith(strip_env_prefixes)
            }
            command = _windows_batch_command(argv, env) if os.name == "nt" and argv[:2] == ["cmd.exe", "/c"] else argv
            try:
                proc = subprocess.Popen(
                    command,
                    cwd=str(cwd),
                    stdin=stdin_file,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    env=env,
                    creationflags=CREATE_NO_WINDOW,
                    start_new_session=os.name != "nt",
                )
            except OSError as exc:
                stderr = f"[trio-mcp] Could not start {argv[0]} in {cwd}: {exc}"
            else:
                try:
                    rc = proc.wait(timeout=timeout_sec)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    terminate_process_group(proc)
                    stderr = f"[trio-mcp] Process timed out after {timeout_sec}s"
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        stderr += " and did not exit after termination"

            if stderr:
                stderr_file.seek(0, os.SEEK_END)
                stderr_file.write(("\n" + stderr + "\n").encode("utf-8"))
                stderr_file.flush()
            stdout_file.seek(0)
            stdout = stdout_file.read().decode("utf-8", errors="replace")
            stderr_file.seek(0)
            stderr = stderr_file.read().decode("utf-8", errors="replace")
    duration = time.monotonic() - start

    return ProcessResult(
        returncode=rc,
        stdout=stdout,
        stderr=stderr,
        duration_sec=duration,
        stdout_log=stdout_log_path,
        stderr_log=stderr_log_path,
        timed_out=timed_out,
    )
