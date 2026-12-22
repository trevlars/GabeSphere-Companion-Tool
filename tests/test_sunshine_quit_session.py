"""SESSIONEND host_quit closes the game that session streamed, and nothing else.

The app sends SESSIONEND {"reason": "host_quit", "game", "store"} when a
stream is quit, and again when it is left or swapped, so it can be handled
after the session's game is gone and another has started. Up to 1.5.42 the
Companion closed whatever Sunshine's currentgame was then, asking again 0.6 s
later when nothing ran, and fed Sunshine app ids to the Steam close helper as
if they were Steam AppIDs.

Here Sunshine answers from a script of serverinfo replies and the close
helpers are not started: the test records what would have been started.
"""

from __future__ import annotations

import http.server
import os
import sys
import threading
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from host_tuning import sunshine_quit  # noqa: E402

# apps.json as the importer writes it; Sunshine versions that number apps by
# position give these the ids 1 to 4.
APPS = [
    {"name": "Desktop", "image-path": "desktop.png"},
    {"name": "Steam Big Picture", "detached": ["steam steam://open/bigpicture"]},
    {"name": "Hades", "detached": ["steam steam://rungameid/1145360"]},
    {"name": "Celeste", "detached": ["steam steam://rungameid/504230"]},
]
DESKTOP, BIG_PICTURE, HADES, CELESTE = "1", "2", "3", "4"
HASHED_HADES = "881448767"  # how Sunshine 0.21+ numbers an app: a hash, not a position
HADES_STEAM, CELESTE_STEAM = "1145360", "504230"


def _info(current):
    if current is None:
        return {}  # Sunshine did not answer
    state = "SUNSHINE_SERVER_BUSY" if current != "0" else "SUNSHINE_SERVER_FREE"
    return {"state": state, "currentgame": current}


class _Quit(unittest.TestCase):
    def run_quit(self, payload, currentgame_replies):
        """Handle one host_quit; returns (result, helpers started, serverinfo asks)."""
        replies = iter([_info(c) for c in currentgame_replies])
        asks = []

        def serverinfo():
            asks.append(1)
            return next(replies, _info("0"))

        started = []

        def spawn(helper, args, env=None):
            env = env or {}
            started.append(
                {
                    "helper": os.path.basename(helper),
                    "args": list(args),
                    "sunshine_id": env.get("GAMESPHERE_CLOSE_SUNSHINE_ID", ""),
                    "no_watch": env.get("GAMESPHERE_CLOSE_NO_WATCH", ""),
                }
            )
            return True

        with mock.patch.object(sunshine_quit, "_other_stream_clients_connected", return_value=False), mock.patch.object(
            sunshine_quit, "_serverinfo", serverinfo
        ), mock.patch.object(
            sunshine_quit, "_close_helper", lambda name: f"/fake/gamesphere-{name}-close.sh"
        ), mock.patch.object(sunshine_quit, "_spawn_helper", spawn), mock.patch(
            "host_tuning.sunshine_apps.load_apps", return_value=[dict(a) for a in APPS]
        ), mock.patch("time.sleep", lambda _s: None):
            result = sunshine_quit.close_current_game(payload)
        return result, started, len(asks)

    def steam_closes(self, started):
        return [s["args"][0] for s in started if s["helper"] == "gamesphere-steam-close.sh"]


class OldGameGoneNewGameStartedTests(_Quit):
    """The reported case: the session's app had no close recipe."""

    def test_desktop_session_then_a_game_starts_between_two_looks(self):
        result, started, asks = self.run_quit({"reason": "host_quit", "game": "Desktop"}, ["0", CELESTE])
        self.assertFalse(result)
        self.assertEqual(started, [], "the game started after the session ended was closed")
        self.assertEqual(asks, 1, "nothing ran, so there was nothing to wait for")

    def test_big_picture_session_then_a_game_starts_between_two_looks(self):
        result, started, _ = self.run_quit({"reason": "host_quit", "game": "Steam Big Picture"}, ["0", "0", HADES])
        self.assertFalse(result)
        self.assertEqual(started, [])

    def test_handled_after_the_new_game_is_already_running(self):
        result, started, _ = self.run_quit({"reason": "host_quit", "game": "Desktop"}, [CELESTE])
        self.assertFalse(result)
        self.assertEqual(started, [], "the game Sunshine ran when SESSIONEND was handled was closed")

    def test_a_game_session_closes_only_its_own_game_when_another_runs(self):
        result, started, _ = self.run_quit(
            {"reason": "host_quit", "game": "Hades", "store": "Steam"}, [CELESTE]
        )
        self.assertTrue(result)
        self.assertEqual(self.steam_closes(started), [HADES_STEAM])
        self.assertNotIn(CELESTE_STEAM, self.steam_closes(started))
        # Sunshine's own Quit App already watches for late Hades processes.
        self.assertEqual(started[0]["no_watch"], "1")

    def test_a_game_session_whose_game_already_ended_closes_it_by_name(self):
        result, started, _ = self.run_quit({"reason": "host_quit", "game": "Hades"}, ["0", CELESTE])
        self.assertTrue(result)
        self.assertEqual(self.steam_closes(started), [HADES_STEAM])


