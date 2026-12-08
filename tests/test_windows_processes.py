"""Process handling that only means something on a real Windows machine.

Checked against real processes: asking whether a daemon is alive answers
correctly and leaves it running, stopping the daemon ends a Companion process
(under the current or the earlier file name) and nothing else, and the update
helper stops running copies under every download name and swaps the file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import importlib.util

import gs_updater

_spec = importlib.util.spec_from_file_location(
    "host_daemon_winproc",
    os.path.join(ROOT, "host_tuning", "host_daemon.py"),
)
hd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hd)

NEW_STEM = "GabeSphereCompanionTool"
OLD_STEM = "GamesphereImportTool"


@unittest.skipUnless(os.name == "nt", "needs Windows")
class RealWindowsProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gs-winproc-")
        self.procs = []
        self.addCleanup(self._cleanup)
        self.cmd_exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")

    def _cleanup(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=15)
            except Exception:
                pass
        # The update helper restarts the swapped file; make sure nothing we made lingers.
        for stem in (NEW_STEM, OLD_STEM, "Renamed Copy (1)", "UnrelatedBystander"):
            subprocess.run(
                ["taskkill", "/IM", stem + ".exe", "/F"],
                capture_output=True,
                timeout=30,
            )
        time.sleep(0.5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _copy(self, stem: str, subdir: str = "") -> str:
        folder = os.path.join(self.tmp, subdir) if subdir else self.tmp
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, stem + ".exe")
        shutil.copy2(self.cmd_exe, path)
        return path

    def _spawn(self, exe: str) -> subprocess.Popen:
        """A long-lived process whose image name is ``exe``'s file name."""
        proc = subprocess.Popen(
            [exe, "/c", "ping -n 180 127.0.0.1 >nul"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(proc)
        return proc

    def _settle(self, *procs: subprocess.Popen) -> None:
        time.sleep(2.0)
        for proc in procs:
            self.assertIsNone(proc.poll(), "stand-in process did not stay up")

    def _powershell(self, script: str) -> subprocess.CompletedProcess:
        path = os.path.join(self.tmp, "run.ps1")
        # Same encoding and line endings as the real helper.
        with open(path, "w", encoding=gs_updater.WINDOWS_SCRIPT_ENCODING, newline="\r\n") as fh:
            fh.write(script)
        return subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=180,
        )

    def test_tasklist_row_names_the_image(self):
        proc = self._spawn(self._copy(OLD_STEM))
        self._settle(proc)
        row = hd._windows_tasklist_row(proc.pid)  # noqa: SLF001
        self.assertIn(OLD_STEM.lower() + ".exe", row)
        self.assertTrue(hd._windows_image_is_ours(row))  # noqa: SLF001
        self.assertEqual(hd._windows_tasklist_row(0x7FFFFFF0), "")  # noqa: SLF001

    def test_asking_whether_a_daemon_is_alive_leaves_it_running(self):
        """The GUI is a windowed exe with no console; ask from a process like that."""
        daemon = self._spawn(self._copy(NEW_STEM))
        self._settle(daemon)
        probe = (
            "import importlib.util, os, sys\n"
            f"root = {ROOT!r}\n"
            "sys.path.insert(0, root)\n"
            "spec = importlib.util.spec_from_file_location('hd_probe', os.path.join(root, 'host_tuning', 'host_daemon.py'))\n"
            "hd = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(hd)\n"
            "hd.daemon_command = lambda: [sys.argv[2], '--host-daemon']\n"
            "print('ALIVE=' + str(hd._pid_alive(int(sys.argv[1]))))\n"
        )
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        asked = subprocess.run(
            [sys.executable, "-c", probe, str(daemon.pid), os.path.join(self.tmp, NEW_STEM + ".exe")],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=detached,
        )
        time.sleep(1.0)
        self.assertIsNone(
            daemon.poll(),
            "checking the daemon ended it\nstdout: %s\nstderr: %s" % (asked.stdout, asked.stderr),
        )
        self.assertIn("ALIVE=True", asked.stdout, asked.stderr)

    def test_update_helper_stops_every_copy_and_swaps_the_file(self):
        target = self._copy("Renamed Copy (1)")
        names = gs_updater.windows_process_names(target)
        self.assertEqual(names, ["Renamed Copy (1)", NEW_STEM, OLD_STEM])
        running = [self._spawn(target), self._spawn(self._copy(NEW_STEM)), self._spawn(self._copy(OLD_STEM))]
        bystander = self._spawn(self._copy("UnrelatedBystander"))
        self._settle(*running, bystander)

        with open(self.cmd_exe, "rb") as fh:
            new_bytes = fh.read() + b"\0GABESPHERE-NEW-BUILD"
        source = os.path.join(self.tmp, "incoming", NEW_STEM + ".exe")
        os.makedirs(os.path.dirname(source))
        with open(source, "wb") as fh:
            fh.write(new_bytes)
        backup = os.path.join(self.tmp, "incoming", "previous.exe")
        shutil.copy2(target, backup)

        owner = subprocess.Popen([self.cmd_exe, "/c", "exit 0"])
        owner.wait(timeout=30)
        script = gs_updater.windows_update_script(target, source, backup, owner.pid)
        # Keep the helper from deleting the file this test wrote it to mid-run.
        script = script.replace(
            "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue\n",
            "'HELPER-DONE'\n",
        )
        self.assertIn("'HELPER-DONE'", script)
        ran = self._powershell(script)
        self.assertEqual(ran.returncode, 0, "stdout: %s\nstderr: %s" % (ran.stdout, ran.stderr))
        self.assertIn("HELPER-DONE", ran.stdout, ran.stderr)
        for proc in running:
            proc.wait(timeout=30)
        self.assertIsNone(bystander.poll(), "the helper stopped a process that is not ours")
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one")
        self.assertFalse(os.path.exists(source))

    def test_update_helper_is_fine_with_nothing_running(self):
        target = self._copy(NEW_STEM)
        source = os.path.join(self.tmp, "incoming", NEW_STEM + ".exe")
        os.makedirs(os.path.dirname(source))
        with open(self.cmd_exe, "rb") as fh:
            new_bytes = fh.read() + b"\0GABESPHERE-NEW-BUILD"
        with open(source, "wb") as fh:
            fh.write(new_bytes)
        owner = subprocess.Popen([self.cmd_exe, "/c", "exit 0"])
        owner.wait(timeout=30)
        script = gs_updater.windows_update_script(target, source, "", owner.pid).replace(
            "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue\n",
            "'HELPER-DONE'\n",
        )
        ran = self._powershell(script)
        self.assertEqual(ran.returncode, 0, "stdout: %s\nstderr: %s" % (ran.stdout, ran.stderr))
        self.assertIn("HELPER-DONE", ran.stdout, ran.stderr)
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes)

    def test_update_helper_copes_with_a_folder_name_powershell_could_misread(self):
        """A user folder with letters outside ASCII, "$", a backtick or an apostrophe."""
        folder = "Jos\u00e9 & S\u00f8n's $HOME `x"
        target = self._copy(NEW_STEM, subdir=folder)
        source = os.path.join(self.tmp, folder, "incoming", NEW_STEM + ".exe")
        os.makedirs(os.path.dirname(source))
        with open(self.cmd_exe, "rb") as fh:
            new_bytes = fh.read() + b"\0GABESPHERE-NEW-BUILD"
        with open(source, "wb") as fh:
            fh.write(new_bytes)
        backup = os.path.join(self.tmp, folder, "incoming", "previous.exe")
        shutil.copy2(target, backup)
        owner = subprocess.Popen([self.cmd_exe, "/c", "exit 0"])
        owner.wait(timeout=30)
        script = gs_updater.windows_update_script(target, source, backup, owner.pid).replace(
            "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue\n",
            "'HELPER-DONE'\n",
        )
        ran = self._powershell(script)
        self.assertEqual(ran.returncode, 0, "stdout: %s\nstderr: %s" % (ran.stdout, ran.stderr))
        self.assertIn("HELPER-DONE", ran.stdout, ran.stderr)
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one")
        self.assertFalse(os.path.exists(source))

    def _stop_recorded(self, recorded: subprocess.Popen) -> None:
        """Run ``stop_daemon_process`` as the renamed, built app with ``recorded`` in the PID file."""
        ours = os.path.join(self.tmp, NEW_STEM + ".exe")
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            hd, "daemon_command", lambda: [ours, "--host-daemon"]
        ), mock.patch.object(hd, "_read_pid", lambda: recorded.pid):
            hd.stop_daemon_process()

    def test_stop_ends_the_daemon_under_the_current_name(self):
        daemon = self._spawn(self._copy(NEW_STEM))
        bystander = self._spawn(self._copy("UnrelatedBystander"))
        self._settle(daemon, bystander)
        self._stop_recorded(daemon)
        daemon.wait(timeout=30)
        self.assertEqual(hd._windows_tasklist_row(daemon.pid), "")  # noqa: SLF001
        self.assertIsNone(bystander.poll())

    def test_stop_ends_a_daemon_still_running_under_the_earlier_name(self):
        legacy = self._spawn(self._copy(OLD_STEM))
        bystander = self._spawn(self._copy("UnrelatedBystander"))
        self._settle(legacy, bystander)
        self._stop_recorded(legacy)
        legacy.wait(timeout=30)
        self.assertEqual(hd._windows_tasklist_row(legacy.pid), "")  # noqa: SLF001
        self.assertIsNone(bystander.poll())

    def test_unrelated_process_on_the_recorded_pid_is_not_stopped(self):
        bystander = self._spawn(self._copy("UnrelatedBystander"))
        self._settle(bystander)
        self._stop_recorded(bystander)
        time.sleep(1.0)
        self.assertIsNone(bystander.poll(), "a process that is not the Companion was stopped")

    def test_python_on_the_recorded_pid_is_not_stopped_by_a_built_copy(self):
        """A built copy never runs its daemon as python.exe; a reused PID must not cost someone a script."""
        script = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(180)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(script)
        self._settle(script)
        self._stop_recorded(script)
        time.sleep(1.0)
        self.assertIsNone(script.poll(), "an unrelated python process was stopped")


