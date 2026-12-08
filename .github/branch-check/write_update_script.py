"""Temporary (branch check only): write the Windows update helper to a file."""
import os
import sys

sys.path.insert(0, os.getcwd())
import gs_updater

target, source, owner, out = sys.argv[1:5]
with open(out, "w", encoding=gs_updater.WINDOWS_SCRIPT_ENCODING, newline="\r\n") as fh:
    fh.write(gs_updater.windows_update_script(target, source, "", int(owner)))
print("wrote", out)
