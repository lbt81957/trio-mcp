"""Run a host acceptance command and contain its subprocesses."""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path

from trio_mcp._subprocess import CREATE_NO_WINDOW
from trio_mcp.adapters.process import build_clean_env
from trio_mcp.store import AcceptanceResult


ACCEPTANCE_FAILED = "acceptance_failed"

def _split_command(cmd: str, *, windows: bool = os.name == "nt") -> list[str]:
    if not windows:
        return shlex.split(cmd)
    return [
        token[1:-1] if len(token) >= 2 and token[0] in {'"', "'"} and token[-1] == token[0] else token
        for token in shlex.split(cmd, posix=False)
    ]


def acceptance_args(cmd: str | list[str]) -> list[str]:
    args = _split_command(cmd) if isinstance(cmd, str) else cmd
    if not isinstance(args, list) or any(not isinstance(arg, str) or "\0" in arg for arg in args):
        raise ValueError("Acceptance cmd must be a command string or an array of strings.")
    if args and not args[0].strip():
        raise ValueError("Acceptance command needs an executable.")
    return args


def _host_command(args: list[str], cwd: Path, repo_root: Path) -> tuple[list[str], dict[str, str]]:
    env = build_clean_env()
    for key in list(env):
        if key.upper().startswith(("GIT_", "LD_", "DYLD_", "PYTHON")) or key.upper() in {
            "BASH_ENV", "ENV", "NODE_OPTIONS", "NODE_PATH", "PERL5OPT", "PERL5LIB", "RUBYOPT", "RUBYLIB",
        }:
            del env[key]
    env.update(PYTHONIOENCODING="utf-8", NoDefaultCurrentDirectoryInExePath="1")
    cwd = cwd.resolve()
    repo_root = repo_root.resolve()
    search = []
    venv_scripts = None
    scripts_name, python_name = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
    for name in (".venv", "venv"):
        venv = (repo_root / name).resolve()
        scripts = (venv / scripts_name).resolve()
        python = scripts / python_name
        if (
            not repo_root.is_relative_to(cwd) and not venv.is_relative_to(cwd) and not scripts.is_relative_to(cwd)
            and python.is_file() and not python.resolve().is_relative_to(cwd)
        ):
            venv_scripts = scripts
            search.append(str(scripts))
            env["VIRTUAL_ENV"] = str(venv)
            break
    for entry in env.get("PATH", os.defpath).split(os.pathsep):
        directory = Path(entry)
        if directory.is_absolute() and not directory.resolve().is_relative_to(cwd):
            search.append(str(directory.resolve()))
    env["PATH"] = os.pathsep.join(search)

    executable = Path(args[0])
    if os.name == "nt" and executable.suffix.lower() in {".cmd", ".bat"}:
        raise ValueError("Windows .cmd/.bat batch wrappers are not supported by accept_cmd. Use an executable directly.")
    if executable.is_absolute():
        candidates = [executable]
    elif executable.name == args[0] and not executable.drive:
        candidates = [Path(directory) / executable for directory in search]
    else:
        raise ValueError("Use a PATH executable name or an absolute host executable for acceptance.")
    for candidate in candidates:
        # A qualified path prevents Windows which/CreateProcess from consulting the process cwd.
        found = shutil.which(str(candidate), path=str(candidate.parent))
        if found:
            found_path = Path(found)
            resolved = found_path.resolve()
            if resolved.is_relative_to(cwd):
                continue
            if os.name == "nt" and resolved.suffix.lower() in {".cmd", ".bat"}:
                raise ValueError("Windows .cmd/.bat batch wrappers are not supported by accept_cmd. Use an executable directly.")
            if os.name == "nt" and resolved.suffix.lower() not in {".exe", ".com"}:
                continue
            # Python needs the venv path even when bin/python is a symlink to the base interpreter.
            executable_path = found_path if found_path.parent.resolve() == venv_scripts else resolved
            return [str(executable_path), *args[1:]], env
    raise ValueError(f"Acceptance executable {args[0]!r} was not found outside the worker directory.")


# The bootstrap waits until it is assigned to a job before it can start the command.
# Isolated Python startup also avoids importing code from the checkout into the bootstrap.
_WINDOWS_BOOTSTRAP = (
    "import subprocess, sys\n"
    "if sys.stdin.buffer.read(1) != b'1': sys.exit(125)\n"
    "sys.exit(subprocess.call(sys.argv[2:], cwd=sys.argv[1], stdin=subprocess.DEVNULL,\n"
    "                         creationflags=subprocess.CREATE_NO_WINDOW))"
)


