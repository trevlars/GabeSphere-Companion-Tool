"""One host daemon on Windows, whatever starts it.

The sign-in task and the Run entry each start ``--host-daemon`` at sign-in,
first setup started one through the task and another itself, and nothing
stopped a second copy. Every copy stayed up and they shared TCP 47998. A named
mutex now lets the first copy run and makes any later one exit at once;
stopping (uninstall, restart) reaches every daemon, not only the one in the
PID file; and setup no longer adds the firewall rules again on every run.

The Win32 calls and the process list are faked here; the GitHub Windows
runner check runs the real exe.
"""

from __future__ import annotations

import os
import sys
import types
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from host_tuning import host_daemon as hd  # noqa: E402
from host_tuning import host_stack  # noqa: E402

EXE = r"C:\Tools\GabeSphereCompanionTool.exe"


def _windows():
    return mock.patch.object(sys, "platform", "win32")


class _FakeMutexApi:
    """Stands in for CreateMutexW / OpenMutexW: each call returns (handle, last error)."""

    def __init__(self, create=(None, 0), open_=(None, 2)):
        self.create_result = create
        self.open_result = open_
        self.closed = []
        self.created = []

    def create(self, name):
        self.created.append(name)
        return self.create_result

    def open(self, name):
        return self.open_result

    def close(self, handle):
        self.closed.append(handle)


class _LockState(unittest.TestCase):
    def setUp(self):
        hd._daemon_lock_handle = None  # noqa: SLF001
        self.addCleanup(setattr, hd, "_daemon_lock_handle", None)

    def _api(self, api):
        return mock.patch.object(hd, "_win32_mutex", lambda: api)


class DaemonLockTests(_LockState):
    def test_first_copy_takes_the_lock_and_keeps_it(self):
        api = _FakeMutexApi(create=(101, 0))
        with _windows(), self._api(api):
            self.assertTrue(hd._acquire_daemon_lock())  # noqa: SLF001
            self.assertTrue(hd._daemon_lock_held())  # noqa: SLF001
        self.assertEqual(api.created, [hd.DAEMON_LOCK_NAME])
        self.assertEqual(hd._daemon_lock_handle, 101)  # noqa: SLF001
        self.assertEqual(api.closed, [])

    def test_lock_name_covers_the_whole_pc(self):
        self.assertTrue(hd.DAEMON_LOCK_NAME.startswith("Global\\"))

    def test_second_copy_finds_the_lock_and_lets_go_of_its_handle(self):
        api = _FakeMutexApi(create=(202, hd._ERROR_ALREADY_EXISTS))  # noqa: SLF001
        with _windows(), self._api(api):
            self.assertFalse(hd._acquire_daemon_lock())  # noqa: SLF001
        self.assertEqual(api.closed, [202])
        self.assertIsNone(hd._daemon_lock_handle)  # noqa: SLF001

    def test_lock_made_by_an_elevated_daemon_counts_as_taken(self):
        api = _FakeMutexApi(create=(None, hd._ERROR_ACCESS_DENIED))  # noqa: SLF001
        with _windows(), self._api(api):
            self.assertFalse(hd._acquire_daemon_lock())  # noqa: SLF001

    def test_a_lock_that_cannot_be_made_does_not_keep_the_daemon_down(self):
        api = _FakeMutexApi(create=(None, 6))
        with _windows(), self._api(api), self.assertLogs(level="WARNING"):
            self.assertTrue(hd._acquire_daemon_lock())  # noqa: SLF001

    def test_held_when_the_mutex_opens(self):
        api = _FakeMutexApi(open_=(303, 0))
        with _windows(), self._api(api):
            self.assertTrue(hd._daemon_lock_held())  # noqa: SLF001
        self.assertEqual(api.closed, [303])

    def test_held_when_only_an_elevated_daemon_may_open_it(self):
        api = _FakeMutexApi(open_=(None, hd._ERROR_ACCESS_DENIED))  # noqa: SLF001
        with _windows(), self._api(api):
            self.assertTrue(hd._daemon_lock_held())  # noqa: SLF001

    def test_not_held_when_no_daemon_made_it(self):
        api = _FakeMutexApi(open_=(None, 2))
        with _windows(), self._api(api):
            self.assertFalse(hd._daemon_lock_held())  # noqa: SLF001

    def test_other_platforms_never_touch_win32(self):
        def boom():
            raise AssertionError("Win32 used off Windows")

        with mock.patch.object(sys, "platform", "linux"), mock.patch.object(hd, "_win32_mutex", boom):
            self.assertTrue(hd._acquire_daemon_lock())  # noqa: SLF001
            self.assertFalse(hd._daemon_lock_held())  # noqa: SLF001


