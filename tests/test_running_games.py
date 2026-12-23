"""Bridge RUNNING: what the host is playing, from a process list (no live host or psutil needed)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _load(name: str):
    """Import a host_tuning submodule without pulling host_tuning.__init__ (psutil)."""
    import importlib.util

    path = os.path.join(ROOT, "host_tuning", f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"host_tuning.{name}", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


rg = _load("running_games")

# (as ps showed them on a Bazzite host streaming Journey: the launch wrapper's own command line names the reaper too)
JOURNEY = [
    {"pid": 155597, "name": "bash", "cmdline": ["/bin/bash", "/home/u/.dlo/run", "/home/u/.local/share/Steam/steamrt64/steam-launch-wrapper",
                                                "--oom-score-adjust", "900", "--", "/home/u/.local/share/Steam/steamrt64/reaper",
                                                "SteamLaunch", "AppId=638230", "--", "/x/SteamLinuxRuntime_4/_v2-entry-point"]},
    {"pid": 155598, "name": "reaper", "cmdline": ["/home/u/.local/share/Steam/steamrt64/reaper", "SteamLaunch", "AppId=638230", "--",
                                                  "/x/SteamLinuxRuntime_4/_v2-entry-point"]},
    {"pid": 155602, "name": "srt-bwrap", "cmdline": ["/x/srt-bwrap", "--args", "26", "/usr/lib/pressure-vessel/from-host/bin/pv-adverb"]},
    {"pid": 2000, "name": "steam", "cmdline": ["/home/u/.local/share/Steam/ubuntu12_32/steam", "-gamepadui"]},
]


def _library(tmp: str, manifests: dict, second: dict = None) -> str:
    steamapps = os.path.join(tmp, "Steam", "steamapps")
    os.makedirs(steamapps)
    other = os.path.join(tmp, "Games")
    lines = ['"libraryfolders"', "{", '\t"0"', "\t{", '\t\t"path"\t\t"%s"' % os.path.join(tmp, "Steam"), "\t}"]
    if second:
        os.makedirs(os.path.join(other, "steamapps"))
        lines += ['\t"1"', "\t{", '\t\t"path"\t\t"%s"' % other, "\t}"]
        for app_id, name in second.items():
            with open(os.path.join(other, "steamapps", f"appmanifest_{app_id}.acf"), "w") as fh:
                fh.write('"AppState"\n{\n\t"appid"\t\t"%s"\n\t"name"\t\t"%s"\n}\n' % (app_id, name))
    lines.append("}")
    path = os.path.join(steamapps, "libraryfolders.vdf")
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    for app_id, name in manifests.items():
        with open(os.path.join(steamapps, f"appmanifest_{app_id}.acf"), "w") as fh:
            fh.write('"AppState"\n{\n\t"appid"\t\t"%s"\n\t"name"\t\t"%s"\n}\n' % (app_id, name))
    return path


class RunningGamesTests(unittest.TestCase):
    def test_steam_game_named_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = _library(tmp, {"638230": "Journey"})
            out = rg.running(stream_active=True, procs=JOURNEY, library_vdf_path=lib)
        self.assertTrue(out["busy"])
        self.assertTrue(out["streamActive"])
        self.assertEqual(out["games"], [{"appId": "638230", "name": "Journey", "kind": "steam", "pid": 155597}])
        self.assertEqual(out["media"], [])

    def test_second_library_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = _library(tmp, {}, second={"638230": "Journey"})
            out = rg.running(procs=JOURNEY, library_vdf_path=lib)
        self.assertEqual(out["games"][0]["name"], "Journey")

    def test_shortcut_without_manifest(self):
        procs = [{"pid": 9, "name": "reaper", "cmdline": ["reaper", "SteamLaunch", "AppId=4279337694", "--", "/bin/sh"]}]
        with tempfile.TemporaryDirectory() as tmp:
            lib = _library(tmp, {})
            out = rg.running(procs=procs, library_vdf_path=lib)
        self.assertTrue(out["busy"])
        self.assertEqual(out["games"][0]["appId"], "4279337694")
        self.assertEqual(out["games"][0]["kind"], "shortcut")

    def test_app_id_zero_and_no_reaper_ignored(self):
        procs = [
            {"pid": 1, "name": "reaper", "cmdline": ["reaper", "SteamLaunch", "AppId=0", "--", "x"]},
            {"pid": 2, "name": "game", "cmdline": ["game", "AppId=638230"]},  # (no SteamLaunch: not Steam's reaper)
            {"pid": 3, "name": "odd", "cmdline": None},
        ]
        out = rg.running(procs=procs, library_vdf_path="")
        self.assertFalse(out["busy"])
        self.assertEqual(out["games"], [])

    def test_media_player_counts_as_busy(self):
        procs = [{"pid": 77, "name": "mpv", "cmdline": ["mpv", "--fs", "/films/Grinch.mkv"]},
                 {"pid": 78, "name": "mpv", "cmdline": ["mpv", "second"]}]
        out = rg.running(procs=procs, library_vdf_path="")
        self.assertTrue(out["busy"])
        self.assertEqual(out["media"], [{"name": "mpv", "pid": 77}])

    def test_idle_host(self):
        out = rg.running(procs=[JOURNEY[3]], library_vdf_path="")
        self.assertEqual(out, {"v": 1, "busy": False, "games": [], "media": [], "streamActive": False})

    def test_json_reply(self):
        reply = json.loads(rg.running_json(False))
        self.assertEqual(reply["v"], 1)
        self.assertIn("busy", reply)


if __name__ == "__main__":
    unittest.main()