@contextmanager
def _windows_job():
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class Accounting(ctypes.Structure):
        _fields_ = [
            ("Times", ctypes.c_int64 * 4), ("PageFaults", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD), ("ActiveProcesses", wintypes.DWORD),
            ("TerminatedProcesses", wintypes.DWORD),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.QueryInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
    )
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        yield kernel, job, Accounting
    finally:
        kernel.CloseHandle(job)

def _run_windows(argv: list[str], cwd: Path, env: dict[str, str], output, timeout: int) -> int:
    import ctypes

    with _windows_job() as (kernel, job, Accounting):
        interpreter = Path(sys.executable).resolve()
        with subprocess.Popen(
            [str(interpreter), "-I", "-S", "-c", _WINDOWS_BOOTSTRAP, str(cwd), *argv],
            cwd=interpreter.parent, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT, env=env,
            creationflags=CREATE_NO_WINDOW,
        ) as proc:
            if not kernel.AssignProcessToJobObject(job, int(proc._handle)):
                proc.stdin.close()
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                proc.stdin.write(b"1")
                proc.stdin.close()
                return proc.wait(timeout=timeout)
            finally:
                # Terminate even on normal exit, when the command may have left descendants behind.
                if not kernel.TerminateJobObject(job, 124):
                    raise RuntimeError(f"Could not terminate acceptance job: {ctypes.WinError(ctypes.get_last_error())}")
                accounting = Accounting()
                while True:
                    if not kernel.QueryInformationJobObject(job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
                        raise RuntimeError(f"Could not confirm acceptance stopped: {ctypes.WinError(ctypes.get_last_error())}")
                    if not accounting.ActiveProcesses:
                        break
                    time.sleep(0.01)


def _run_posix(argv: list[str], cwd: Path, env: dict[str, str], output, timeout: int) -> int:
    with subprocess.Popen(
        argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, env=env,
        start_new_session=True,
    ) as proc:
        try:
            return proc.wait(timeout=timeout)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError as exc:
                proc.kill()
                raise RuntimeError(f"Could not terminate acceptance process group: {exc}") from exc
            proc.wait()
            _wait_for_posix_group(proc.pid)


def _wait_for_posix_group(group: int) -> None:
    # Descendants are not children of Trio. Inspect the group after SIGKILL so
    # lingering zombies do not keep a finished command running indefinitely.
    while True:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return
        except OSError as exc:
            raise RuntimeError(f"Could not verify that the acceptance process group stopped: {exc}") from exc
        ps = next((path for path in ("/bin/ps", "/usr/bin/ps") if os.path.isfile(path)), None)
        if ps is None:
            raise RuntimeError("Could not verify that the acceptance process group stopped: ps is unavailable.")
        try:
            result = subprocess.run(
                [ps, "-A", "-o", "pgid=", "-o", "stat="], cwd=Path(ps).parent, capture_output=True, check=False,
            )
        except OSError as exc:
            raise RuntimeError(f"Could not verify that the acceptance process group stopped: {exc}") from exc
        if result.returncode:
            raise RuntimeError("Could not verify that the acceptance process group stopped.")
        for line in result.stdout.splitlines():
            columns = line.split()
            if len(columns) == 2 and columns[0] == str(group).encode() and columns[1][:1] not in {b"Z", b"X"}:
                break
        else:
            return
        time.sleep(0.01)


def run_acceptance(cmd: str | list[str], cwd: Path, timeout: int, repo_root: Path) -> AcceptanceResult:
    with tempfile.TemporaryFile() as output:
        try:
            argv, env = _host_command(acceptance_args(cmd), cwd, repo_root)
            run = _run_windows if os.name == "nt" else _run_posix
            exit_code = run(argv, cwd, env, output, timeout)
        except subprocess.TimeoutExpired:
            exit_code = 124
            output.seek(0, os.SEEK_END)
            output.write(f"\nTrio acceptance timed out after {timeout} seconds.\n".encode("utf-8"))
        except (OSError, ValueError) as exc:
            exit_code = 1
            output.write(f"{exc}\n".encode("utf-8"))
        output.seek(0)
        tail = b"".join(deque(output, maxlen=50)).decode("utf-8", "replace")
    return AcceptanceResult(cmd=cmd, exit_code=exit_code, tail=tail)
