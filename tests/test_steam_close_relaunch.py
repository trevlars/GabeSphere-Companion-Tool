"""The Steam close helper's watcher must not kill a new launch of the same title.

After a quit, scripts/gamesphere-steam-close.py sweeps for the title's
processes and leaves a watcher that keeps killing them for WATCH_SEC (180 s),
for games whose real process starts late. Nothing stopped it when the same
title was started again, so quitting a Steam game and starting it again
within three minutes got the new launch killed. The helper now stands down
once Sunshine runs the game's app again after it had stopped.

The end-to-end cases run the real helper against real processes: a stand-in
"game" whose command line carries an AppId no real game has, and a stand-in
Sunshine that answers /serverinfo.
"""

from __future__ import annotations

import http.server
import importlib.util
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
HELPER = os.path.join(ROOT, "scripts", "gamesphere-steam-close.py")

_spec = importlib.util.spec_from_file_location("gamesphere_steam_close", HELPER)
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

APP = "777"  # the Sunshine app the game ran as


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GAMESPHERE_CLOSE", "SUNSHINE_", "APOLLO_"))}
    env.update(extra)
    return env


class RelaunchTests(unittest.TestCase):
    def _check(self, answers, *, sunshine_id=APP, seen_other=False):
        replies = iter(answers)
        relaunch = sc.Relaunch(sunshine_id, seen_other)
        with mock.patch.object(sc, "sunshine_current_app", lambda: next(replies)), mock.patch.object(sc, "log"):
            return [relaunch.check() for _ in answers], relaunch

    def test_the_app_still_running_since_before_the_quit_is_no_relaunch(self):
        # Host quit handled before Sunshine's /cancel: the game is still its app.
        results, _ = self._check([APP, APP])
        self.assertEqual(results, [False, False])

    def test_the_app_again_after_it_had_stopped_is_a_relaunch(self):
        results, relaunch = self._check(["0", "0", APP, "0"])
        self.assertEqual(results, [False, False, True, True])
        self.assertTrue(relaunch.detected)

    def test_another_app_is_no_relaunch_of_this_one(self):
        results, _ = self._check(["0", "123", "0"])
        self.assertEqual(results, [False, False, False])

    def test_seen_stopped_by_the_run_that_started_the_watcher(self):
        results, _ = self._check([APP], seen_other=True)
        self.assertEqual(results, [True])

    def test_no_answer_tells_nothing(self):
        results, relaunch = self._check([None, APP])
        self.assertEqual(results, [False, False])
        self.assertFalse(relaunch.seen_other)

    def test_without_the_sunshine_app_nothing_is_asked(self):
        with mock.patch.object(sc, "sunshine_current_app", side_effect=AssertionError("asked")):
            self.assertFalse(sc.Relaunch("", True).check())

    def test_app_id_comes_from_the_companion_or_from_sunshine(self):
        for env, want in (
            ({"GAMESPHERE_CLOSE_SUNSHINE_ID": "5", "SUNSHINE_APP_ID": "9"}, "5"),
            ({"SUNSHINE_APP_ID": "881448767"}, "881448767"),
            ({"APOLLO_APP_ID": "12"}, "12"),
            ({"SUNSHINE_APP_ID": "0"}, ""),
            ({"SUNSHINE_APP_ID": "x"}, ""),
            ({}, ""),
        ):
            with mock.patch.dict(os.environ, _clean_env(**env), clear=True):
                self.assertEqual(sc.sunshine_app_id(), want, env)


class SweepTests(unittest.TestCase):
    def test_nothing_is_killed_once_the_app_runs_again(self):
        sent = []
        relaunch = mock.Mock()
        relaunch.check.return_value = True
        with mock.patch.object(sc, "collect_targets", lambda *a: ([4242], {4242}, 10)), mock.patch.object(
            sc, "send", lambda pid, sig: sent.append(pid)
        ), mock.patch.object(sc, "log"):
            killed, _ = sc.sweep({"1"}, [], [], 5, relaunch)
        self.assertEqual(sent, [])
        self.assertEqual(killed, set())

    def test_the_check_comes_after_the_look(self):
        order = []
        relaunch = mock.Mock()
        relaunch.check.side_effect = lambda: order.append("check") or True
        with mock.patch.object(sc, "collect_targets", lambda *a: order.append("look") or ([], set(), 1)), mock.patch.object(sc, "log"):
            sc.sweep({"1"}, [], [], 5, relaunch)
        self.assertEqual(order[:2], ["look", "check"])


class MainTests(unittest.TestCase):
    def _main(self, env, relaunch_detected=False):
        spawned = []

        def fake_sweep(ids, needles, exes, seconds, relaunch=None):
            if relaunch is not None:
                relaunch.seen_other = True
                relaunch.detected = relaunch_detected
            return set(), set()

        with mock.patch.dict(os.environ, _clean_env(**env), clear=True), mock.patch.object(
            sc, "resolve_game_roots", lambda raw: ([], [])
        ), mock.patch.object(sc, "sweep", fake_sweep), mock.patch.object(
            sc, "collect_targets", lambda *a: ([], set(), 0)
        ), mock.patch.object(sc, "spawn_watcher", lambda raw, relaunch=None: spawned.append(relaunch)), mock.patch.object(
            sc, "log"
        ):
            code = sc.main(["4242424243", "--log", ""])
        return code, spawned

    def test_quit_app_hands_the_app_and_what_it_saw_to_the_watcher(self):
        code, spawned = self._main({"SUNSHINE_APP_ID": APP})
        self.assertEqual(code, 0)
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0].sunshine_id, APP)
        self.assertTrue(spawned[0].seen_other)

    def test_no_watcher_after_a_relaunch(self):
        _, spawned = self._main({"SUNSHINE_APP_ID": APP}, relaunch_detected=True)
        self.assertEqual(spawned, [])

    def test_no_watcher_when_the_companion_asks_for_none(self):
        _, spawned = self._main({"GAMESPHERE_CLOSE_NO_WATCH": "1"})
        self.assertEqual(spawned, [])

    def test_spawned_watcher_gets_the_app_and_what_was_seen(self):
        relaunch = sc.Relaunch(APP, True)
        popen = mock.Mock()
        with mock.patch.object(sc.subprocess, "Popen", popen), mock.patch.object(sc, "log"), mock.patch.object(sc, "DRY", False):
            sc.spawn_watcher("4242424243", relaunch)
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["GAMESPHERE_CLOSE_SUNSHINE_ID"], APP)
        self.assertEqual(env["GAMESPHERE_CLOSE_SEEN_OTHER"], "1")
        self.assertEqual(env["GAMESPHERE_CLOSE_WATCHER"], "1")


