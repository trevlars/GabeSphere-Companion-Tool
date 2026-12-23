"""What the host is playing right now, for bridge RUNNING.

GAMESTATE follows the last launch Sunshine logged as ``Executing: ["…"]`` (Windows Sunshine's wording). On Linux, Sunshine
logs ``Spawning [setsid steam steam://rungameid/…]`` instead, and the launch command exits as soon as Steam has the request, so
GAMESTATE stays ``idle`` while the game runs. RUNNING reads the process table instead, so a client can tell whether the PC is
in use before it starts a stream (GabeSphere Kids on the Switch 2 checks it before waking a game on the TV):

- Steam games: Steam starts every game, and every non-Steam shortcut it launches, under its reaper:
  ``reaper SteamLaunch AppId=<id> -- …`` (Linux, SteamOS, Bazzite). On Windows the registry's
  ``HKCU\\Software\\Valve\\Steam\\RunningAppID`` holds the running app (0: none).
- Media players playing on the host (mpv, VLC, Kodi, Jellyfin Media Player, Celluloid): a film on the TV.

Reply: ``{"v": 1, "busy": bool, "games": [{"appId", "name", "kind", "pid"}], "media": [{"name", "pid"}], "streamActive": bool}``.
``kind`` is ``steam`` or ``shortcut`` (a non-Steam game Steam launched). ``busy`` is true when anything is listed; a client that
wants to resume its own game compares ``appId`` / ``name`` itself. ``streamActive`` is the daemon's Sunshine session flag.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from typing import Any, Dict, Iterable, List, Optional

MEDIA_PLAYERS = {
    "mpv": "mpv",
    "vlc": "VLC",
    "kodi": "Kodi",
    "kodi.bin": "Kodi",
    "kodi-x11": "Kodi",
    "kodi-wayland": "Kodi",
    "jellyfinmediaplayer": "Jellyfin Media Player",
    "jellyfin-desktop": "Jellyfin Media Player",
    "celluloid": "Celluloid",
}

_APPID = re.compile(r"^AppId=(\d+)$", re.I)
_NAME = re.compile(r'"name"\s+"([^"]*)"', re.I)
_PATH = re.compile(r'"path"\s+"([^"]*)"', re.I)


def _iter_procs() -> Iterable[Dict[str, Any]]:
    try:
        import psutil
    except ImportError:  # (the bridge always has it; the tests pass their own process list)
        return []
    out: List[Dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            out.append(dict(proc.info))
        except Exception:
            continue
    return out


def steam_launches(procs: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """AppId -> pid of each game Steam's reaper is running (its cmdline: ``… reaper SteamLaunch AppId=<id> -- …``)."""
    found: Dict[str, int] = {}
    for info in procs:
        cmd = info.get("cmdline") or []
        if not isinstance(cmd, (list, tuple)) or "SteamLaunch" not in cmd:
            continue
        for token in cmd[cmd.index("SteamLaunch") + 1:]:
            if token == "--":
                break
            m = _APPID.match(str(token))
            if m and m.group(1) != "0":
                found.setdefault(m.group(1), int(info.get("pid") or 0))
                break
    return found


def windows_running_app_id() -> Optional[str]:
    """Steam's own note of the running app on Windows (RunningAppID; 0 when none)."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            value, _kind = winreg.QueryValueEx(key, "RunningAppID")
        value = int(value or 0)
        return str(value) if value else None
    except Exception:
        return None


def media_players(procs: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for info in procs:
        name = (info.get("name") or "").lower()
        label = MEDIA_PLAYERS.get(name)
        if label and label not in seen:
            seen.add(label)
            out.append({"name": label, "pid": int(info.get("pid") or 0)})
    return out


def _steamapps_dirs(library_vdf_path: str) -> List[str]:
    dirs: List[str] = []
    if not library_vdf_path:
        return dirs
    primary = os.path.dirname(os.path.abspath(library_vdf_path))
    dirs.append(primary)
    try:
        with open(library_vdf_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return dirs
    for base in _PATH.findall(text):
        candidate = os.path.join(base.replace("\\\\", "\\"), "steamapps")
        if candidate not in dirs:
            dirs.append(candidate)
    return dirs


def app_name(app_id: str, library_vdf_path: str) -> str:
    """A Steam app's name from its local appmanifest (no network)."""
    for steamapps in _steamapps_dirs(library_vdf_path):
        path = os.path.join(steamapps, f"appmanifest_{app_id}.acf")
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                m = _NAME.search(fh.read())
        except OSError:
            continue
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ""


def shortcut_names(library_vdf_path: str) -> Dict[str, str]:
    """Non-Steam shortcuts' names by their app id (shortcuts.vdf, through steam_playtime's reader)."""
    try:
        from host_tuning import steam_playtime

        root = os.path.dirname(os.path.dirname(os.path.abspath(library_vdf_path)))
        records = steam_playtime.load_shortcut_playtimes(root)
    except Exception as exc:
        logging.debug("RUNNING: shortcut names unavailable: %s", exc)
        return {}
    return {k: str(v.get("name") or "") for k, v in records.items() if isinstance(v, dict)}


def _library_vdf_path() -> str:
    try:
        from host_tuning.config import load_config

        path = getattr(load_config(), "steam_library_vdf_path", "") or ""
    except Exception:
        path = ""
    if path and os.path.isfile(path):
        return path
    home = os.path.expanduser("~")
    for candidate in (
        os.path.join(home, ".local/share/Steam/steamapps/libraryfolders.vdf"),
        os.path.join(home, ".steam/steam/steamapps/libraryfolders.vdf"),
        os.path.join(home, ".var/app/com.valvesoftware.Steam/data/Steam/steamapps/libraryfolders.vdf"),
        "C:/Program Files (x86)/Steam/steamapps/libraryfolders.vdf",
        "C:/Program Files/Steam/steamapps/libraryfolders.vdf",
    ):
        if os.path.isfile(candidate):
            return candidate
    return ""


def running(stream_active: bool = False, procs: Optional[List[Dict[str, Any]]] = None,
            library_vdf_path: Optional[str] = None) -> Dict[str, Any]:
    procs = list(_iter_procs()) if procs is None else procs
    library = _library_vdf_path() if library_vdf_path is None else library_vdf_path
    launches = steam_launches(procs)
    win_id = windows_running_app_id()
    if win_id and win_id not in launches:
        launches[win_id] = 0
    shortcuts: Optional[Dict[str, str]] = None
    games: List[Dict[str, Any]] = []
    for app_id, pid in launches.items():
        name = app_name(app_id, library) if library else ""
        kind = "steam"
        if not name:
            if shortcuts is None:
                shortcuts = shortcut_names(library) if library else {}
            if app_id in shortcuts:
                name, kind = shortcuts[app_id], "shortcut"
            elif int(app_id) > 0x7FFFFFFF:  # (shortcut ids have the top bit set; a Steam app id never does)
                kind = "shortcut"
        games.append({"appId": app_id, "name": name, "kind": kind, "pid": pid})
    media = media_players(procs)
    return {"v": 1, "busy": bool(games or media), "games": games, "media": media, "streamActive": bool(stream_active)}


def running_json(stream_active: bool = False) -> str:
    try:
        return json.dumps(running(stream_active))
    except Exception as exc:  # (never take the bridge down: say nothing is known)
        logging.warning("RUNNING failed: %s", exc)
        return json.dumps({"v": 1, "busy": False, "games": [], "media": [], "streamActive": bool(stream_active), "error": str(exc)})
