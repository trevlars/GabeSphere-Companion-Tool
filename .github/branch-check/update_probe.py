"""Temporary (branch check only): a one-file windowed app that runs the real in-app update step.

Built with the same loader as the app. Given a file URL and a size it calls
``gs_updater.apply_windows_update`` exactly as the app does, so the helper
script runs from an environment inherited from a one-file copy, and is told
this program's process and its loader's.

Switches, each undoing one thing so its effect can be seen:
  --no-reset        take the reset line out of the helper script (as up to 1.5.39)
  --flags none      launch the helper with no console at all (as up to 1.5.39)
  --linger N        stay alive N seconds after launching the helper, as the app
                    does while its "Update downloaded" box is open

GS_PROBE_HELPER_LOG, when set, is where the helper keeps its log.
"""

import os
import sys
import time
import traceback


def _log(line: str) -> None:
    path = os.environ.get("GS_PROBE_LOG")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 2 or args[0].startswith("--"):
        _log("probe started with %r: the file was not swapped" % (args,))
        return 3
    try:
        import gs_updater
        from host_tuning import win_subprocess

        inherited = {k: v for k, v in os.environ.items() if k.startswith(("_PYI", "_MEI", "PYINSTALLER"))}
        _log("pid %d under loader %d, exe %s" % (os.getpid(), os.getppid(), sys.executable))
        _log("loader variables a helper would inherit: %r" % (inherited,))

        drop_reset = "--no-reset" in args
        helper_log = os.environ.get("GS_PROBE_HELPER_LOG", "")
        original = gs_updater.windows_update_script
        reset_line = "$env:PYINSTALLER_RESET_ENVIRONMENT = '1'\n"

        def build(*a, **k):
            if helper_log:
                k["log_path"] = helper_log
            script = original(*a, **k)
            if script.count(reset_line) != 1:
                raise RuntimeError("reset line not found once in the helper script")
            if drop_reset:
                script = script.replace(reset_line, "\n")
            return script

        gs_updater.windows_update_script = build
        _log("helper script: %s the reset line" % ("without" if drop_reset else "with"))

        if "--flags" in args and args[args.index("--flags") + 1] == "none":
            # As up to 1.5.39: no console at all for the helper.
            win_subprocess.hidden_console_creationflags = win_subprocess.hidden_creationflags
        _log("helper launch flags: 0x%08x" % win_subprocess.hidden_console_creationflags())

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