class SameGameTests(_Quit):
    def test_the_session_game_still_running_is_closed(self):
        result, started, _ = self.run_quit({"reason": "host_quit", "game": "Hades"}, [HADES])
        self.assertTrue(result)
        self.assertEqual(self.steam_closes(started), [HADES_STEAM])
        # Known Sunshine app: the helper's watcher can tell Hades being started again.
        self.assertEqual(started[0]["sunshine_id"], HADES)
        self.assertEqual(started[0]["no_watch"], "")

    def test_hashed_ids_still_close_the_session_game_by_name(self):
        result, started, _ = self.run_quit({"reason": "host_quit", "game": "Hades"}, [HASHED_HADES])
        self.assertTrue(result)
        self.assertEqual(self.steam_closes(started), [HADES_STEAM])

    def test_sunshine_answers_late_and_still_runs_the_session_game(self):
        result, started, asks = self.run_quit({"reason": "host_quit", "game": "Hades"}, [None, HADES])
        self.assertTrue(result)
        self.assertEqual(self.steam_closes(started), [HADES_STEAM])


class AppIdTests(_Quit):
    """``appId``: the Sunshine app id of the session, if the app sends it."""

    def test_app_id_confirms_the_running_app_where_ids_are_hashes(self):
        payload = {"reason": "host_quit", "game": "Hades", "appId": HASHED_HADES}
        result, started, _ = self.run_quit(payload, [HASHED_HADES])
        self.assertTrue(result)
        self.assertEqual(self.steam_closes(started), [HADES_STEAM])
        self.assertEqual(started[0]["sunshine_id"], HASHED_HADES)

    def test_app_id_of_another_app_leaves_the_running_app_alone(self):
        payload = {"reason": "host_quit", "game": "Hades", "appId": HADES}
        result, started, _ = self.run_quit(payload, [CELESTE])
        self.assertEqual(self.steam_closes(started), [HADES_STEAM])
        self.assertEqual(started[0]["sunshine_id"], HADES)

    def test_app_id_without_a_name_closes_the_confirmed_app(self):
        result, started, _ = self.run_quit({"reason": "host_quit", "appId": HADES}, [HADES])
        self.assertTrue(result)
        self.assertEqual(self.steam_closes(started), [HADES_STEAM])

    def test_bad_app_id_is_ignored(self):
        self.assertEqual(sunshine_quit._session_app_id({"appId": "0"}), "")  # noqa: SLF001
        self.assertEqual(sunshine_quit._session_app_id({"appId": "abc"}), "")  # noqa: SLF001
        self.assertEqual(sunshine_quit._session_app_id({"appId": 42}), "42")  # noqa: SLF001


class NoIdentityTests(_Quit):
    def test_bare_host_quit_closes_nothing_sunshine_runs(self):
        result, started, _ = self.run_quit({"reason": "host_quit"}, [CELESTE])
        self.assertFalse(result)
        self.assertEqual(started, [])

    def test_a_name_sunshine_does_not_know_closes_nothing(self):
        result, started, _ = self.run_quit({"reason": "host_quit", "game": "Not In Apps"}, [CELESTE])
        self.assertFalse(result)
        self.assertEqual(started, [])


class NoRecipeTests(_Quit):
    def test_a_sunshine_id_never_goes_to_the_steam_helper(self):
        """Desktop confirmed as the session's app: up to 1.5.42 this ran the Steam helper for AppID 1."""
        result, started, _ = self.run_quit({"reason": "host_quit", "game": "Desktop"}, [DESKTOP])
        self.assertFalse(result)
        self.assertEqual(started, [])

    def test_close_sunshine_app_without_recipe_starts_nothing(self):
        with mock.patch("host_tuning.sunshine_apps.load_apps", return_value=[dict(a) for a in APPS]), mock.patch.object(
            sunshine_quit, "_spawn_helper"
        ) as spawn:
            self.assertFalse(sunshine_quit.close_sunshine_app(BIG_PICTURE))
            self.assertFalse(sunshine_quit.close_sunshine_app(HASHED_HADES))
        spawn.assert_not_called()


class _FakeSunshine(http.server.BaseHTTPRequestHandler):
    replies: list = []

    def do_GET(self):  # noqa: N802 - http.server's name
        current = self.replies.pop(0) if self.replies else "0"
        body = (
            '<?xml version="1.0" encoding="utf-8"?><root status_code="200">'
            f"<hostname>pc</hostname><state>SUNSHINE_SERVER_{'BUSY' if current != '0' else 'FREE'}</state>"
            f"<currentgame>{current}</currentgame></root>"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class OverHttpTests(unittest.TestCase):
    """The same case through the real serverinfo request and XML reading."""

    def test_reported_case_against_a_fake_sunshine(self):
        _FakeSunshine.replies = ["0", CELESTE, CELESTE]
        server = http.server.HTTPServer(("127.0.0.1", 0), _FakeSunshine)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = "http://127.0.0.1:%d/serverinfo" % server.server_address[1]
        spawn = mock.Mock(return_value=True)
        with mock.patch.object(sunshine_quit, "_SERVERINFO_URL", url), mock.patch.object(
            sunshine_quit, "_other_stream_clients_connected", return_value=False
        ), mock.patch.object(sunshine_quit, "_close_helper", lambda name: "/fake/helper"), mock.patch.object(
            sunshine_quit, "_spawn_helper", spawn
        ), mock.patch("host_tuning.sunshine_apps.load_apps", return_value=[dict(a) for a in APPS]):
            self.assertEqual(sunshine_quit._serverinfo()["currentgame"], "0")  # noqa: SLF001
            _FakeSunshine.replies = ["0", CELESTE, CELESTE]
            self.assertFalse(sunshine_quit.close_current_game({"reason": "host_quit", "game": "Desktop"}))
            self.assertTrue(sunshine_quit.close_current_game({"reason": "host_quit", "game": "Celeste"}))
        self.assertEqual([c.args[1] for c in spawn.call_args_list], [[CELESTE_STEAM]])


if __name__ == "__main__":
    unittest.main()
