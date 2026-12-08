"""A copy of the tool that outlives its starter has to be a copy of its own.

The Windows download is a one-file build. Its loader takes a process started
from the same executable for a helper of the running copy: the helper shares
the starter's unpacked files, the starter cannot remove them when it closes
(Windows then shows "Failed to remove temporary directory"), and a helper
started through something else, such as the update script, is refused
outright. The daemon, the mic feeder, the window opened from the tray and the
daemon the update script starts all outlive whatever started them, so each
one is started with PYINSTALLER_RESET_ENVIRONMENT=1.
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import importlib.util

import gs_updater
import vban_feeder
from host_tuning import win_subprocess

_spec = importlib.util.spec_from_file_location(
    "host_daemon_independent",
    os.path.join(ROOT, "host_tuning", "host_daemon.py"),
)
hd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hd)

RESET = "PYINSTALLER_RESET_ENVIRONMENT"


def _built():
    return mock.patch.object(sys, "frozen", True, create=True)


def _source():
    # ``sys.frozen`` does not exist in a source checkout; make sure of it even
    # if another test left it behind.
    return mock.patch.object(sys, "frozen", False, create=True)


class _FakeProc:
    """Stands in for the started process; ``exit_code`` None means still running."""

    def __init__(self, exit_code=None):
        self.returncode = exit_code

    def poll(self):
        return self.returncode


class IndependentEnvTests(unittest.TestCase):
    def test_name_is_the_one_the_loader_reads(self):
        self.assertEqual(win_subprocess.RESET_ENV_NAME, RESET)

    def test_built_copy_asks_for_its_own_files(self):
        with _built():
            env = win_subprocess.independent_env({"PATH": "x"})
        self.assertEqual(env, {"PATH": "x", RESET: "1"})

    def test_source_checkout_gets_the_environment_unchanged(self):
        with _source():
            env = win_subprocess.independent_env({"PATH": "x"})
        self.assertEqual(env, {"PATH": "x"})

    def test_the_callers_environment_is_not_touched(self):
        base = {"PATH": "x"}
        with _built(), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(RESET, None)
            win_subprocess.independent_env(base)
            from_process = win_subprocess.independent_env()
            self.assertNotIn(RESET, os.environ)
        self.assertEqual(base, {"PATH": "x"})
        self.assertEqual(from_process.get(RESET), "1")


class DaemonStartTests(unittest.TestCase):
    def _spawn(self, running_answers, proc=None, built=True):
        """Run ``spawn_detached`` with a fake clock; returns (result, Popen mock, seconds waited)."""
        clock = {"now": 0.0}

        def sleep(seconds):
            clock["now"] += seconds

        answers = iter(running_answers)
        popen = mock.Mock(return_value=proc or _FakeProc())
        exe = os.path.join(ROOT, "gui.py")  # any file that exists
        with (_built() if built else _source()), mock.patch.object(
            hd, "daemon_command", lambda: [exe, "--host-daemon"]
        ), mock.patch.object(hd, "is_running", lambda: next(answers, False)), mock.patch.object(
            hd.subprocess, "Popen", popen
        ), mock.patch.object(hd.time, "sleep", sleep), mock.patch.object(hd.time, "monotonic", lambda: clock["now"]):
            result = hd.spawn_detached()
        return result, popen, clock["now"]

    def test_built_daemon_is_started_as_its_own_copy(self):
        result, popen, _ = self._spawn([False, True])
        self.assertTrue(result)
        self.assertEqual(popen.call_args.kwargs["env"].get(RESET), "1")

    def test_source_checkout_daemon_keeps_the_plain_environment(self):
        result, popen, _ = self._spawn([False, True], built=False)
        self.assertTrue(result)
        self.assertNotIn(RESET, popen.call_args.kwargs["env"])

    def test_nothing_is_started_when_a_daemon_is_running(self):
        result, popen, _ = self._spawn([True])
        self.assertTrue(result)
        popen.assert_not_called()

    def test_built_daemon_is_given_time_to_unpack(self):
        # Not running at the first look, nor for the next ten seconds.
        slow = [False] + [False] * 20 + [True]
        result, _, waited = self._spawn(slow)
        self.assertTrue(result)
        self.assertGreater(waited, hd.SPAWN_CONFIRM_SOURCE[0])
        self.assertLessEqual(waited, hd.SPAWN_CONFIRM_BUILT[0])

    def test_source_checkout_wait_is_as_short_as_before(self):
        result, _, waited = self._spawn([False] * 200, built=False)
        self.assertTrue(result)  # still alive, just not confirmed
        self.assertAlmostEqual(waited, 2.0, places=3)

    def test_a_daemon_that_dies_at_once_is_reported(self):
        result, _, waited = self._spawn([False] * 200, proc=_FakeProc(exit_code=1))
        self.assertFalse(result)
        self.assertLessEqual(waited, hd.SPAWN_CONFIRM_BUILT[1])

    def test_built_wait_ends_when_the_time_is_up(self):
        result, _, waited = self._spawn([False] * 1000)
        self.assertTrue(result)
        self.assertGreaterEqual(waited, hd.SPAWN_CONFIRM_BUILT[0])
        self.assertLess(waited, hd.SPAWN_CONFIRM_BUILT[0] + 2 * hd.SPAWN_CONFIRM_BUILT[1])


class OtherStartTests(unittest.TestCase):
    def test_window_opened_from_the_tray_is_its_own_copy(self):
        popen = mock.Mock(return_value=_FakeProc())
        with _built(), mock.patch.object(win_subprocess.subprocess, "Popen", popen), mock.patch.object(
            hd.subprocess, "Popen", popen
        ):
            hd.spawn_gui()
        self.assertEqual(popen.call_args.kwargs["env"].get(RESET), "1")

    def test_mic_feeder_is_its_own_copy(self):
        popen = mock.Mock(return_value=_FakeProc())
        with _built(), mock.patch.object(vban_feeder, "list_feeder_pids", lambda: []), mock.patch.object(
            vban_feeder.subprocess, "Popen", popen
        ), mock.patch.object(vban_feeder.time, "sleep", lambda _s: None):
            vban_feeder.start_feeder_detached()
        self.assertEqual(popen.call_args.kwargs["env"].get(RESET), "1")

    def test_mic_feeder_from_a_source_checkout_inherits_the_environment(self):
        popen = mock.Mock(return_value=_FakeProc())
        with _source(), mock.patch.object(vban_feeder, "list_feeder_pids", lambda: []), mock.patch.object(
            vban_feeder.subprocess, "Popen", popen
        ), mock.patch.object(vban_feeder.time, "sleep", lambda _s: None):
            vban_feeder.start_feeder_detached()
        self.assertNotIn("env", popen.call_args.kwargs)


class UpdateHelperTests(unittest.TestCase):
    def test_helper_marks_what_it_starts_as_copies_of_their_own(self):
        script = gs_updater.windows_update_script(
            r"C:\Tools\GabeSphereCompanionTool.exe", r"C:\Temp\new.exe", "", 4242
        )
        lines = [line.strip() for line in script.splitlines()]
        mark = lines.index(f"$env:{win_subprocess.RESET_ENV_NAME} = '1'")
        starts = [i for i, line in enumerate(lines) if line.startswith("Start-Process -FilePath $target")]
        copies = [i for i, line in enumerate(lines) if line.startswith("Copy-Item -LiteralPath $source")]
        self.assertEqual(
            [lines[i] for i in starts],
            [
                "Start-Process -FilePath $target -ArgumentList '--host-daemon' -WindowStyle Hidden",
                "Start-Process -FilePath $target -ArgumentList '--vban-feeder' -WindowStyle Hidden",
            ],
        )
        self.assertTrue(copies)
        self.assertLess(max(copies), mark)
        self.assertLess(mark, min(starts))

    def test_windows_update_leaves_the_daemon_start_to_the_helper(self):
        restart = mock.Mock(return_value={"ok": True})
        fake_daemon = mock.Mock(restart_host_bridge_only=restart)
        with mock.patch.object(gs_updater, "apply_windows_update", lambda asset: r"C:\Tools\x.exe"), mock.patch.dict(
            sys.modules, {"host_tuning.host_daemon": fake_daemon}
        ):
            dest = gs_updater.apply_update({"tag": "v9.9.9", "platform": "win", "asset": {}})
        self.assertEqual(dest, r"C:\Tools\x.exe")
        restart.assert_not_called()

    def test_linux_update_still_restarts_the_daemon(self):
        restart = mock.Mock(return_value={"ok": True})
        fake_daemon = mock.Mock(restart_host_bridge_only=restart)
        with mock.patch.object(gs_updater, "apply_linux_update", lambda tag, asset, kind=None: "/opt/x"), mock.patch.dict(
            sys.modules, {"host_tuning.host_daemon": fake_daemon}
        ):
            dest = gs_updater.apply_update({"tag": "v9.9.9", "platform": "linux", "asset": {}, "kind": "git"})
        self.assertEqual(dest, "/opt/x")
        restart.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