class SecondCopyTests(_LockState):
    def test_second_copy_exits_before_touching_anything(self):
        write_pid = mock.Mock()
        # If the guard let it through, importing the bridge would fail the test.
        with mock.patch.object(hd, "_acquire_daemon_lock", lambda: False), mock.patch.object(
            hd, "_write_pid", write_pid
        ), mock.patch.dict(sys.modules, {"host_tuning.bridge": None, "host_tuning.service": None}):
            self.assertEqual(hd.run_bridge_forever(), 0)
        write_pid.assert_not_called()

    def test_both_run_flags_reach_the_guard(self):
        ran = mock.Mock(return_value=0)
        with mock.patch.object(hd, "run_bridge_forever", ran):
            self.assertEqual(hd.handle_argv(["--host-daemon"]), 0)
            self.assertEqual(hd.handle_argv(["--host-bridge"]), 0)
        self.assertEqual(ran.call_count, 2)


class IsRunningTests(_LockState):
    def test_the_lock_shows_a_daemon_that_has_not_written_its_pid_yet(self):
        with _windows(), mock.patch.object(hd, "_daemon_lock_held", lambda: True), mock.patch.object(
            hd, "_read_pid", lambda: None
        ):
            self.assertTrue(hd.is_running())

    def test_without_the_lock_the_pid_file_still_counts(self):
        # A daemon from a version without the lock.
        with _windows(), mock.patch.object(hd, "_daemon_lock_held", lambda: False), mock.patch.object(
            hd, "_read_pid", lambda: 4242
        ), mock.patch.object(hd, "_pid_alive", lambda pid: pid == 4242):
            self.assertTrue(hd.is_running())
        with _windows(), mock.patch.object(hd, "_daemon_lock_held", lambda: False), mock.patch.object(
            hd, "_read_pid", lambda: None
        ):
            self.assertFalse(hd.is_running())