class _Sunshine(http.server.BaseHTTPRequestHandler):
    current = "0"

    def do_GET(self):  # noqa: N802 - http.server's name
        body = f'<root status_code="200"><currentgame>{type(self).current}</currentgame></root>'.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@unittest.skipIf(os.name == "nt", "Windows runs gamesphere-steam-close.ps1")
class RealProcessTests(unittest.TestCase):
    """The helper as Sunshine's Quit App runs it, against real processes."""

    STEAM_ID = "4242424243"  # no real game has this AppID

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gs-steam-close-")
        self.log = os.path.join(self.tmp, "close.log")
        self.procs = []
        self.sunshine = type("Sunshine", (_Sunshine,), {"current": "0"})
        self.server = http.server.HTTPServer(("127.0.0.1", 0), self.sunshine)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.server.shutdown()
        self.server.server_close()
        # A watcher still running (a failed case) is ours to end: its PID is in its lock file.
        lock = os.path.join(self.tmp, "gamesphere-steam-close.%s.watch.pid" % self.STEAM_ID)
        try:
            with open(lock, encoding="utf-8") as fh:
                watcher = int(fh.read().strip())
            shown = subprocess.run(["ps", "-p", str(watcher), "-o", "command="], capture_output=True, text=True)
            if "gamesphere-steam-close" in shown.stdout and "--watch" in shown.stdout:
                os.kill(watcher, 9)
        except (OSError, ValueError):
            pass
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _env(self, **extra):
        return _clean_env(
            HOME=self.tmp,  # no Steam library here: matching is by AppId only
            XDG_RUNTIME_DIR=self.tmp,
            GAMESPHERE_CLOSE_LOG=self.log,
            GAMESPHERE_CLOSE_SERVERINFO_URL="http://127.0.0.1:%d/serverinfo" % self.server.server_address[1],
            GAMESPHERE_CLOSE_FOREGROUND_SEC="3",
            GAMESPHERE_CLOSE_WATCH_SEC="25",
            **extra,
        )

    def _game(self, check_alive=True):
        """A process the helper takes for the title: its command line carries the AppId."""
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(90)", "AppId=%s" % self.STEAM_ID],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(proc)
        if check_alive:
            time.sleep(0.5)
            self.assertIsNone(proc.poll(), "the stand-in game ended at once\n" + self._log_text())
        return proc

    def _quit_app(self, **env):
        """Run the helper the way Sunshine's Quit App undo does."""
        return subprocess.run(
            [sys.executable, HELPER, self.STEAM_ID],
            env=self._env(**env),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _log_text(self):
        try:
            with open(self.log, encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return ""

    def _wait_log(self, needle, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if needle in self._log_text():
                return True
            time.sleep(0.2)
        return False

    def _ended(self, proc, seconds=10):
        try:
            proc.wait(timeout=seconds)
            return True
        except subprocess.TimeoutExpired:
            return False

    def test_starting_the_game_again_after_quit_app_is_left_alone(self):
        old = self._game()
        self.sunshine.current = "0"  # Sunshine has ended the app; its undo runs this helper
        ran = self._quit_app(SUNSHINE_APP_ID=APP)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertTrue(self._ended(old), "the quit game was not closed\n" + self._log_text())
        self.assertTrue(self._wait_log("spawned late-spawn watcher"), self._log_text())
        time.sleep(1.5)  # the watcher is looking

        # The same title is started again: Sunshine runs the app, then Steam starts the game.
        self.sunshine.current = APP
        new = self._game()
        self.assertTrue(self._wait_log("watcher stopped: app started again"), self._log_text())
        time.sleep(1.0)
        self.assertIsNone(new.poll(), "the new launch was killed\n" + self._log_text())

    def test_a_late_process_of_the_quit_game_is_still_killed(self):
        """The watcher's purpose, unchanged: no new launch, so a late process is the old game's."""
        self.sunshine.current = "0"
        ran = self._quit_app(SUNSHINE_APP_ID=APP)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertTrue(self._wait_log("spawned late-spawn watcher"), self._log_text())
        time.sleep(1.5)
        late = self._game(check_alive=False)  # the watcher may end it within moments
        self.assertTrue(self._ended(late, 15), "the late process was not killed\n" + self._log_text())
        self.assertTrue(self._wait_log("watcher done"), self._log_text())

    def test_host_quit_before_sunshine_stops_the_app_still_closes_it(self):
        """Sunshine still runs the app (no /cancel yet): that is not a launch."""
        game = self._game()
        self.sunshine.current = APP
        ran = self._quit_app(GAMESPHERE_CLOSE_SUNSHINE_ID=APP, GAMESPHERE_CLOSE_NO_WATCH="1")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertTrue(self._ended(game), "the game was not closed\n" + self._log_text())
        self.assertIn("no late-spawn watcher", self._log_text())


if __name__ == "__main__":
    unittest.main()
