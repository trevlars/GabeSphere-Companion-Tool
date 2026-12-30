"""The Steam close helper must never kill Steam's own processes.

With the SteamRT3 Steam client, a game launch runs through Steam's own
steam-runtime-launch-client --alongside-steam and steam-runtime-supervisor
(and, with Decky's Launch Options, its ~/.dlo/run wrapper). They carry the
game's AppId, so scripts/gamesphere-steam-close.py matched them and killed
them together with the game. That broke Steam's launcher pipe
("CCrossProcessPipe::BWrite: Broken pipe"), Steam exited and Game Mode
restarted every time a game was quit through GabeSphere or a Sunshine undo
(seen on Trevor's HTPC on 2026-12-30: six Game Mode restarts in one morning).

Steam runs the real game tree in its own systemd scope,
app-steam-app<appid>-<pid>.scope; Steam's helpers stay in the Steam client's
cgroup (gamescope-session-plus@...). On Linux the helper now kills only the
processes in the game's scope, and when no target is in such a scope it still
never kills anything in the Steam client's session cgroup or named
steam-runtime-*.

Checked on the HTPC with Rocket League: a dry run listed only the 15 processes
of app-steam-app252950-<pid>.scope, and a real close left Steam and gamescope
running with the same PIDs.
"""

from __future__ import annotations

import importlib.util
import os
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
HELPER = os.path.join(ROOT, "scripts", "gamesphere-steam-close.py")

_spec = importlib.util.spec_from_file_location("gamesphere_steam_close_scope", HELPER)
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

IDS = {"252950", "1086412011077632"}
SESSION = "/user.slice/user-1000.slice/user@1000.service/app.slice/gamescope-session-plus@ogui-steam.service"
SCOPE = "/user.slice/user-1000.slice/user@1000.service/app.slice/app-steam-app252950-2273898.scope"

# pid -> (comm, cgroup, cmdline), as seen on the HTPC during a Rocket League launch
PROCS = {
    2273893: ("steam-runtime-l", SESSION, "steam-runtime-launch-client --alongside-steam --directory= -- /home/bazzite/.dlo/run"),
    2273896: ("steam-runtime-s", SESSION, "steam-runtime-supervisor --terminate-when-signaled -- /home/bazzite/.dlo/run"),
    2273897: ("run", SESSION, "/bin/bash /home/bazzite/.dlo/run SteamLaunch AppId=252950 -- ..."),
    2273898: ("reaper", SCOPE, "/var/home/bazzite/.local/share/Steam/steamrt64/reaper SteamLaunch AppId=252950 -- ..."),
    2274038: ("wineserver", SCOPE, "/var/home/bazzite/.local/share/Steam/steamapps/common/Proton 11.0/files/bin/wineserver"),
    2274162: ("RocketLeague.ex", SCOPE, "S:\\steamapps\\common\\rocketleague\\Binaries\\Win64\\RocketLeague.exe"),
}
STEAM_HELPERS = {2273893, 2273896, 2273897}
GAME = {2273898, 2274038, 2274162}


def _fake_proc(procs):
    return (
        mock.patch.object(sc, "cgroup_of", lambda pid: procs[pid][1]),
        mock.patch.object(sc, "comm_of", lambda pid: procs[pid][0]),
        mock.patch.object(sc, "cmdline_of", lambda pid: procs[pid][2]),
    )


class GameScopeTests(unittest.TestCase):
    def _only(self, targets, procs=PROCS):
        patches = _fake_proc(procs)
        for p in patches:
            p.start()
        try:
            return sc.only_game_scope(set(targets), IDS)
        finally:
            for p in patches:
                p.stop()

    def test_only_the_games_scope_is_kept_and_steams_launch_helpers_are_left_alone(self):
        self.assertEqual(self._only(PROCS), GAME)

    def test_without_a_scope_the_steam_session_and_steam_runtime_helpers_are_still_protected(self):
        procs = {
            1: ("steam-runtime-l", SESSION, "steam-runtime-launch-client --alongside-steam"),
            2: ("run", SESSION, "/bin/bash /home/bazzite/.dlo/run SteamLaunch AppId=252950"),
            3: ("steam-runtime-s", "/user.slice/elsewhere.scope", "steam-runtime-supervisor"),
            4: ("game.exe", "/user.slice/user-1000.slice/session-2.scope", "Z:\\game.exe"),
        }
        self.assertEqual(self._only(procs, procs), {4})

    def test_another_games_scope_does_not_count_as_this_games_scope(self):
        procs = {
            5: ("other.exe", "/app.slice/app-steam-app999-5.scope", "Z:\\other.exe"),
            6: ("run", SESSION, "/bin/bash /home/bazzite/.dlo/run"),
        }
        # No target is in app-steam-app252950-*: fall back to "never the Steam session".
        self.assertEqual(self._only(procs, procs), {5})

    def test_cgroup_of_reads_the_unified_hierarchy_path(self):
        with mock.patch.object(sc, "read_text", lambda path: "0::%s\n" % SCOPE):
            self.assertEqual(sc.cgroup_of(2273898), SCOPE)
        with mock.patch.object(sc, "read_text", side_effect=OSError("gone")):
            self.assertEqual(sc.cgroup_of(1), "")
        self.assertTrue(sc.STEAM_SCOPE_RE.search(SCOPE))
        self.assertEqual(sc.STEAM_SCOPE_RE.search(SCOPE).group(1), "252950")

    def test_collect_targets_applies_the_scope_filter_on_linux(self):
        class FakeDir:
            def __init__(self, name):
                self.name = name

        class FakeProc:
            def __init__(self, *_a):
                pass

            def iterdir(self):
                return [FakeDir(str(p)) for p in PROCS] + [FakeDir("self")]

        patches = list(_fake_proc(PROCS)) + [
            mock.patch.object(sc, "IS_LINUX", True),
            mock.patch.object(sc, "IS_DARWIN", False),
            mock.patch.object(sc, "IS_WIN", False),
            mock.patch.object(sc, "Path", FakeProc),
            mock.patch.object(sc, "pid_matches_linux", lambda pid, ids, needles, exes: True),
            mock.patch.object(sc, "descendants", lambda pid: {pid}),
            mock.patch.object(sc, "exe_of", lambda pid: ""),
            mock.patch.object(sc, "is_protected", lambda cmd, exe="", name="": False),
        ]
        for p in patches:
            p.start()
        try:
            targets, roots, _scanned = sc.collect_targets(IDS, [], [])
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(roots, set(PROCS))
        self.assertEqual(set(targets), GAME)
        self.assertFalse(STEAM_HELPERS & set(targets))
        # children first, the reaper last
        self.assertEqual(targets[-1], 2273898)


if __name__ == "__main__":
    unittest.main()