@unittest.skipUnless(os.name == "nt", "needs Windows")
class RealMutexTests(_LockState):
    """The real CreateMutexW / OpenMutexW, under a name no daemon uses."""

    def setUp(self):
        super().setUp()
        import uuid

        self.name = "Global\\GameSphereHostBridgeTest-" + uuid.uuid4().hex
        patcher = mock.patch.object(hd, "DAEMON_LOCK_NAME", self.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(hd._release_daemon_lock)  # noqa: SLF001

    def _other_process(self):
        """Ask a second Python process for the lock while this one may hold it."""
        import subprocess

        probe = (
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from host_tuning import host_daemon as hd\n"
            "hd.DAEMON_LOCK_NAME = sys.argv[2]\n"
            "print('HELD=%s' % hd._daemon_lock_held())\n"
            "print('ACQUIRED=%s' % hd._acquire_daemon_lock())\n"
        )
        ran = subprocess.run(
            [sys.executable, "-c", probe, ROOT, self.name],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return ran.stdout + ran.stderr

    def test_the_first_process_gets_it_and_a_second_does_not(self):
        self.assertFalse(hd._daemon_lock_held())  # noqa: SLF001
        self.assertTrue(hd._acquire_daemon_lock())  # noqa: SLF001
        out = self._other_process()
        self.assertIn("HELD=True", out)
        self.assertIn("ACQUIRED=False", out)

    def test_it_is_free_again_once_let_go(self):
        self.assertTrue(hd._acquire_daemon_lock())  # noqa: SLF001
        hd._release_daemon_lock()  # noqa: SLF001
        out = self._other_process()
        self.assertIn("HELD=False", out)
        self.assertIn("ACQUIRED=True", out)

    def test_the_raw_calls_report_an_existing_mutex(self):
        api = hd._win32_mutex()  # noqa: SLF001
        first, err = api.create(self.name)
        self.assertTrue(first)
        self.assertEqual(err, 0)
        second, err = api.create(self.name)
        self.assertTrue(second)
        self.assertEqual(err, hd._ERROR_ALREADY_EXISTS)  # noqa: SLF001
        opened, _ = api.open(self.name)
        self.assertTrue(opened)
        for handle in (first, second, opened):
            api.close(handle)
        gone, err = api.open(self.name)
        self.assertFalse(gone)
        self.assertEqual(err, 2)  # ERROR_FILE_NOT_FOUND


class _FakeProc:
    def __init__(self, exit_code=None):
        self.returncode = exit_code

    def poll(self):
        return self.returncode


class _Clock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


class SpawnTests(unittest.TestCase):
    def _spawn(self, answers, proc):
        clock = _Clock()
        replies = iter(answers)
        popen = mock.Mock(return_value=proc)
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            hd, "daemon_command", lambda: [os.path.join(ROOT, "gui.py"), "--host-daemon"]
        ), mock.patch.object(hd, "is_running", lambda: next(replies, False)), mock.patch.object(
            hd.subprocess, "Popen", popen
        ), mock.patch.object(hd.time, "sleep", clock.sleep), mock.patch.object(hd.time, "monotonic", clock.monotonic):
            return hd.spawn_detached(), popen

    def test_a_copy_that_stands_down_for_a_running_daemon_is_no_failure(self):
        # Not running when asked; the new copy then exits at once, because the
        # task's copy took the lock first.
        result, popen = self._spawn([False, True], _FakeProc(exit_code=0))
        self.assertTrue(result)
        popen.assert_called_once()

    def test_a_copy_that_dies_with_no_daemon_up_is_still_reported(self):
        with self.assertLogs(level="WARNING"):
            result, _ = self._spawn([False, False], _FakeProc(exit_code=1))
        self.assertFalse(result)


class FirstSetupTests(_LockState):
    """install_windows: one copy, started the way sign-in starts it."""

    def _install(self, *, task_runs, comes_up):
        state = {"running": False}
        run_task = mock.Mock(side_effect=lambda: (state.update(running=comes_up) or task_runs))
        spawn = mock.Mock(return_value=True)
        clock = _Clock()
        stack = types.SimpleNamespace(install_windows_stack=mock.Mock(return_value={"firewall": {}}))
        feeder = types.SimpleNamespace(repoint_autostart=mock.Mock(return_value=False))
        with _windows(), mock.patch.object(hd, "_windows_exe_and_args", lambda: (os.path.join(ROOT, "gui.py"), "--host-daemon")), mock.patch.object(
            hd, "_windows_task_points_at", lambda exe: None
        ), mock.patch.object(hd, "_windows_register_run", lambda exe, args: True), mock.patch.object(
            hd, "_windows_register_task", lambda exe, args: (True, "created")
        ), mock.patch.object(hd, "_windows_run_task", run_task), mock.patch.object(
            hd, "is_running", lambda: state["running"]
        ), mock.patch.object(hd, "spawn_detached", spawn), mock.patch.object(
            hd.time, "sleep", clock.sleep
        ), mock.patch.object(hd.time, "monotonic", clock.monotonic), mock.patch.dict(
            sys.modules, {"vban_feeder": feeder, "host_tuning.host_stack": stack}
        ), mock.patch("host_tuning.host_stack", stack, create=True):
            result = hd.install_windows()
        return result, run_task, spawn

    def test_first_setup_starts_one_copy_through_the_task(self):
        result, run_task, spawn = self._install(task_runs=True, comes_up=True)
        run_task.assert_called_once_with()
        spawn.assert_not_called()
        self.assertTrue(result["started_by_task"])
        self.assertFalse(result["spawned"])
        self.assertTrue(result["ok"])

    def test_a_task_that_cannot_run_falls_back_to_one_started_copy(self):
        result, run_task, spawn = self._install(task_runs=False, comes_up=False)
        run_task.assert_called_once_with()
        spawn.assert_called_once_with()
        self.assertNotIn("started_by_task", result)

    def test_a_task_whose_copy_never_comes_up_is_backed_by_one_started_copy(self):
        result, _, spawn = self._install(task_runs=True, comes_up=False)
        spawn.assert_called_once_with()
        self.assertFalse(result["started_by_task"])


class StopTests(_LockState):
    def _stop(self, *, recorded, found, stoppable):
        alive = {recorded, *found} - {None}
        stopped = []

        def stop_pid(pid):
            stopped.append(pid)
            if pid in stoppable:
                alive.discard(pid)

        clock = _Clock()
        with _windows(), mock.patch.object(hd, "_read_pid", lambda: recorded), mock.patch.object(
            hd, "_windows_daemon_pids", lambda: list(found)
        ), mock.patch.object(hd, "_pid_alive", lambda pid: pid in alive), mock.patch.object(
            hd, "_stop_pid", stop_pid
        ), mock.patch.object(hd.time, "sleep", clock.sleep), mock.patch.object(hd.time, "monotonic", clock.monotonic):
            result = hd.stop_daemon_process()
        return result, stopped, clock.now

    def test_stop_reaches_every_daemon_not_only_the_pid_file(self):
        result, stopped, _ = self._stop(recorded=100, found=[100, 200], stoppable={100, 200})
        self.assertTrue(result)
        self.assertEqual(sorted(stopped), [100, 200])

    def test_stop_reaches_a_daemon_the_pid_file_does_not_name(self):
        result, stopped, _ = self._stop(recorded=None, found=[300], stoppable={300})
        self.assertTrue(result)
        self.assertEqual(stopped, [300])

    def test_a_daemon_that_will_not_end_is_reported_after_the_wait(self):
        with self.assertLogs(level="WARNING"):
            result, stopped, waited = self._stop(recorded=100, found=[100], stoppable=set())
        self.assertFalse(result)
        self.assertEqual(stopped, [100])
        self.assertGreaterEqual(waited, hd.STOP_CONFIRM[0])

    def test_restart_does_not_start_a_copy_the_old_daemon_would_turn_away(self):
        spawn = mock.Mock(return_value=True)
        with _windows(), mock.patch.object(hd, "stop_daemon_process", lambda: False), mock.patch.object(
            hd, "spawn_detached", spawn
        ):
            result = hd.restart_host_bridge_only()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "daemon_still_running")
        spawn.assert_not_called()

    def test_uninstall_says_whether_the_daemons_stopped(self):
        with _windows(), mock.patch.object(hd, "_windows_unregister_run", lambda: None), mock.patch(
            "host_tuning.win_subprocess.run_hidden", mock.Mock()
        ), mock.patch.object(hd, "stop_daemon_process", lambda: True):
            self.assertEqual(hd.uninstall_windows(), {"ok": True, "stopped": True})


