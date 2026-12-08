"""Temporary (branch check only): a one-file windowed app that runs the real in-app update step.

Built with the same loader as the app. Given a file URL and a size it calls
``gs_updater.apply_windows_update`` exactly as the app does, so the helper
script runs from an environment inherited from a one-file copy.

Switches, each undoing one thing so its effect can be seen:
  --no-reset        take the reset line out of the helper script (as up to 1.5.39)
  --flags console   launch the helper with a hidden console instead of none
  --linger N        stay alive N seconds after launching the helper, as the app
                    does while its "Update downloaded" box is open

The helper script is also given trace lines (GS_PROBE_HELPER_LOG) so the log
shows how far it got; they do not change what it does.
"""

import os
import subprocess
import sys
import time
import traceback


def _log(line: str) -> None:
    path = os.environ.get("GS_PROBE_LOG")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _traced(script: str, log_path: str) -> str:
    """The helper script with a trace line before each step."""
    quoted = "'" + log_path.replace("'", "''") + "'"

    def mark(expr: str) -> str:
        return f"Add-Content -LiteralPath {quoted} -Value ((Get-Date -Format 'HH:mm:ss.fff') + ' ' + {expr})\n"

    head = "$ErrorActionPreference = 'Stop'\n"
    if not script.startswith(head):
        raise RuntimeError("helper script does not start as expected")
    rest = script[len(head):]
    before = [
        (
            "while (Get-Process -Id $ownerPid",
            mark(
                "'waiting for the app, pid ' + $ownerPid + ', which is now: ' + "
                "[string](Get-Process -Id $ownerPid -ErrorAction SilentlyContinue | ForEach-Object { $_.ProcessName })"
            ),
        ),
        ("Get-Process -Name ", mark("'the app is gone; stopping copies'")),
        ("try {\n", mark("'copies stopped; copying'")),
        (
            "Start-Process -FilePath $target",
            mark("'copy step over; target is ' + (Get-Item -LiteralPath $target).Length + ' bytes; starting the daemon'"),
        ),
        ("Remove-Item -LiteralPath $source", mark("'daemon start issued'")),
    ]
    for anchor, line in before:
        if rest.count(anchor) != 1:
            raise RuntimeError("anchor not found once: %s" % anchor)
        rest = rest.replace(anchor, line + anchor)
    catch = "} catch {\n"
    if rest.count(catch) != 1:
        raise RuntimeError("catch block not found once")
    rest = rest.replace(catch, catch + "  " + mark("'COPY FAILED: ' + $_.Exception.Message"))
    trap = f"trap {{ Add-Content -LiteralPath {quoted} -Value ('ERROR ' + ($_ | Out-String)); break }}\n"
    return head + trap + mark("'helper started, pid ' + $PID") + rest


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 2 or args[0].startswith("--host-daemon"):
        _log("probe started with %r: the file was not swapped" % (args,))
        return 3
    try:
        import gs_updater
        from host_tuning import win_subprocess

        inherited = {k: v for k, v in os.environ.items() if k.startswith(("_PYI", "_MEI", "PYINSTALLER"))}
        _log("pid %d, exe %s" % (os.getpid(), sys.executable))
        _log("loader variables a helper would inherit: %r" % (inherited,))

        drop_reset = "--no-reset" in args
        helper_log = os.environ.get("GS_PROBE_HELPER_LOG", "")
        original = gs_updater.windows_update_script
        reset_line = "$env:PYINSTALLER_RESET_ENVIRONMENT = '1'\n"

        def build(*a, **k):
            script = original(*a, **k)
            if reset_line not in script:
                raise RuntimeError("reset line not found in the helper script")
            if drop_reset:
                script = script.replace(reset_line, "")
            return _traced(script, helper_log) if helper_log else script

        gs_updater.windows_update_script = build
        _log("helper script: %s the reset line" % ("without" if drop_reset else "with"))

        if "--flags" in args and args[args.index("--flags") + 1] == "console":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
            )
            win_subprocess.hidden_creationflags = lambda: flags
            _log("helper launch flags: hidden console (0x%08x)" % flags)
        else:
            _log("helper launch flags: as built (0x%08x)" % win_subprocess.hidden_creationflags())

        target = gs_updater.apply_windows_update({"browser_download_url": args[0], "size": int(args[1])})
        _log("helper launched for %s" % target)
        linger = float(args[args.index("--linger") + 1]) if "--linger" in args else 0.0
        if linger:
            time.sleep(linger)
            _log("closing after %.0f s" % linger)
        return 0
    except Exception:
        _log(traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
