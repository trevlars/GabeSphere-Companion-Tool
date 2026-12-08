"""The Windows update helper has to be started in a way PowerShell can run.

The helper is a PowerShell script that swaps the exe once the app has closed.
Up to 1.5.39 it was started with no console at all, and Windows PowerShell
does not run a script like that: the update was downloaded, the app closed,
and nothing was installed. It now gets a hidden console.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import gs_updater
from host_tuning import win_subprocess

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


class HelperFlagTests(unittest.TestCase):
    def _on_windows(self):
        return mock.patch.object(win_subprocess.sys, "platform", "win32")

    def test_console_helper_keeps_a_console(self):
        with self._on_windows():
            flags = win_subprocess.hidden_console_creationflags()
        self.assertEqual(flags, CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)
        self.assertFalse(flags & DETACHED_PROCESS)

    def test_other_background_processes_are_started_as_before(self):
        with self._on_windows():
            flags = win_subprocess.hidden_creationflags()
        self.assertEqual(flags, CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)

    def test_flags_are_zero_off_windows(self):
        with mock.patch.object(win_subprocess.sys, "platform", "linux"):
            self.assertEqual(win_subprocess.hidden_console_creationflags(), 0)

    def _popen_flags(self, **kwargs):
        popen = mock.Mock()
        with self._on_windows(), mock.patch.object(win_subprocess.subprocess, "Popen", popen), mock.patch.object(
            win_subprocess, "hidden_startupinfo", lambda: None
        ):
            win_subprocess.popen_hidden(["powershell", "-File", "x.ps1"], **kwargs)
        return popen.call_args.kwargs["creationflags"]

    def test_popen_hidden_gives_a_console_when_asked(self):
        self.assertEqual(self._popen_flags(console=True), CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)

    def test_popen_hidden_default_is_unchanged(self):
        self.assertEqual(
            self._popen_flags(), CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        )


class ApplyWindowsUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gs-helper-launch-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.exe = os.path.join(self.tmp, "GabeSphereCompanionTool.exe")
        with open(self.exe, "wb") as fh:
            fh.write(b"MZ-installed")

    def test_helper_is_launched_with_a_console_and_the_script_it_wrote(self):
        launched = {}

        def fake_download(url, dest, expected_size=0):
            with open(dest, "wb") as fh:
                fh.write(b"MZ-new")

        def fake_popen_hidden(cmd, **kwargs):
            launched["cmd"] = list(cmd)
            launched["kwargs"] = kwargs
            with open(cmd[-1], "rb") as fh:
                launched["bytes"] = fh.read()
            launched["script"] = launched["bytes"].decode("utf-8-sig").replace("\r\n", "\n")
            return mock.Mock()

        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            sys, "executable", self.exe
        ), mock.patch.object(gs_updater, "_download", fake_download), mock.patch.object(
            win_subprocess, "popen_hidden", fake_popen_hidden
        ):
            target = gs_updater.apply_windows_update({"browser_download_url": "https://example.invalid/x.exe"})

        self.addCleanup(shutil.rmtree, os.path.dirname(launched["cmd"][-1]), ignore_errors=True)
        self.assertEqual(target, os.path.abspath(self.exe))
        self.assertEqual(launched["cmd"], gs_updater.windows_helper_command(launched["cmd"][-1]))
        self.assertEqual(launched["cmd"][0], "powershell")
        self.assertTrue(launched["kwargs"].get("console"), "PowerShell does not run a script without a console")
        self.assertIn("$ownerPid = %d\n" % os.getpid(), launched["script"])
        self.assertIn("$env:PYINSTALLER_RESET_ENVIRONMENT = '1'\n", launched["script"])
        # Without the mark Windows PowerShell reads the file in the system code page.
        self.assertTrue(launched["bytes"].startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", launched["bytes"])

    def test_paths_are_written_as_literal_strings(self):
        target = "C:\\Users\\Jos\u00e9 & S\u00f8n's $HOME `x\\Tool.exe"
        script = gs_updater.windows_update_script(target, "C:\\T\\new.exe", "", 7)
        self.assertIn("$target = 'C:\\Users\\Jos\u00e9 & S\u00f8n''s $HOME `x\\Tool.exe'\n", script)
        self.assertIn("$source = 'C:\\T\\new.exe'\n", script)
        self.assertIn("$backup = ''\n", script)
        # No double-quoted strings: PowerShell would expand "$" and the backtick in them.
        self.assertNotIn('"', script)
        self.assertNotIn("\\u00", script)

    def test_helper_lets_the_closing_app_finish_before_stopping_copies(self):
        lines = gs_updater.windows_update_script(self.exe, "new.exe", "", 4242).splitlines()
        wait = next(i for i, line in enumerate(lines) if line.startswith("while (Get-Process -Id $ownerPid"))
        stop = next(i for i, line in enumerate(lines) if line.startswith("Get-Process -Name "))
        self.assertEqual(lines[wait + 1 : stop], ["Start-Sleep -Seconds 2"])


@unittest.skipUnless(os.name == "nt", "needs Windows")
class RealPowerShellLaunchTests(unittest.TestCase):
    def test_a_script_started_like_the_update_helper_runs(self):
        tmp = tempfile.mkdtemp(prefix="gs-helper-real-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        marker = os.path.join(tmp, "ran.txt")
        script = os.path.join(tmp, "apply-update.ps1")
        with open(script, "w", encoding="utf-8", newline="\r\n") as fh:
            fh.write("Set-Content -LiteralPath %s -Value 'ran'\n" % gs_updater._ps_quote(marker))
        proc = win_subprocess.popen_hidden(gs_updater.windows_helper_command(script), close_fds=True, console=True)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not os.path.exists(marker):
            time.sleep(0.25)
        code = proc.poll()
        self.assertTrue(os.path.exists(marker), "the script did not run (PowerShell exit code so far: %r)" % (code,))
        proc.wait(timeout=30)


if __name__ == "__main__":
    unittest.main()
