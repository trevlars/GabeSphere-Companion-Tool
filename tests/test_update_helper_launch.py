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

    def _apply(self):
        """Run ``apply_windows_update`` as a built copy, with the download and the launch faked."""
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

        # LOCALAPPDATA: the helper's log goes under it, and must not land in the real home folder.
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            sys, "executable", self.exe
        ), mock.patch.object(gs_updater, "_download", fake_download), mock.patch.object(
            win_subprocess, "popen_hidden", fake_popen_hidden
        ), mock.patch.dict(os.environ, {"LOCALAPPDATA": os.path.join(self.tmp, "local")}):
            launched["target"] = gs_updater.apply_windows_update(
                {"browser_download_url": "https://example.invalid/x.exe"}
            )
        self.addCleanup(shutil.rmtree, os.path.dirname(launched["cmd"][-1]), ignore_errors=True)
        return launched

    def test_helper_is_launched_with_a_console_and_the_script_it_wrote(self):
        launched = self._apply()
        self.assertEqual(launched["target"], os.path.abspath(self.exe))
        self.assertEqual(launched["cmd"], gs_updater.windows_helper_command(launched["cmd"][-1]))
        self.assertEqual(launched["cmd"][0], "powershell")
        self.assertTrue(launched["kwargs"].get("console"), "PowerShell does not run a script without a console")
        self.assertIn("$env:PYINSTALLER_RESET_ENVIRONMENT = '1'\n", launched["script"])
        # Without the mark Windows PowerShell reads the file in the system code page.
        self.assertTrue(launched["bytes"].startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", launched["bytes"])

    def test_helper_is_told_which_app_and_loader_to_wait_for(self):
        script = self._apply()["script"]
        self.assertIn("$ownerPid = %d\n" % os.getpid(), script)
        self.assertIn("$loaderPid = %d\n" % os.getppid(), script)
        self.assertIn("$ownerName = 'GabeSphereCompanionTool'\n", script)

    def test_helper_keeps_a_log_beside_the_other_logs(self):
        script = self._apply()["script"]
        log = os.path.join(self.tmp, "local", "GameSphere", "logs", "update.log")
        self.assertIn("$log = %s\n" % gs_updater._ps_quote(log), script)
        self.assertTrue(os.path.isdir(os.path.dirname(log)))

    def test_nobody_is_asked_anything_in_a_hidden_window(self):
        cmd = gs_updater.windows_helper_command("x.ps1")
        self.assertIn("-NonInteractive", cmd)
        self.assertEqual(cmd[-2:], ["-File", "x.ps1"])

    def test_paths_are_written_as_literal_strings(self):
        target = "C:\\Users\\Jos\u00e9 & S\u00f8n's $HOME `x\\Tool.exe"
        script = gs_updater.windows_update_script(target, "C:\\T\\new.exe", "", 7)
        self.assertIn("$target = 'C:\\Users\\Jos\u00e9 & S\u00f8n''s $HOME `x\\Tool.exe'\n", script)
        self.assertIn("$source = 'C:\\T\\new.exe'\n", script)
        self.assertIn("$backup = ''\n", script)
        self.assertIn("$log = ''\n", script)
        # No double-quoted strings: PowerShell would expand "$" and the backtick in them.
        self.assertNotIn('"', script)
        self.assertNotIn("\\u00", script)

    def _lines(self, **kwargs):
        script = gs_updater.windows_update_script(self.exe, "new.exe", "previous.exe", 4242, 4200, **kwargs)
        return [line.strip() for line in script.splitlines()]

    def test_helper_waits_for_the_app_and_its_loader_before_stopping_copies(self):
        lines = self._lines()
        app = lines.index("while (Test-App $ownerPid) { Start-Sleep -Milliseconds 500 }")
        loader = lines.index(
            "while ((Test-App $loaderPid) -and ((Get-Date) -lt $until)) { Start-Sleep -Milliseconds 250 }"
        )
        stop = next(i for i, line in enumerate(lines) if "Stop-Process" in line)
        self.assertLess(app, loader)
        self.assertLess(loader, stop)
        # The loader keeps trying to remove its files for 15 seconds; the wait has to outlast that.
        self.assertEqual(lines[loader - 1], "$until = (Get-Date).AddSeconds(%d)" % gs_updater.WINDOWS_HELPER_EXIT_WAIT_S)
        self.assertGreater(gs_updater.WINDOWS_HELPER_EXIT_WAIT_S, 15)

    def test_programs_are_stopped_before_their_loaders(self):
        lines = self._lines()
        one_by_one = next(i for i, line in enumerate(lines) if line.startswith("if ($loaders -notcontains"))
        wait = lines.index("Wait-Copies %d" % gs_updater.WINDOWS_HELPER_EXIT_WAIT_S)
        the_rest = lines.index("$left | Stop-Process -Force -ErrorAction SilentlyContinue")
        self.assertLess(one_by_one, wait)
        self.assertLess(wait, the_rest)

    def test_copy_is_tried_again_while_the_old_file_is_in_use(self):
        lines = self._lines(copy_tries=7)
        loop = lines.index("for ($attempt = 1; ($attempt -le 7) -and (-not $copied); $attempt++) {")
        copy = next(i for i, line in enumerate(lines) if line.startswith("Copy-Item -LiteralPath $source"))
        self.assertEqual(copy, loop + 2)
        self.assertIn("for ($attempt = 1; ($attempt -le %d)" % gs_updater.WINDOWS_HELPER_COPY_TRIES, " ".join(self._lines()))

    def test_daemon_is_started_again_whatever_happened(self):
        lines = self._lines()
        last = lines.index("} finally {")
        starts = [i for i, line in enumerate(lines) if line.startswith("Start-Process -FilePath $target")]
        self.assertTrue(starts)
        self.assertGreater(min(starts), last)
        # Nothing in the closing part may stop the script before the daemon is back.
        self.assertEqual(lines[min(starts) - 1], "try {")

    def test_previous_file_goes_only_once_the_new_one_is_in_place(self):
        lines = self._lines()
        self.assertIn("if ($copied -and $backup) { Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue }", lines)
        self.assertEqual(sum("Remove-Item -LiteralPath $backup" in line for line in lines), 1)

    def test_script_keeps_to_what_a_restricted_powershell_allows(self):
        """Constrained language mode refuses method calls on .NET types such as [System.IO.File]."""
        script = gs_updater.windows_update_script(self.exe, "new.exe", "previous.exe", 4242, 4200, log_path="u.log")
        self.assertNotIn("]::", script)
        self.assertNotIn("New-Object", script)
        self.assertNotIn("Add-Type", script)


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
