"""The daemon ends its dbus-monitor child when it exits.

The systemd unit uses KillMode=process, so stopping or restarting the daemon left its
dbus-monitor running; on the HTPC two had piled up by 2026-12-22, one of them 28 hours old.
"""

import subprocess
import unittest
from unittest import mock

from host_tuning import power_state


class _Proc:
    def __init__(self, running=True):
        self.stdout = iter(())
        self.running = running
        self.terminated = False
        self.killed = False

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


class _StuckProc(_Proc):
    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired("dbus-monitor", timeout)


class WatchCleanupTest(unittest.TestCase):
    def test_watcher_registers_its_child_for_exit(self):
        proc = _Proc()
        with mock.patch.object(power_state.subprocess, "Popen", return_value=proc), \
                mock.patch.object(power_state.atexit, "register") as register:
            power_state._linux_logind_watch()
        register.assert_called_once_with(power_state._stop_watch_process, proc)

    def test_exit_ends_a_running_child(self):
        proc = _Proc()
        power_state._stop_watch_process(proc)
        self.assertTrue(proc.terminated)
        self.assertFalse(proc.killed)

    def test_a_child_that_ignores_terminate_is_killed(self):
        proc = _StuckProc()
        power_state._stop_watch_process(proc)
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)

    def test_a_child_that_already_ended_is_left_alone(self):
        proc = _Proc(running=False)
        power_state._stop_watch_process(proc)
        self.assertFalse(proc.terminated)

    def test_no_dbus_monitor_registers_nothing(self):
        with mock.patch.object(power_state.subprocess, "Popen", side_effect=OSError("missing")), \
                mock.patch.object(power_state.atexit, "register") as register:
            power_state._linux_logind_watch()
        register.assert_not_called()


if __name__ == "__main__":
    unittest.main()