class _FakePsutil(types.ModuleType):
    class Error(Exception):
        pass

    def __init__(self, rows, me_user="PC\\gamer"):
        super().__init__("psutil")
        self._rows = rows
        self._me_user = me_user

    def Process(self, pid):  # noqa: N802 - psutil's name
        return types.SimpleNamespace(username=lambda: self._me_user)

    def process_iter(self, attrs):
        return [types.SimpleNamespace(info=dict(row)) for row in self._rows]


class DaemonListTests(unittest.TestCase):
    ME = "PC\\gamer"

    def _rows(self):
        me = os.getpid()
        old = r"C:\Old\GamesphereImportTool.exe"
        return [
            # A one-file daemon: loader 10 and its program 11.
            {"pid": 10, "ppid": 1, "name": "GabeSphereCompanionTool.exe", "cmdline": [EXE, "--host-daemon"], "username": self.ME},
            {"pid": 11, "ppid": 10, "name": "GabeSphereCompanionTool.exe", "cmdline": [EXE, "--host-daemon"], "username": self.ME},
            # A daemon still running under the name used before 1.5.40, loader already gone.
            {"pid": 20, "ppid": 1, "name": "GamesphereImportTool.exe", "cmdline": [old, "--host-daemon"], "username": self.ME},
            # Not daemons.
            {"pid": 30, "ppid": 1, "name": "GabeSphereCompanionTool.exe", "cmdline": [EXE, "--host-daemon-status"], "username": self.ME},
            {"pid": 31, "ppid": 1, "name": "GabeSphereCompanionTool.exe", "cmdline": [EXE, "--host-daemon-uninstall"], "username": self.ME},
            {"pid": 40, "ppid": 1, "name": "GabeSphereCompanionTool.exe", "cmdline": [EXE, "--vban-feeder"], "username": self.ME},
            {"pid": 41, "ppid": 1, "name": "GabeSphereCompanionTool.exe", "cmdline": [EXE], "username": self.ME},
            {"pid": 60, "ppid": 1, "name": "notepad.exe", "cmdline": ["notepad.exe", "--host-daemon"], "username": self.ME},
            {"pid": 61, "ppid": 1, "name": "python.exe", "cmdline": ["python.exe", "other.py", "--host-bridge"], "username": self.ME},
            # Someone else's daemon, and one whose owner cannot be read.
            {"pid": 50, "ppid": 1, "name": "GabeSphereCompanionTool.exe", "cmdline": [EXE, "--host-daemon"], "username": "PC\\guest"},
            {"pid": 51, "ppid": 1, "name": "GabeSphereCompanionTool.exe", "cmdline": [EXE, "--host-daemon"], "username": None},
            # A source checkout's daemon.
            {"pid": 70, "ppid": 1, "name": "python.exe", "cmdline": ["python.exe", r"C:\src\main.py", "--host-bridge"], "username": self.ME},
            # This process.
            {"pid": me, "ppid": 1, "name": "GabeSphereCompanionTool.exe", "cmdline": [EXE, "--host-daemon"], "username": self.ME},
        ]

    def _list(self, frozen):
        fake = _FakePsutil(self._rows(), self.ME)
        with mock.patch.dict(sys.modules, {"psutil": fake}), mock.patch.object(
            sys, "frozen", frozen, create=True
        ), mock.patch.object(hd, "daemon_command", lambda: [EXE, "--host-daemon"]):
            return hd._windows_daemon_pids()  # noqa: SLF001

    def test_built_copy_lists_each_daemon_program_once(self):
        self.assertEqual(self._list(frozen=True), [11, 20])

    def test_source_checkout_also_lists_its_python_daemon(self):
        self.assertEqual(self._list(frozen=False), [11, 20, 70])


