"""Temporary (branch check only): a one-file windowed app that runs the real in-app update step.

Built with the same loader as the app. Given a file URL and a size it calls
``gs_updater.apply_windows_update`` exactly as the app does and exits, so the
helper script starts the daemon from an environment inherited from a one-file
copy. ``--no-reset`` takes the reset line out of the helper script first: the
control, which is how the helper was written up to 1.5.39.
"""

import os
import sys
import traceback


def _log(line: str) -> None:
    path = os.environ.get("GS_PROBE_LOG")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 2 or args[0].startswith("--host-daemon"):
        _log("probe started with %r: the file was not swapped" % (args,))
        return 3
    try:
        import gs_updater

        inherited = {k: v for k, v in os.environ.items() if k.startswith(("_PYI", "_MEI", "PYINSTALLER"))}
        _log("pid %d, exe %s" % (os.getpid(), sys.executable))
        _log("loader variables a helper would inherit: %r" % (inherited,))
        if "--no-reset" in args:
            original = gs_updater.windows_update_script
            reset_line = "$env:PYINSTALLER_RESET_ENVIRONMENT = '1'\n"

            def without_reset(*a, **k):
                script = original(*a, **k)
                if reset_line not in script:
                    raise RuntimeError("reset line not found in the helper script")
                return script.replace(reset_line, "")

            gs_updater.windows_update_script = without_reset
            _log("control: helper script without the reset line")
        target = gs_updater.apply_windows_update({"browser_download_url": args[0], "size": int(args[1])})
        _log("helper launched for %s" % target)
        return 0
    except Exception:
        _log(traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
