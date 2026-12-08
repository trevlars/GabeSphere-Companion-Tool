"""Temporary (branch check only): write the Windows update helper to a file."""
import os
import sys

sys.path.insert(0, os.getcwd())
import gs_updater

target, source, backup, owner, out, log = sys.argv[1:7]
with open(out, "w", encoding=gs_updater.WINDOWS_SCRIPT_ENCODING, newline="\r\n") as fh:
    fh.write(gs_updater.windows_update_script(target, source, backup, int(owner), 0, log_path=log))
print("wrote", out)
