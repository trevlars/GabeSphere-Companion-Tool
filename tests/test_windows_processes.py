"""Process handling that only means something on a real Windows machine.

Checked against real processes: asking whether a daemon is alive answers
correctly and leaves it running, stopping the daemon ends a Companion process
(under the current or the earlier file name) and nothing else, and the update
helper stops running copies under every download name and swaps the file:
it lets a loader finish removing its files, tries again while the old file is
in use, and starts the daemon (and a mic feeder that was running) afterwards.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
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
        self.log = os.path.join(self.tmp, "update.log")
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

    def _incoming(self, target: str, folder: str = "incoming"):
        """A new build to install, and a copy of the installed file: (source, backup, new bytes)."""
        with open(self.cmd_exe, "rb") as fh:
            new_bytes = fh.read() + b"\0GABESPHERE-NEW-BUILD"
        where = os.path.join(os.path.dirname(target), folder)
        os.makedirs(where, exist_ok=True)
        source = os.path.join(where, NEW_STEM + ".exe")
        with open(source, "wb") as fh:
            fh.write(new_bytes)
        backup = os.path.join(where, "previous.exe")
        shutil.copy2(target, backup)
        return source, backup, new_bytes

    def _ended_pid(self) -> int:
        owner = subprocess.Popen([self.cmd_exe, "/c", "exit 0"])
        owner.wait(timeout=30)
        return owner.pid

    def _helper(self, target, source, backup, owner_pid, loader_pid=0, **kwargs) -> str:
        """The real helper script, logging to ``self.log`` and not deleting the file it is run from."""
        script = gs_updater.windows_update_script(
            target, source, backup, owner_pid, loader_pid, log_path=self.log, **kwargs
        )
        marked = script.replace(
            "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue\n",
            "'HELPER-DONE'\n",
        )
        self.assertIn("'HELPER-DONE'", marked)
        return marked

    def _run_helper(self, script: str) -> subprocess.CompletedProcess:
        ran = self._powershell(script)
        detail = "stdout: %s\nstderr: %s\nlog: %s" % (ran.stdout, ran.stderr, self._log_text())
        self.assertEqual(ran.returncode, 0, detail)
        self.assertIn("HELPER-DONE", ran.stdout, detail)
        return ran

    def _log_text(self) -> str:
        try:
            with open(self.log, encoding="utf-8-sig", errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""

    def _started(self, exe: str, flag: str):
        """Processes running ``exe``'s file name with ``flag`` on their command line."""
        import psutil

        wanted = os.path.basename(exe).lower()
        deadline = time.monotonic() + 10
        while True:
            found = []
            for proc in psutil.process_iter(["name", "cmdline"]):
                try:
                    if (proc.info["name"] or "").lower() == wanted and flag in (proc.info["cmdline"] or []):
                        found.append(proc)
                except psutil.Error:
                    continue
            if found or time.monotonic() > deadline:
                return found
            time.sleep(0.25)

    def _loader_batch(self, program_seconds: int, cleanup_seconds: int) -> str:
        """A batch file that plays a one-file loader.

        It runs a program under the file name it is given, and once that has
        ended it takes ``cleanup_seconds`` and removes a folder, the way a
        loader removes the files it unpacked.
        """
        path = os.path.join(self.tmp, "loader-%d-%d.cmd" % (program_seconds, cleanup_seconds))
        lines = [
            "@echo off",
            '"%%~1" /c ping -n %d 127.0.0.1 >nul' % (program_seconds + 1),
            "ping -n %d 127.0.0.1 >nul" % (cleanup_seconds + 1),
            'rmdir "%~2"',
        ]
        with open(path, "w", encoding="ascii", newline="\r\n") as fh:
            fh.write("\n".join(lines) + "\n")
        return path

    def _spawn_loader(self, exe: str, program_seconds: int, cleanup_seconds: int):
        """Start ``exe`` as a loader with a program under it: (loader process, folder it removes at the end)."""
        unpacked = tempfile.mkdtemp(prefix="unpacked-", dir=self.tmp)
        batch = self._loader_batch(program_seconds, cleanup_seconds)
        # One string, with a pair of quotes around the whole command for cmd to strip.
        proc = subprocess.Popen(
            '"%s" /c ""%s" "%s" "%s""' % (exe, batch, exe, unpacked),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(proc)
        return proc, unpacked

    def _program_under(self, loader: subprocess.Popen, exe: str) -> int:
        import psutil

        wanted = os.path.basename(exe).lower()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                kids = [k.pid for k in psutil.Process(loader.pid).children() if k.name().lower() == wanted]
            except psutil.Error:
                kids = []
            if kids:
                return kids[0]
            time.sleep(0.1)
        self.fail("the stand-in loader started no program")

    def _hold_open(self, path: str):
        """Open ``path`` so that nothing else can open it; returns a function that lets go."""
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        generic_read, share_none, open_existing = 0x80000000, 0, 3
        handle = k32.CreateFileW(path, generic_read, share_none, None, open_existing, 0, None)
        self.assertNotIn(handle, (None, 0, ctypes.c_void_p(-1).value), "could not hold %s open" % path)
        state = {"open": True}
        lock = threading.Lock()

        def let_go():
            with lock:
                if state["open"]:
                    k32.CloseHandle(handle)
                    state["open"] = False

        self.addCleanup(let_go)
        return let_go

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
        source, backup, new_bytes = self._incoming(target)

        self._run_helper(self._helper(target, source, backup, self._ended_pid()))
        for proc in running:
            proc.wait(timeout=30)
        self.assertIsNone(bystander.poll(), "the helper stopped a process that is not ours")
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one")
        self.assertFalse(os.path.exists(source))
        self.assertFalse(os.path.exists(backup), "the previous file is no longer needed")
        self.assertTrue(self._started(target, "--host-daemon"), "the daemon was not started again\n" + self._log_text())
        self.assertFalse(self._started(target, "--vban-feeder"), "no mic feeder was running before")
        log = self._log_text()
        self.assertIn("the new version is in place", log)
        self.assertIn("host daemon started", log)

    def test_update_helper_is_fine_with_nothing_running(self):
        target = self._copy(NEW_STEM)
        source, _, new_bytes = self._incoming(target)
        self._run_helper(self._helper(target, source, "", self._ended_pid()))
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes)

    def test_update_helper_copes_with_a_folder_name_powershell_could_misread(self):
        """A user folder with letters outside ASCII, "$", a backtick or an apostrophe."""
        target = self._copy(NEW_STEM, subdir="Jos\u00e9 & S\u00f8n's $HOME `x")
        source, backup, new_bytes = self._incoming(target)
        self._run_helper(self._helper(target, source, backup, self._ended_pid()))
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one")
        self.assertFalse(os.path.exists(source))
        self.assertTrue(self._started(target, "--host-daemon"), self._log_text())

    def test_update_helper_copes_with_square_brackets_in_the_folder_name(self):
        """PowerShell reads square brackets in a path as a pattern unless told otherwise."""
        target = self._copy(NEW_STEM, subdir="Tools [new] (1)")
        source, backup, new_bytes = self._incoming(target)
        self._run_helper(self._helper(target, source, backup, self._ended_pid()))
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one\n" + self._log_text())
        self.assertFalse(os.path.exists(source))
        self.assertFalse(os.path.exists(backup))
        self.assertTrue(self._started(target, "--host-daemon"), self._log_text())

    def test_update_helper_stops_a_copy_whose_name_holds_pattern_characters(self):
        target = self._copy("Tool [1]")
        self.addCleanup(subprocess.run, ["taskkill", "/IM", "Tool [1].exe", "/F"], capture_output=True, timeout=30)
        running = self._spawn(target)
        self._settle(running)
        source, backup, new_bytes = self._incoming(target)
        self._run_helper(self._helper(target, source, backup, self._ended_pid()))
        running.wait(timeout=30)
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one\n" + self._log_text())

    def test_update_helper_lets_a_loader_remove_its_files(self):
        """Other copies: the program is stopped, its loader is left to finish."""
        target = self._copy(NEW_STEM)
        loader, unpacked = self._spawn_loader(target, program_seconds=180, cleanup_seconds=2)
        # Not before the program is up: until then the loader looks like a program itself.
        self._program_under(loader, target)
        source, backup, new_bytes = self._incoming(target)

        self._run_helper(self._helper(target, source, backup, self._ended_pid()))
        self.assertEqual(loader.wait(timeout=30), 0, "the loader was stopped instead of left to finish")
        self.assertFalse(os.path.isdir(unpacked), "the loader did not get to remove its files")
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one\n" + self._log_text())
        self.assertNotIn("did not end by themselves", self._log_text())

    def test_update_helper_waits_for_the_closing_apps_loader(self):
        """The app that runs the update: once it has ended, its loader needs a moment."""
        target = self._copy(NEW_STEM)
        loader, unpacked = self._spawn_loader(target, program_seconds=3, cleanup_seconds=5)
        app = self._program_under(loader, target)
        source, backup, new_bytes = self._incoming(target)

        self._run_helper(self._helper(target, source, backup, app, loader.pid))
        self.assertEqual(loader.wait(timeout=30), 0, "the loader was stopped instead of left to finish")
        self.assertFalse(os.path.isdir(unpacked), "the loader did not get to remove its files")
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one\n" + self._log_text())
        self.assertNotIn("did not end by themselves", self._log_text())

    def test_update_helper_stops_a_loader_that_never_finishes(self):
        target = self._copy(NEW_STEM)
        loader, unpacked = self._spawn_loader(target, program_seconds=180, cleanup_seconds=120)
        self._program_under(loader, target)
        source, backup, new_bytes = self._incoming(target)

        self._run_helper(self._helper(target, source, backup, self._ended_pid(), exit_wait_s=3))
        self.assertNotEqual(loader.wait(timeout=30), 0)
        self.assertTrue(os.path.isdir(unpacked))
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one\n" + self._log_text())
        self.assertIn("did not end by themselves", self._log_text())

    def test_update_helper_tries_again_while_the_old_file_is_in_use(self):
        target = self._copy(NEW_STEM)
        source, backup, new_bytes = self._incoming(target)
        let_go = self._hold_open(target)

        def let_go_once_the_helper_has_met_it():
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline and "still in use" not in self._log_text():
                time.sleep(0.25)
            time.sleep(2.5)
            let_go()

        watcher = threading.Thread(target=let_go_once_the_helper_has_met_it, daemon=True)
        watcher.start()
        self._run_helper(self._helper(target, source, backup, self._ended_pid()))
        watcher.join(timeout=150)
        log = self._log_text()
        self.assertIn("still in use, trying again", log)
        self.assertIn("the new version is in place", log)
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes, "the new file did not replace the old one\n" + log)
        self.assertFalse(os.path.exists(backup))

    def test_update_helper_gives_up_on_a_file_that_stays_in_use_and_still_finishes(self):
        target = self._copy(NEW_STEM)
        with open(target, "rb") as fh:
            old_bytes = fh.read()
        source, backup, _ = self._incoming(target)
        let_go = self._hold_open(target)

        self._run_helper(self._helper(target, source, backup, self._ended_pid(), copy_tries=2))
        let_go()
        log = self._log_text()
        self.assertIn("could not be put in place; keeping the previous one", log)
        self.assertNotIn("the new version is in place", log)
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), old_bytes, "the installed file was damaged")
        self.assertFalse(os.path.exists(source))
        self.assertTrue(os.path.exists(backup), "the previous file is kept when the swap did not happen")

    def test_update_helper_starts_a_mic_feeder_that_was_running(self):
        target = self._copy(NEW_STEM)
        feeder = subprocess.Popen(
            '"%s" /c "ping -n 180 127.0.0.1 >nul & rem --vban-feeder"' % self._copy(OLD_STEM),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(feeder)
        self._settle(feeder)
        source, backup, new_bytes = self._incoming(target)

        self._run_helper(self._helper(target, source, backup, self._ended_pid()))
        feeder.wait(timeout=30)
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), new_bytes)
        self.assertTrue(self._started(target, "--host-daemon"), self._log_text())
        self.assertTrue(self._started(target, "--vban-feeder"), "the mic feeder was not started again\n" + self._log_text())
        self.assertIn("mic feeder started", self._log_text())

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