class WindowsLivenessTests(unittest.TestCase):
    """Runs everywhere: on Windows a liveness check must never signal the process."""

    ROW = '"gabespherecompaniontool.exe","4242","console","1","41,220 k"'

    def _alive(self, row):
        forbidden = AssertionError("os.kill is not a liveness probe on Windows")
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(
            hd.os, "kill", side_effect=forbidden
        ), mock.patch.object(hd, "_windows_tasklist_row", lambda _pid: row), mock.patch.object(
            hd, "daemon_command", lambda: [r"C:\Tools\GabeSphereCompanionTool.exe", "--host-daemon"]
        ):
            return hd._pid_alive(4242)  # noqa: SLF001

    def test_running_daemon_is_alive(self):
        self.assertTrue(self._alive(self.ROW))

    def test_missing_process_is_not_alive(self):
        self.assertFalse(self._alive(""))

    def test_unrelated_process_on_a_recycled_pid_is_not_alive(self):
        self.assertFalse(self._alive('"notepad.exe","4242","console","1","9,000 k"'))

    def test_no_answer_counts_as_not_running(self):
        # tasklist could not be run: nothing is known, so nothing is assumed alive
        # (and stop_daemon_process leaves the PID alone).
        self.assertFalse(self._alive(None))

    def test_python_is_ours_only_for_a_source_checkout(self):
        row = '"python.exe","4242","console","1","30,000 k"'
        with mock.patch.object(sys, "frozen", False, create=True):
            self.assertTrue(self._alive(row))
        with mock.patch.object(sys, "frozen", True, create=True):
            self.assertFalse(self._alive(row))

    def test_stop_does_nothing_without_an_answer(self):
        killed = []
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(
            hd.os, "kill", side_effect=lambda pid, sig: killed.append((pid, sig))
        ), mock.patch.object(hd, "_windows_tasklist_row", lambda _pid: None), mock.patch.object(
            hd, "_read_pid", lambda: 4242
        ), mock.patch.object(
            hd, "daemon_command", lambda: [r"C:\Tools\GabeSphereCompanionTool.exe", "--host-daemon"]
        ):
            hd.stop_daemon_process()
        self.assertEqual(killed, [])


if __name__ == "__main__":
    unittest.main()
