"""Hide console windows when spawning cmd/powershell on Windows."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any, Dict, List, Mapping, Optional, Sequence

# Read by the loader of a one-file build (PyInstaller 6.9 and later).
RESET_ENV_NAME = "PYINSTALLER_RESET_ENVIRONMENT"


def independent_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Environment for starting a copy of this program that outlives the caller.

    A one-file build takes a process started from its own executable for a
    helper of the running copy. The helper shares the caller's unpacked files,
    which the caller removes when it exits; a helper still using them blocks
    that clean-up, and Windows then shows the caller's "Failed to remove
    temporary directory" warning. With this variable set the new process
    unpacks its own files instead. The loader removes the variable again, and
    it means nothing to a source checkout.
    """
    env = dict(os.environ if base is None else base)
    if getattr(sys, "frozen", False):
        env[RESET_ENV_NAME] = "1"
    return env


def no_window_creationflags() -> int:
    """Hide the console for a command we wait on (and whose output we capture)."""
    if sys.platform != "win32":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def hidden_creationflags() -> int:
    """Hide the console and detach — for fire-and-forget background processes."""
    flags = no_window_creationflags()
    if sys.platform != "win32":
        return flags
    flags |= getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    return flags


def hidden_console_creationflags() -> int:
    """Hide the console but keep one — for PowerShell or cmd left running in the background.

    ``hidden_creationflags`` gives the new process no console at all, and
    Windows PowerShell started that way does not run its script. The update
    helper was started like that up to 1.5.39 and never ran.
    """
    flags = no_window_creationflags()
    if sys.platform != "win32":
        return flags
    flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    return flags


def hidden_startupinfo() -> Optional[Any]:
    if sys.platform != "win32":
        return None
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0  # SW_HIDE
    return startup


def popen_hidden(
    cmd: Sequence[str],
    *,
    stdin=None,
    stdout=None,
    stderr=None,
    close_fds: bool = True,
    console: bool = False,
    **extra: Any,
) -> subprocess.Popen:
    """Start a background process with nothing on screen.

    ``console=True`` is for console programs (PowerShell, cmd): they get a
    hidden console instead of none.
    """
    kwargs: Dict[str, Any] = {
        "stdin": stdin if stdin is not None else subprocess.DEVNULL,
        "stdout": stdout if stdout is not None else subprocess.DEVNULL,
        "stderr": stderr if stderr is not None else subprocess.DEVNULL,
        "close_fds": close_fds,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = hidden_console_creationflags() if console else hidden_creationflags()
        kwargs["startupinfo"] = hidden_startupinfo()
    kwargs.update(extra)
    return subprocess.Popen(list(cmd), **kwargs)


def run_hidden(
    cmd: Sequence[str],
    *,
    timeout: Optional[float] = None,
    capture_output: bool = False,
    text: bool = False,
    check: bool = False,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    kwargs: Dict[str, Any] = {
        "timeout": timeout,
        "check": check,
    }
    if env is not None:
        kwargs["env"] = env
    if capture_output:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["stdin"] = subprocess.DEVNULL
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
    if text:
        kwargs["text"] = True
    if sys.platform == "win32":
        kwargs["creationflags"] = no_window_creationflags()
        kwargs["startupinfo"] = hidden_startupinfo()
    return subprocess.run(list(cmd), **kwargs)
