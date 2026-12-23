"""A Linux update puts the running host daemon on the new code.

Up to 1.5.44 the installer only ran `systemctl --user enable --now`, which leaves a daemon that
is already running alone, and the updater exits before its own restart step on a git install, so
new daemon code ran only after a reboot. gs_refresh_host_bridge restarts the daemon, and while a
stream is running it re-checks every 10 minutes through a transient systemd timer instead.

systemctl, systemd-run and curl are fakes on PATH that log their arguments, so nothing here
touches the machine's real systemd or Sunshine.
"""

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "scripts" / "linux-autoupdate-lib.sh"
REFRESH = ROOT / "scripts" / "gamesphere-host-bridge-refresh.sh"

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $*" >> "$FAKE_LOG"
case "$*" in
  *is-active*) [[ "${FAKE_ACTIVE:-0}" == 1 ]] && exit 0 || exit 3 ;;
  *list-timers*) [[ -n "${FAKE_PENDING:-}" ]] && echo "$FAKE_PENDING"; exit 0 ;;
  *restart*) exit "${FAKE_RESTART_RC:-0}" ;;
  *) exit 0 ;;
esac
"""
FAKE_SYSTEMD_RUN = """#!/usr/bin/env bash
echo "systemd-run $*" >> "$FAKE_LOG"
exit "${FAKE_RUN_RC:-0}"
"""
FAKE_CURL = """#!/usr/bin/env bash
echo "curl $*" >> "$FAKE_LOG"
if [[ -n "${FAKE_SERVERINFO:-}" ]]; then printf '%s' "$FAKE_SERVERINFO"; exit 0; fi
exit 7
"""

SERVERINFO = (
    '<?xml version="1.0" encoding="utf-8"?><root status_code="200"><hostname>bazzite</hostname>'
    "<appversion>7.1.431.-1</appversion><currentgame>{game}</currentgame>"
    "<state>SUNSHINE_SERVER_FREE</state></root>"
)


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "bash helpers (Linux installs)")
class RefreshHostBridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gs-bridge-refresh-"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, body in (("systemctl", FAKE_SYSTEMCTL), ("systemd-run", FAKE_SYSTEMD_RUN),
                           ("curl", FAKE_CURL)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.flags = self.tmp / "runtime"
        self.flags.mkdir()
        self.log = self.tmp / "calls.log"
        self.log.write_text("")
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.tmp),
            "FAKE_LOG": str(self.log),
            "GAMESPHERE_IMPORT_DIR": str(ROOT),
            "GAMESPHERE_STREAM_FLAG_DIR": str(self.flags),
        }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_lib(self, snippet, **env):
        script = f'set -euo pipefail\nsource "{LIB}"\n{snippet}\n'
        return subprocess.run(["bash", "-c", script], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def calls(self):
        return self.log.read_text().splitlines()

    def restarted(self):
        return any(c == "systemctl --user restart gamesphere-host-bridge.service" for c in self.calls())

    def scheduled(self):
        return [c for c in self.calls() if c.startswith("systemd-run ")]

    def flag(self, age_s=0.0):
        path = self.flags / "gamesphere-stream-active"
        path.write_text("")
        when = time.time() - age_s
        os.utime(path, (when, when))

    def test_daemon_not_running_is_left_alone(self):
        r = self.run_lib("gs_refresh_host_bridge 0", FAKE_ACTIVE="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.restarted())
        self.assertEqual(self.scheduled(), [])

    def test_no_stream_restarts_now(self):
        r = self.run_lib("gs_refresh_host_bridge 0", FAKE_ACTIVE="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.restarted())
        self.assertEqual(self.scheduled(), [])
        self.assertIn("on the new version", r.stdout)

    def test_sunshine_reporting_no_app_restarts_now(self):
        r = self.run_lib("gs_refresh_host_bridge 0", FAKE_ACTIVE="1",
                         FAKE_SERVERINFO=SERVERINFO.format(game="0"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.restarted())

    def test_app_running_in_sunshine_waits_for_it_to_end(self):
        r = self.run_lib("gs_refresh_host_bridge 0", FAKE_ACTIVE="1",
                         FAKE_SERVERINFO=SERVERINFO.format(game="881348"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.restarted())
        runs = self.scheduled()
        self.assertEqual(len(runs), 1, self.calls())
        self.assertIn("--user", runs[0])
        self.assertIn("--on-active=10min", runs[0])
        self.assertIn(f"--setenv=GAMESPHERE_IMPORT_DIR={ROOT}", runs[0])
        self.assertTrue(runs[0].endswith(f"{REFRESH} 1"), runs[0])
        self.assertIn("once it ends", r.stdout)

    def test_fresh_session_flag_waits(self):
        self.flag(age_s=60)
        r = self.run_lib("gs_refresh_host_bridge 0", FAKE_ACTIVE="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.restarted())
        self.assertEqual(len(self.scheduled()), 1)

    def test_session_flag_older_than_six_hours_is_ignored(self):
        self.flag(age_s=7 * 3600)
        r = self.run_lib("gs_refresh_host_bridge 0", FAKE_ACTIVE="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.restarted())

    def test_bazzite_stream_flag_counts_too(self):
        (self.flags / "sunshine-stream-active").write_text("")
        r = self.run_lib("gs_refresh_host_bridge 0", FAKE_ACTIVE="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.restarted())

    def test_restarts_anyway_after_the_last_check(self):
        self.flag()
        r = self.run_lib("gs_refresh_host_bridge 144 retry", FAKE_ACTIVE="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.restarted())
        self.assertEqual(self.scheduled(), [])

    def test_a_waiting_check_is_not_doubled(self):
        self.flag()
        r = self.run_lib("gs_refresh_host_bridge 0", FAKE_ACTIVE="1",
                         FAKE_PENDING="Wed 2026-12-23 22:15:00 EST 9min - - "
                                      "gamesphere-host-bridge-refresh-1-1.timer x.service")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.scheduled(), [])
        self.assertFalse(self.restarted())
        self.assertIn("already waiting", r.stdout)

    def test_a_check_re_arms_itself_even_while_its_timer_is_listed(self):
        self.flag()
        r = self.run_lib("gs_refresh_host_bridge 3 retry", FAKE_ACTIVE="1",
                         FAKE_PENDING="... gamesphere-host-bridge-refresh-1-3.timer ...")
        self.assertEqual(r.returncode, 0, r.stderr)
        runs = self.scheduled()
        self.assertEqual(len(runs), 1, self.calls())
        self.assertTrue(runs[0].endswith(f"{REFRESH} 4"), runs[0])

    def test_without_a_timer_it_says_reboot(self):
        self.flag()
        r = self.run_lib("gs_refresh_host_bridge 0", FAKE_ACTIVE="1", FAKE_RUN_RC="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.restarted())
        self.assertIn("after the next reboot", r.stderr)

    def test_refresh_script_restarts_once_the_stream_has_ended(self):
        r = subprocess.run(["bash", str(REFRESH), "5"], env={**self.env, "FAKE_ACTIVE": "1"},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.restarted())

    def test_refresh_script_checks_again_while_streaming(self):
        self.flag()
        r = subprocess.run(["bash", str(REFRESH), "5"], env={**self.env, "FAKE_ACTIVE": "1"},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.restarted())
        runs = self.scheduled()
        self.assertEqual(len(runs), 1, self.calls())
        self.assertTrue(runs[0].endswith(f"{REFRESH} 6"), runs[0])
        self.assertEqual(r.stdout, "")

    def _enable(self, active):
        snippet = (
            "gs_write_host_bridge_wrapper() { :; }\n"
            "gs_prepare_user_systemd() { :; }\n"
            "gs_install_linux_host_stack() { :; }\n"
            f'gs_enable_host_bridge "{self.tmp}/units"'
        )
        return self.run_lib(snippet, FAKE_ACTIVE=active)

    def test_install_restarts_a_daemon_that_was_already_running(self):
        r = self._enable("1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("systemctl --user enable --now gamesphere-host-bridge.service", self.calls())
        self.assertTrue(self.restarted())

    def test_install_only_starts_a_daemon_that_was_not_running(self):
        r = self._enable("0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("systemctl --user enable --now gamesphere-host-bridge.service", self.calls())
        self.assertFalse(self.restarted())


@unittest.skipIf(os.name == "nt", "bash updater")
class UpdaterLeavesAnUnchangedDaemonAloneTest(unittest.TestCase):
    def test_update_check_without_an_update_does_not_restart_the_daemon(self):
        text = (ROOT / "scripts" / "gamesphere-import-update.sh").read_text()
        tail = text[text.index('LIB="$INSTALL_DIR/scripts/linux-autoupdate-lib.sh"'):]
        self.assertNotIn("gs_restart_host_bridge_only", tail)
        self.assertIn('if [[ "$updated" -eq 1 && -f "$LIB" ]]; then', tail)


if __name__ == "__main__":
    unittest.main()