class _FakeFirewall:
    """netsh advfirewall as far as rules by name go."""

    def __init__(self, existing=None):
        self.rules = dict(existing or {})
        self.adds = []
        self.deletes = []

    def show(self, cmd, **_kwargs):
        name = [a for a in cmd if a.startswith("name=")][0][5:]
        count = self.rules.get(name, 0)
        if not count:
            return types.SimpleNamespace(returncode=1, stdout="No rules match the specified criteria.\n")
        block = (
            "\nRule Name:                            {0}\n"
            "----------------------------------------------------------------------\n"
            "Enabled:                              Yes\nDirection:                            In\n"
        ).format(name)
        return types.SimpleNamespace(returncode=0, stdout=block * count + "Ok.\n\n")

    def run(self, cmd, timeout=20):
        name = [a for a in cmd if a.startswith("name=")][0][5:]
        if cmd[3] == "add":
            self.adds.append(name)
            self.rules[name] = self.rules.get(name, 0) + 1
        elif cmd[3] == "delete":
            self.deletes.append(name)
            self.rules[name] = 0
        return True


class FirewallTests(unittest.TestCase):
    NAMES = [host_stack.windows_firewall_rule_name("TCP", p) for p in host_stack.TCP_PORTS] + [
        host_stack.windows_firewall_rule_name("UDP", p) for p in host_stack.UDP_PORTS
    ]

    def _open(self, fw):
        with _windows(), mock.patch("host_tuning.win_subprocess.run_hidden", fw.show), mock.patch.object(
            host_stack, "_run", fw.run
        ):
            return host_stack.open_windows_firewall()

    def test_running_setup_again_adds_no_rule(self):
        fw = _FakeFirewall()
        self._open(fw)
        self.assertEqual(sorted(fw.adds), sorted(self.NAMES))
        fw.adds.clear()
        result = self._open(fw)
        self._open(fw)
        self.assertEqual(fw.adds, [])
        self.assertTrue(all(row.get("existing") for row in result["rules"]))
        self.assertEqual(set(fw.rules.values()), {1})

    def test_duplicates_from_earlier_versions_become_one_rule(self):
        name = host_stack.windows_firewall_rule_name("TCP", 47998)
        fw = _FakeFirewall({n: 1 for n in self.NAMES})
        fw.rules[name] = 7
        result = self._open(fw)
        self.assertEqual(fw.deletes, [name])
        self.assertEqual(fw.adds, [name])
        self.assertEqual(fw.rules[name], 1)
        row = [r for r in result["rules"] if r["proto"] == "TCP" and r["port"] == 47998][0]
        self.assertEqual(row["replaced"], 7)

    def test_rule_names_are_the_ones_earlier_versions_used(self):
        self.assertEqual(host_stack.windows_firewall_rule_name("UDP", 48020), "GameSphere Companion UDP 48020")


if __name__ == "__main__":
    unittest.main()
