"""
GabeSphere Companion Tool — Windows GUI.
Configure paths, API key, and run the importer for Sunshine or Apollo.

The look follows the GabeSphere app's Settings screen and www.gabesphere.com:
a red gradient behind near-black cards, pill buttons, and small uppercase
kickers.
"""

import logging
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import webbrowser

from gs_updater import apply_update, auto_update_mode, check_for_update, format_notice
from gs_version import GITHUB_OWNER, GITHUB_REPO, __version__ as APP_VERSION
from mic_setup import platform_label, setup_mic

# Optional: request admin on Windows so we can write to Program Files (Sunshine/Apollo config).
# Disabled at startup so the GUI always opens; user can right-click exe -> Run as administrator if needed.
def _request_admin_and_rerun():
    if sys.platform != "win32":
        return
    try:
        import ctypes
        if ctypes.windll.shell32.IsUserAnAdmin():
            return  # Already admin
        # Re-launch with "runas" would exit this process and open GUI in elevated one,
        # which often leaves user with no visible window (UAC cancel or different session).
        # So we no longer do that here; GUI opens in current process.
    except Exception:
        pass

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

try:
    import customtkinter as ctk
    HAS_CTK = True
except ImportError:  # the .exe bundles it; a bare checkout needs `uv sync`
    ctk = None
    HAS_CTK = False

# Env var names as used by main.py (load_dotenv + getenv)
ENV_KEYS = {
    "steam_library_vdf_path": "Steam library VDF path",
    "sunshine_apps_json_path": "Apps.json path",
    "sunshine_grids_folder": "Thumbnails folder",
    "steamgriddb_api_key": "SteamGridDB API key (optional; uses Steam CDN if empty)",
    "STEAM_EXE_PATH": "Steam executable (optional)",
    "SUNSHINE_EXE_PATH": "Host executable (optional)",
    "EPIC_MANIFESTS_PATH": "Epic Games manifests folder (optional)",
    "CUSTOM_GAMES_JSON_PATH": "Custom games JSON path (optional)",
    "XBOX_GAMES_FOLDERS": "Xbox/Windows games folder(s) (optional)",
    "SUNSHINE_SHORTCUTS_FOLDER": "Shortcuts folder (optional)",
}

# Default Windows paths per streaming host (main.py uses same env var names for both)
HOST_DEFAULTS = {
    "sunshine": {
        "steam_library_vdf_path": "C:/Program Files (x86)/Steam/steamapps/libraryfolders.vdf",
        "sunshine_apps_json_path": "C:/Program Files/Sunshine/config/apps.json",
        "sunshine_grids_folder": "C:/Sunshine_Thumbnails",
        "steamgriddb_api_key": "",
        "STEAM_EXE_PATH": "C:/Program Files (x86)/Steam/steam.exe",
        "SUNSHINE_EXE_PATH": "C:/Program Files/Sunshine/sunshine.exe",
        "EPIC_MANIFESTS_PATH": "C:/ProgramData/Epic/EpicGamesLauncher/Data/Manifests",
        "CUSTOM_GAMES_JSON_PATH": "",
        "XBOX_GAMES_FOLDERS": "C:/XboxGames",
        "SUNSHINE_SHORTCUTS_FOLDER": "",
    },
    "apollo": {
        "steam_library_vdf_path": "C:/Program Files (x86)/Steam/steamapps/libraryfolders.vdf",
        "sunshine_apps_json_path": "C:/Program Files/Apollo/config/apps.json",
        "sunshine_grids_folder": "C:/Apollo_Thumbnails",
        "steamgriddb_api_key": "",
        "STEAM_EXE_PATH": "C:/Program Files (x86)/Steam/steam.exe",
        "SUNSHINE_EXE_PATH": "C:/Program Files/Apollo/sunshine.exe",
        "EPIC_MANIFESTS_PATH": "C:/ProgramData/Epic/EpicGamesLauncher/Data/Manifests",
        "CUSTOM_GAMES_JSON_PATH": "",
        "XBOX_GAMES_FOLDERS": "C:/XboxGames",
        "SUNSHINE_SHORTCUTS_FOLDER": "",
    },
}

# For backwards compatibility (default host)
DEFAULTS = HOST_DEFAULTS["sunshine"]


def _base_dir():
    """Base directory for .env and main.py (script dir, or exe dir when frozen)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def get_dotenv_path():
    """Path to .env in the same directory as this script (or the .exe when frozen)."""
    return os.path.join(_base_dir(), ".env")


def load_env_from_file():
    """Load key=value pairs from .env into a dict. Returns (values_dict, host)."""
    path = get_dotenv_path()
    out = dict(DEFAULTS)
    host = "sunshine"
    if not os.path.exists(path):
        return out, host
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip()
                if key == "HOST":
                    host = value.lower() if value.lower() in ("sunshine", "apollo") else "sunshine"
                    continue
                if key in ENV_KEYS:
                    # Remove surrounding quotes if present
                    if value.startswith('"') and value.endswith('"'):
                        value = value[1:-1]
                    if value.startswith("'") and value.endswith("'"):
                        value = value[1:-1]
                    out[key] = value
    return out, host


def save_env_to_file(values, host="sunshine"):
    """Write config dict to .env."""
    path = get_dotenv_path()
    lines = [
        "# GabeSphere Companion Tool configuration",
        "# Edit here or use the GUI. HOST = sunshine | apollo",
        "",
        f"HOST={host}",
        "",
    ]
    for key in ENV_KEYS:
        val = values.get(key, "")
        if " " in val or "#" in val:
            val = f'"{val}"'
        lines.append(f"{key}={val}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _run_importer_in_process(env_vars, dry_run, verbose, no_restart, log_queue, remove_games=False):
    """Run the importer in-process (used when frozen as .exe). Captures stdout to log_queue."""
    class QueueWriter:
        def __init__(self, q):
            self._q = q
        def write(self, s):
            if s:
                self._q.put(("out", s))
        def flush(self):
            pass

    base_dir = _base_dir()
    old_cwd = os.getcwd()
    old_stdout, old_stderr = sys.stdout, sys.stderr
    out = QueueWriter(log_queue)
    sys.stdout, sys.stderr = out, out
    # main.setup_logging() only configures logging the first time it runs in a
    # process: logging.basicConfig does nothing once the root logger has a
    # handler. So a second import from the same window logged to the first
    # run's queue, which nothing reads any more, and "Detailed log" only took
    # effect on the first run. Each run starts with no handlers and removes the
    # ones it added.
    root_logger = logging.getLogger()
    saved_handlers, saved_level = root_logger.handlers[:], root_logger.level
    for handler in saved_handlers:
        root_logger.removeHandler(handler)
    try:
        os.chdir(base_dir)
        for k, v in env_vars.items():
            if v:
                os.environ[k] = str(v)
        sys.argv = ["main.py"]
        if remove_games:
            sys.argv.append("--remove-games")
        if dry_run:
            sys.argv.append("--dry-run")
        if verbose:
            sys.argv.append("--verbose")
        if no_restart:
            sys.argv.append("--no-restart")
        import main as main_mod
        main_mod.main()
    except SystemExit as e:
        if e.code and e.code != 0:
            log_queue.put(("err", f"\nExited with code {e.code}\n"))
    except Exception as e:
        log_queue.put(("err", str(e) + "\n"))
    finally:
        for handler in root_logger.handlers[:]:
            root_logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
        for handler in saved_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(saved_level)
        sys.stdout, sys.stderr = old_stdout, old_stderr
        os.chdir(old_cwd)
    log_queue.put(("done",))


def run_automation(env_vars, dry_run, verbose, no_restart, log_queue, remove_games=False):
    """Run main.py in a subprocess (or in-process when frozen) and push lines to log_queue. Puts ("done",) when finished."""
    base_dir = _base_dir()
    is_frozen = getattr(sys, "frozen", False)

    if is_frozen:
        _run_importer_in_process(env_vars, dry_run, verbose, no_restart, log_queue, remove_games)
        return

    main_py = os.path.join(base_dir, "main.py")
    if not os.path.exists(main_py):
        log_queue.put(("err", "main.py not found.\n"))
        log_queue.put(("done",))
        return
    env = os.environ.copy()
    for k, v in env_vars.items():
        if v:
            env[k] = v
    cmd = [sys.executable, main_py]
    if remove_games:
        cmd.append("--remove-games")
    if dry_run:
        cmd.append("--dry-run")
    if verbose:
        cmd.append("--verbose")
    if no_restart:
        cmd.append("--no-restart")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=base_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        for line in proc.stdout:
            log_queue.put(("out", line))
        try:
            # Bounded so a wedged importer cannot leave the buttons disabled forever.
            proc.wait(timeout=1800)
        except subprocess.TimeoutExpired:
            proc.kill()
            log_queue.put(("err", "\nImport timed out after 30 minutes and was stopped.\n"))
        if proc.returncode not in (0, None):
            log_queue.put(("err", f"\nProcess exited with code {proc.returncode}\n"))
    except Exception as e:
        log_queue.put(("err", str(e) + "\n"))
    log_queue.put(("done",))


# ---------------------------------------------------------------------------
# Look
# ---------------------------------------------------------------------------
# Colours come from the app's Settings screen and the website's D&J theme:
# a red gradient, near-black cards, the #e3150c accent and warm off-white ink.

INK = "#fbf3f0"
MUTED = "#c9b8b4"
FAINT = "#98837f"
KICKER = "#ffcfc4"
ACCENT = "#e3150c"
ACCENT_HOVER = "#f62c20"
ACCENT_DIM = "#6e1612"
OK = "#34d17a"
WARM = "#ffb547"
BAD = "#ff7b6f"

CARD = "#1d0b0a"
CARD_LINE = "#3a1b18"
WELL = "#120606"
WELL_LINE = "#3c1d1a"
WELL_FOCUS = "#b33a2d"
GHOST = "#351715"
GHOST_HOVER = "#48201c"
GHOST_LINE = "#4f2824"
TRACK = "#2f1311"
SWITCH_OFF = "#4a2622"

# Backdrop: brighter at the top left, deep red at the bottom, like the app.
_BG_STOPS = ((0.0, (0x80, 0x27, 0x1b)), (0.5, (0x62, 0x1a, 0x12)), (1.0, (0x33, 0x0d, 0x0a)))
_BG_GLOW = (0xa6, 0x36, 0x22)

# Layout, in unscaled pixels (CustomTkinter scales them for the display).
MARGIN = 20
GAP = 14
HEADER = 74
PAD = 20

_LOG_LINE = re.compile(r"^\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2})[,.]\d+ - ([A-Z]+) - (.*)$")


def _asset(name):
    """Path to a bundled asset (script dir, or the PyInstaller unpack dir)."""
    root = getattr(sys, "_MEIPASS", _base_dir())
    return os.path.join(root, "assets", name)


def _hex_to_rgb(hex_str):
    h = hex_str.lstrip("#")
    return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))


def _rgb_to_hex(r, g, b):
    return "#{:02x}{:02x}{:02x}".format(int(round(r)), int(round(g)), int(round(b)))


def _mix(a, b, t):
    """Blend colour ``a`` towards ``b`` by ``t`` (0..1). Hex in, hex out."""
    ra, ga, ba = _hex_to_rgb(a)
    rb, gb, bb = _hex_to_rgb(b)
    return _rgb_to_hex(ra + (rb - ra) * t, ga + (gb - ga) * t, ba + (bb - ba) * t)


def _bg_rgb(u, v):
    """Backdrop colour at (u, v), both 0..1 across the window."""
    t = min(1.0, max(0.0, 0.8 * v + 0.2 * u))
    for (t0, c0), (t1, c1) in zip(_BG_STOPS, _BG_STOPS[1:]):
        if t <= t1:
            k = (t - t0) / (t1 - t0)
            r, g, b = (c0[i] + (c1[i] - c0[i]) * k for i in range(3))
            break
    d = math.hypot((u - 0.1) / 0.8, v / 0.6)
    glow = max(0.0, 1.0 - d) ** 2 * 0.4
    return (
        r + (_BG_GLOW[0] - r) * glow,
        g + (_BG_GLOW[1] - g) * glow,
        b + (_BG_GLOW[2] - b) * glow,
    )


def _bg_hex(u, v):
    return _rgb_to_hex(*_bg_rgb(min(1.0, max(0.0, u)), min(1.0, max(0.0, v))))


def _render_backdrop(width, height):
    """The window backdrop as a PIL image: the gradient plus a little grain."""
    from PIL import Image, ImageChops

    gw, gh = 64, 48
    small = Image.new("RGB", (gw, gh))
    px = small.load()
    for j in range(gh):
        for i in range(gw):
            px[i, j] = tuple(int(round(c)) for c in _bg_rgb(i / (gw - 1), j / (gh - 1)))
    image = small.resize((width, height), Image.BICUBIC)
    # Grain keeps the gradient from banding, as on the website. Zero-mean, so
    # the colours sampled for card corners still match.
    grain = Image.effect_noise((width, height), 3.0).convert("RGB")
    return ImageChops.add(image, grain, 1.0, -128)


def _tracked(text):
    """Uppercase with hair spaces: Tk has no letter-spacing, the kickers need it."""
    return "\u200a".join(text.upper())


class _Type:
    """Font families, picked once Tk is up (Windows 10 and 11 ship different ones)."""

    display = text = strong = mono = "TkDefaultFont"
    strong_weight = "bold"

    @classmethod
    def resolve(cls, root):
        names = {name.lower(): name for name in tkfont.families(root)}

        def pick(*candidates):
            for candidate in candidates:
                if candidate.lower() in names:
                    return names[candidate.lower()]
            return None

        if sys.platform == "win32":
            cls.display = pick("Segoe UI Variable Display", "Segoe UI") or "Segoe UI"
            cls.text = pick("Segoe UI Variable Text", "Segoe UI") or "Segoe UI"
            semibold = pick("Segoe UI Variable Text Semibold", "Segoe UI Semibold")
            cls.mono = pick("Cascadia Mono", "Consolas") or "Courier New"
        elif sys.platform == "darwin":
            cls.display = pick("SF Pro Display", "Helvetica Neue") or "Helvetica"
            cls.text = pick("SF Pro Text", "Helvetica Neue") or "Helvetica"
            semibold = None
            cls.mono = pick("SF Mono", "Menlo") or "Courier"
        else:
            family = pick("Inter", "Cantarell", "Noto Sans", "DejaVu Sans") or "Sans"
            cls.display = cls.text = family
            semibold = None
            cls.mono = pick("JetBrains Mono", "DejaVu Sans Mono", "Noto Sans Mono") or "Monospace"
        if semibold:
            cls.strong, cls.strong_weight = semibold, "normal"
        else:
            cls.strong, cls.strong_weight = cls.text, "bold"


_FONTS = {}


def _font(kind="text", size=13):
    key = (kind, size)
    if key not in _FONTS:
        if kind == "display":
            _FONTS[key] = ctk.CTkFont(family=_Type.display, size=size, weight="bold")
        elif kind == "strong":
            _FONTS[key] = ctk.CTkFont(family=_Type.strong, size=size, weight=_Type.strong_weight)
        elif kind == "mono":
            _FONTS[key] = ctk.CTkFont(family=_Type.mono, size=size)
        else:
            _FONTS[key] = ctk.CTkFont(family=_Type.text, size=size)
    return _FONTS[key]


# Segoe Fluent Icons (Windows 11) and Segoe MDL2 Assets (Windows 10) share these.
_GLYPHS = {
    "folder": 0xE8B7,
    "mic": 0xE720,
    "refresh": 0xE72C,
    "play": 0xE768,
    "view": 0xE890,
    "copy": 0xE8C8,
    "clear": 0xE74D,
    "down": 0xE70D,
    "right": 0xE76C,
}
_IMAGES = {}


def _icon_font_path():
    if sys.platform != "win32":
        return None
    fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    for name in ("SegoeIcons.ttf", "segmdl2.ttf"):
        path = os.path.join(fonts, name)
        if os.path.isfile(path):
            return path
    return None


def _icon(name, size=16, color=INK):
    """A Windows icon-font glyph as a CTkImage, or None where that font is missing."""
    key = ("icon", name, size, color)
    if key not in _IMAGES:
        image = None
        path = _icon_font_path()
        if path and name in _GLYPHS:
            try:
                from PIL import Image, ImageDraw, ImageFont

                px = size * 4
                font = ImageFont.truetype(path, round(px * 0.9))
                glyph = Image.new("RGBA", (px, px), (0, 0, 0, 0))
                ImageDraw.Draw(glyph).text((px / 2, px / 2), chr(_GLYPHS[name]), font=font, fill=color, anchor="mm")
                image = ctk.CTkImage(light_image=glyph, dark_image=glyph, size=(size, size))
            except Exception:
                image = None
        _IMAGES[key] = image
    return _IMAGES[key]


def _dot(color, size=8):
    key = ("dot", color, size)
    if key not in _IMAGES:
        from PIL import Image, ImageDraw

        px = size * 4
        image = Image.new("RGBA", (px, px), (0, 0, 0, 0))
        ImageDraw.Draw(image).ellipse((0, 0, px - 1, px - 1), fill=color)
        _IMAGES[key] = ctk.CTkImage(light_image=image, dark_image=image, size=(size, size))
    return _IMAGES[key]


# What each setting is called on screen. ``{host}`` becomes Sunshine or Apollo.
_FIELDS = {
    "steam_library_vdf_path": ("Steam library", "file", (("Steam library list", "libraryfolders.vdf"), ("All files", "*.*"))),
    "sunshine_apps_json_path": ("{host} apps.json", "file", (("JSON", "*.json"), ("All files", "*.*"))),
    "sunshine_grids_folder": ("Cover art folder", "folder", None),
    "steamgriddb_api_key": ("SteamGridDB API key", "text", None),
    "STEAM_EXE_PATH": ("Steam app", "file", (("Programs", "*.exe"), ("All files", "*.*"))),
    "SUNSHINE_EXE_PATH": ("{host} app", "file", (("Programs", "*.exe"), ("All files", "*.*"))),
    "EPIC_MANIFESTS_PATH": ("Epic Games manifests", "folder", None),
    "XBOX_GAMES_FOLDERS": ("Xbox and Game Pass folders", "folder", None),
    "CUSTOM_GAMES_JSON_PATH": ("Custom games list", "file", (("JSON", "*.json"), ("All files", "*.*"))),
    "SUNSHINE_SHORTCUTS_FOLDER": ("Shortcuts folder", "folder", None),
}
_MAIN_FIELDS = ("steam_library_vdf_path", "sunshine_apps_json_path", "sunshine_grids_folder", "steamgriddb_api_key")
_MORE_FIELDS = (
    "STEAM_EXE_PATH",
    "SUNSHINE_EXE_PATH",
    "EPIC_MANIFESTS_PATH",
    "XBOX_GAMES_FOLDERS",
    "CUSTOM_GAMES_JSON_PATH",
    "SUNSHINE_SHORTCUTS_FOLDER",
)
_REQUIRED = ("steam_library_vdf_path", "sunshine_apps_json_path", "sunshine_grids_folder")
_CREATED_ON_IMPORT = ("sunshine_grids_folder", "SUNSHINE_SHORTCUTS_FOLDER")
_PLACEHOLDERS = {
    "steamgriddb_api_key": "Leave empty to use Steam's own art",
    "CUSTOM_GAMES_JSON_PATH": "None",
    "SUNSHINE_SHORTCUTS_FOLDER": "None",
}


def _field_state(key, value):
    """(text, colour) shown beside a setting's name."""
    if key == "steamgriddb_api_key":
        return ("Optional", FAINT) if not value else ("", FAINT)
    if not value:
        return ("Required", WARM) if key in _REQUIRED else ("Optional", FAINT)
    kind = _FIELDS[key][1]
    if key == "XBOX_GAMES_FOLDERS":
        found = any(os.path.isdir(p.strip()) for p in re.split(r"[;,]", value) if p.strip())
    elif kind == "file":
        found = os.path.isfile(value)
    else:
        found = os.path.isdir(value)
    if found:
        return ("\u25cf Found", OK)
    if key in _CREATED_ON_IMPORT:
        return ("Created on import", FAINT)
    return ("Not found", WARM if key in _REQUIRED else FAINT)


# Set once the startup check of the host daemon has finished (see main()).
_BRIDGE_CHECKED = threading.Event()


class SunshineGUI:
    LOG_MAX_LINES = 2000
    LOG_DRAIN_PER_TICK = 200
    BRIDGE_POLL_MS = 8000

    def __init__(self):
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")
        self.root = ctk.CTk(fg_color=_bg_hex(0.5, 0.4))
        self.root.title(f"GabeSphere Companion Tool  v{APP_VERSION}")
        _Type.resolve(self.root)
        self._scale = self._widget_scale()
        self._size_window()
        self._set_app_icon()

        self.entries = {}
        self._field_names = {}
        self._field_states = {}
        self._validate_job = None
        self.host_var = tk.StringVar(value="Sunshine")
        self.verbose_var = tk.BooleanVar(value=False)
        self.no_restart_var = tk.BooleanVar(value=False)
        self.run_btn = None
        self.preview_btn = None
        self.remove_games_btn = None
        self.update_btn = None
        self.mic_btn = None
        self.log_text = None
        self.log_queue = queue.Queue()
        self._ui_calls = queue.Queue()
        self.running = False
        self._closing = False
        self._run_failed = False
        self._log_pending = ""
        self._log_placeholder = False
        self._cards = []
        self._kicker_rules = []
        self._wrapping = []
        self._backdrop_job = None
        self._match_job = None
        self._backdrop_size = (0, 0)
        self._dry_run = False
        self._more_open = False
        self._started = time.monotonic()
        self._bridge_starting = False
        self._bridge_state = None
        self._bridge_job = None

        self._build_ui()
        self._load_config()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_log()
        self.root.after(250, self._tint_titlebar)
        self._schedule_bridge_poll(700)
        if auto_update_mode() != "off":
            self.root.after(1500, self._start_silent_update_check)

    # --- window -----------------------------------------------------------

    def _widget_scale(self):
        try:
            return float(ctk.ScalingTracker.get_widget_scaling(self.root))
        except Exception:
            return 1.0

    def _size_window(self):
        """Open at a size that fits the screen, centred (1080p at 150 % is only ~650 px tall)."""
        try:
            window_scale = float(ctk.ScalingTracker.get_window_scaling(self.root))
        except Exception:
            window_scale = 1.0
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        width = int(min(1080, screen_w / window_scale - 40))
        height = int(min(720, screen_h / window_scale - 110))
        self.root.minsize(min(900, width), min(600, height))
        x = max(0, int((screen_w - width * window_scale) / 2))
        y = max(0, int((screen_h - height * window_scale) / 2 - 30 * window_scale))
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def _set_app_icon(self):
        try:
            png = _asset("gabesphere_mark.png")
            if os.path.isfile(png):
                self._icon_img = tk.PhotoImage(file=png)
                self.root.iconphoto(True, self._icon_img)
            ico = _asset("gabesphere.ico")
            if sys.platform == "win32" and os.path.isfile(ico):
                # Also stops CustomTkinter from putting its own icon on the window.
                self.root.iconbitmap(ico)
        except Exception:
            pass

    def _tint_titlebar(self):
        """Windows 11: give the title bar the backdrop's top colour."""
        if sys.platform != "win32":
            return
        try:
            import ctypes

            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())

            def colorref(hex_str):
                r, g, b = _hex_to_rgb(hex_str)
                return ctypes.c_int(r | (g << 8) | (b << 16))

            caption = _bg_hex(0.45, 0.0)
            for attribute, value in ((35, colorref(caption)), (36, colorref(INK)), (34, colorref(caption))):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)
                )
        except Exception:
            pass  # Windows 10 has no caption colour; it keeps the dark title bar

    # --- layout -----------------------------------------------------------

    def _build_ui(self):
        canvas = tk.Canvas(self.root, highlightthickness=0, bd=0, bg=_bg_hex(0.5, 0.3))
        canvas.pack(fill="both", expand=True)
        # Cards are gridded straight onto the canvas, so the gradient shows
        # between them; the canvas keeps the window's size.
        canvas.grid_propagate(False)
        self._bg = canvas
        self._bg_photo = None
        self._bg_image = None
        self._bg_serial = 0
        self._bg_item = canvas.create_image(0, 0, anchor="nw")
        # Bound before the cards go in: building them can already lay the window
        # out, and a Configure that arrives before the binding is not repeated.
        canvas.bind("<Configure>", self._on_backdrop_configure)
        canvas.grid_columnconfigure(0, weight=1, uniform="columns")
        canvas.grid_columnconfigure(1, weight=1, uniform="columns")
        canvas.grid_rowconfigure(1, weight=1)

        self._draw_header()
        self._build_setup_card()
        self._build_library_card()
        self._build_activity_card()
        if self._backdrop_job is None:
            self._backdrop_job = self.root.after(40, self._redraw_backdrop)

    def _draw_header(self):
        """Mark, wordmark and kicker are drawn on the canvas; the chips sit on it."""
        from PIL import Image, ImageTk

        s = self._scale
        cy = round(HEADER * 0.5 * s)
        x = round(MARGIN * s)
        self._header_fonts = []
        try:
            mark = Image.open(_asset("gabesphere_mark.png")).convert("RGBA")
            size = round(34 * s)
            self._mark_photo = ImageTk.PhotoImage(mark.resize((size, size), Image.LANCZOS))
            self._bg.create_image(x, cy, image=self._mark_photo, anchor="w")
            x += size + round(12 * s)
            word = Image.open(_asset("gabesphere_wordmark.png")).convert("RGBA")
            wh = round(15 * s)
            ww = round(word.width * wh / word.height)
            self._word_photo = ImageTk.PhotoImage(word.resize((ww, wh), Image.LANCZOS))
            self._bg.create_image(x, cy, image=self._word_photo, anchor="w")
            x += ww + round(16 * s)
        except Exception:
            title = tkfont.Font(family=_Type.display, size=-round(20 * s), weight="bold")
            self._header_fonts.append(title)
            self._bg.create_text(x, cy, text="GabeSphere", anchor="w", fill=INK, font=title)
            x += round(140 * s)
        kicker = tkfont.Font(family=_Type.strong, size=-round(11 * s), weight=_Type.strong_weight)
        self._header_fonts.append(kicker)
        rule = self._bg.create_line(
            x, cy - round(9 * s), x, cy + round(9 * s), fill=_mix(KICKER, "#7a2219", 0.55), width=max(1, round(s))
        )
        label = self._bg.create_text(
            x + round(15 * s), cy, text=_tracked("Companion Tool"), anchor="w", fill=KICKER, font=kicker
        )
        self._header_kicker = (rule, label)

        def chip(text, icon, command):
            return ctk.CTkButton(
                self._bg, text=text, image=icon, compound="left", height=32, width=40, corner_radius=16,
                border_width=1, font=_font("strong", 12), text_color=INK, text_color_disabled=FAINT,
                command=command,
            )

        self._bridge_chip = chip("Host bridge", _dot(FAINT), self._on_bridge_chip)
        self.mic_btn = chip("Mic to PC", _icon("mic", 14), self._on_setup_mic)
        self.update_btn = chip("Updates", _icon("refresh", 14), self._on_check_updates)
        self._chips = (self._bridge_chip, self.mic_btn, self.update_btn)
        for widget in self._chips:
            widget.place(relx=1.0, x=-MARGIN, y=HEADER / 2 - 16, anchor="ne")

    def _place_chips(self):
        """Right-align the header chips; hide the kicker when they would cover it."""
        offset = MARGIN
        left_edge = None
        for widget in reversed(self._chips):
            # CustomTkinter's place takes logical units and scales them (and
            # places again on a DPI change); Tk's own place_configure does not.
            widget.place(relx=1.0, x=-offset, y=HEADER / 2 - 16, anchor="ne")
            offset += widget.winfo_reqwidth() / self._scale + 8
        try:
            left_edge = self._bg.winfo_width() - offset * self._scale
            kicker_right = self._bg.bbox(self._header_kicker[1])[2]
            state = "normal" if kicker_right + 16 * self._scale < left_edge else "hidden"
            for item in self._header_kicker:
                self._bg.itemconfigure(item, state=state)
        except (tk.TclError, TypeError):
            pass

    def _card(self, **grid):
        card = ctk.CTkFrame(self._bg, fg_color=CARD, corner_radius=18, border_width=1, border_color=CARD_LINE)
        card.grid(**grid)
        self._add_underlay(card)
        card.bind("<Configure>", lambda _e: self._schedule_match(), add=True)
        self._cards.append(card)
        return card

    def _add_underlay(self, card):
        """Put a slice of the backdrop under everything the card draws.

        CustomTkinter draws its rounded shapes at even pixel sizes, so at 125 % or
        150 % the last pixel or two of a card's right and bottom edges showed the
        card's flat background colour: a line against the gradient. With the
        backdrop under the shape, those pixels and the corners show exactly what is
        behind the card."""
        card._gs_underlay = None
        card._gs_underlay_key = None
        card._gs_underlay_photo = None
        try:
            canvas = card._canvas
            card._gs_underlay = canvas.create_image(0, 0, anchor="nw", tags=("gs_underlay",))
            canvas.tag_lower("gs_underlay")
            draw = card._draw

            def redraw(no_color_updates=False):
                draw(no_color_updates)
                try:
                    canvas.tag_lower("gs_underlay")
                except tk.TclError:
                    pass

            card._draw = redraw
        except (AttributeError, tk.TclError):
            card._gs_underlay = None

    def _fill_underlay(self, card, x, y, w, h):
        image = self._bg_image
        if image is None or card._gs_underlay is None:
            return
        key = (self._bg_serial, x, y, w, h)
        if card._gs_underlay_key == key:
            return
        box = (max(0, x), max(0, y), min(image.width, x + w), min(image.height, y + h))
        if box[2] <= box[0] or box[3] <= box[1]:
            return
        from PIL import ImageTk

        card._gs_underlay_photo = ImageTk.PhotoImage(image.crop(box))
        card._canvas.itemconfigure(card._gs_underlay, image=card._gs_underlay_photo)
        card._canvas.coords(card._gs_underlay, box[0] - x, box[1] - y)
        card._canvas.tag_lower("gs_underlay")
        card._gs_underlay_key = key

    def _kicker(self, master, text):
        row = ctk.CTkFrame(master, fg_color="transparent")
        # A plain Tk frame: CustomTkinter draws shapes at even pixel sizes, so a
        # 1 px CTkFrame comes out 0 px tall on Windows.
        s = self._scale
        rule = tk.Frame(row, width=round(18 * s), height=max(1, round(s)), bg=_mix(KICKER, CARD, 0.5), bd=0, highlightthickness=0)
        rule.pack(side="left", padx=(0, round(8 * s)))
        self._kicker_rules.append(rule)
        ctk.CTkLabel(row, text=_tracked(text), font=_font("strong", 11), text_color=KICKER, height=16).pack(side="left")
        return row

    def _card_head(self, card, kicker, title=None):
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid_columnconfigure(0, weight=1)
        self._kicker(head, kicker).grid(row=0, column=0, sticky="w")
        if title:
            ctk.CTkLabel(head, text=title, font=_font("display", 21), text_color=INK, anchor="w", height=30).grid(
                row=1, column=0, sticky="w", pady=(2, 0)
            )
        return head

    def _text(self, master, text, size=13, color=MUTED, wrap=320):
        label = ctk.CTkLabel(
            master, text=text, font=_font("text", size), text_color=color, anchor="w", justify="left",
            wraplength=wrap,
        )
        self._wrapping.append(label)
        return label

    def _primary(self, master, text, command, icon=None):
        return ctk.CTkButton(
            master, text=text, command=command, image=_icon(icon, 14, "#ffffff") if icon else None,
            compound="left", height=42, corner_radius=21, border_width=0, fg_color=ACCENT,
            hover_color=ACCENT_HOVER, text_color="#ffffff", text_color_disabled=_mix(INK, ACCENT_DIM, 0.45),
            font=_font("strong", 14), width=156,
        )

    def _ghost(self, master, text, command, icon=None, height=34, width=80, size=13):
        return ctk.CTkButton(
            master, text=text, command=command, image=_icon(icon, 14) if icon else None, compound="left",
            height=height, width=width, corner_radius=height // 2, border_width=1, fg_color=GHOST,
            hover_color=GHOST_HOVER, border_color=GHOST_LINE, text_color=INK, text_color_disabled=FAINT,
            font=_font("strong", size),
        )

    def _quiet(self, master, text, command, size=12, color=FAINT):
        """Text-only button: Remove all games, the More paths toggle."""
        return ctk.CTkButton(
            master, text=text, command=command, height=28, width=10, corner_radius=14, fg_color="transparent",
            hover_color=GHOST, text_color=color, text_color_disabled=_mix(color, CARD, 0.5),
            font=_font("text", size),
        )

    def _switch(self, master, text, variable):
        return ctk.CTkSwitch(
            master, text=text, variable=variable, onvalue=True, offvalue=False, switch_width=36,
            switch_height=20, fg_color=SWITCH_OFF, progress_color=ACCENT, button_color="#f4e9e6",
            button_hover_color="#ffffff", text_color=MUTED, font=_font("text", 13),
        )

    def _label(self, master, text):
        return ctk.CTkLabel(master, text=text, font=_font("strong", 13), text_color=INK, anchor="w", height=18)

    def _build_setup_card(self):
        card = self._card(row=0, column=0, rowspan=2, sticky="nsew", padx=(MARGIN, GAP // 2), pady=(HEADER, MARGIN))
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(1, weight=1)
        head = self._card_head(card, "Setup", "Your PC")
        head.grid(row=0, column=0, sticky="ew", padx=PAD, pady=(PAD, 8))
        self._save_btn = self._ghost(head, "Save", self._save_config, height=30, width=64, size=12)
        self._save_btn.grid(row=0, column=1, rowspan=2, sticky="ne")

        body = ctk.CTkScrollableFrame(
            card, fg_color="transparent", corner_radius=0, scrollbar_button_color=CARD,
            scrollbar_button_hover_color=CARD,
        )
        body.grid(row=1, column=0, sticky="nsew", padx=(PAD - 4, 6), pady=(0, 12))
        body.grid_columnconfigure(0, weight=1)
        self._setup_body = body

        self._text(
            body, "Set for a standard install. Change a path only if yours differs."
        ).grid(row=0, column=0, sticky="ew", padx=(4, 8), pady=(0, 14))

        self._label(body, "Streaming host").grid(row=1, column=0, sticky="w", padx=4)
        self._host_toggle = ctk.CTkSegmentedButton(
            body, values=["Sunshine", "Apollo"], variable=self.host_var, command=self._on_host_change,
            height=36, corner_radius=18, border_width=3, fg_color=WELL, selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER, unselected_color=WELL, unselected_hover_color=GHOST,
            text_color=INK, font=_font("strong", 13), dynamic_resizing=False, width=240,
        )
        self._host_toggle.grid(row=2, column=0, sticky="w", padx=4, pady=(6, 16))

        row = 3
        for key in _MAIN_FIELDS:
            self._field(body, key).grid(row=row, column=0, sticky="ew", padx=(4, 8), pady=(0, 12))
            row += 1

        self._more_btn = self._quiet(body, "", self._toggle_more, size=13, color=MUTED)
        self._more_btn.configure(anchor="w", compound="left", font=_font("strong", 13))
        self._more_btn.grid(row=row, column=0, sticky="w", pady=(0, 2))
        self._more_frame = ctk.CTkFrame(body, fg_color="transparent")
        self._more_frame.grid_columnconfigure(0, weight=1)
        for index, key in enumerate(_MORE_FIELDS):
            self._field(self._more_frame, key).grid(row=index, column=0, sticky="ew", padx=(4, 8), pady=(6, 6))
        self._more_frame_row = row + 1

        options = ctk.CTkFrame(body, fg_color="transparent")
        options.grid(row=row + 2, column=0, sticky="ew", padx=4, pady=(12, 0))
        self._label(options, "Import options").pack(anchor="w", pady=(0, 10))
        self._switch(options, "Detailed log", self.verbose_var).pack(anchor="w", pady=(0, 10))
        self._no_restart_switch = self._switch(options, "", self.no_restart_var)
        self._no_restart_switch.pack(anchor="w")
        self._set_more_label()
        self._autohide_scrollbar(body)

    def _field(self, master, key):
        label, kind, _filetypes = _FIELDS[key]
        wrap = ctk.CTkFrame(master, fg_color="transparent")
        wrap.grid_columnconfigure(0, weight=1)
        name = self._label(wrap, label)
        name.grid(row=0, column=0, sticky="w")
        state = ctk.CTkLabel(wrap, text="", font=_font("text", 12), text_color=FAINT, anchor="e", height=18)
        # Same cell as the name, spanning the Browse column: right-aligned
        # without widening that column.
        state.grid(row=0, column=0, columnspan=2, sticky="e")
        entry = ctk.CTkEntry(
            wrap, height=36, corner_radius=10, border_width=1, fg_color=WELL, border_color=WELL_LINE,
            text_color=INK, placeholder_text=_PLACEHOLDERS.get(key, ""), placeholder_text_color=FAINT,
            font=_font("text", 13),
        )
        entry.grid(row=1, column=0, columnspan=1 if kind != "text" else 2, sticky="ew", pady=(6, 0))
        entry.bind("<FocusIn>", lambda _e, en=entry: en.configure(border_color=WELL_FOCUS), add=True)
        entry.bind("<FocusOut>", lambda _e, en=entry: en.configure(border_color=WELL_LINE), add=True)
        entry.bind("<KeyRelease>", lambda _e: self._schedule_validate(), add=True)
        if kind != "text":
            icon = _icon("folder", 16)
            browse = ctk.CTkButton(
                wrap, text="" if icon else "Browse", image=icon, width=36 if icon else 72, height=36,
                corner_radius=10, border_width=1, fg_color=GHOST, hover_color=GHOST_HOVER,
                border_color=GHOST_LINE, text_color=INK, font=_font("strong", 12),
                command=lambda k=key: self._browse(k),
            )
            browse.grid(row=1, column=1, padx=(8, 0), pady=(6, 0))
        self.entries[key] = entry
        self._field_names[key] = name
        self._field_states[key] = state
        return wrap

    def _build_library_card(self):
        card = self._card(row=0, column=1, sticky="nsew", padx=(GAP // 2, MARGIN), pady=(HEADER, GAP // 2))
        card.grid_columnconfigure(0, weight=1)
        head = self._card_head(card, "Library", "Fill The Sphere")
        head.grid(row=0, column=0, sticky="ew", padx=PAD, pady=(PAD, 0))
        self.remove_games_btn = self._quiet(head, "Remove all games…", self._on_remove_games)
        self.remove_games_btn.grid(row=0, column=1, rowspan=2, sticky="ne", pady=(0, 0))
        self._library_text = self._text(card, "")
        self._library_text.grid(row=1, column=0, sticky="ew", padx=PAD, pady=(6, 16))

        buttons = ctk.CTkFrame(card, fg_color="transparent")
        buttons.grid(row=2, column=0, sticky="ew", padx=PAD, pady=(0, PAD))
        self.run_btn = self._primary(buttons, "Import games", lambda: self._on_run(False), icon="play")
        self.run_btn.pack(side="left")
        self.preview_btn = self._ghost(buttons, "Preview", lambda: self._on_run(True), icon="view", height=42, width=112, size=14)
        self.preview_btn.pack(side="left", padx=(10, 0))

    def _build_activity_card(self):
        card = self._card(row=1, column=1, sticky="nsew", padx=(GAP // 2, MARGIN), pady=(GAP // 2, MARGIN))
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(2, weight=1)
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=PAD, pady=(16, 0))
        head.grid_columnconfigure(1, weight=1)
        self._kicker(head, "Activity").grid(row=0, column=0, sticky="w")
        self._activity_state = ctk.CTkLabel(head, text="", font=_font("strong", 12), text_color=FAINT, height=16)
        self._activity_state.grid(row=0, column=1, sticky="w", padx=(12, 0))
        self._copy_btn = self._ghost(head, "Copy", self._copy_log, icon="copy", height=28, size=12, width=70)
        self._copy_btn.grid(row=0, column=2, padx=(0, 6))
        self._ghost(head, "Clear", self._clear_log, icon="clear", height=28, size=12, width=70).grid(row=0, column=3)

        self._progress = ctk.CTkProgressBar(
            card, mode="indeterminate", height=3, corner_radius=2, progress_color=ACCENT, fg_color=TRACK,
            indeterminate_speed=0.9,
        )
        self._progress.grid(row=1, column=0, sticky="ew", padx=PAD + 2, pady=(10, 0))
        self._progress.grid_remove()

        self.log_text = ctk.CTkTextbox(
            card, wrap="word", fg_color=WELL, border_width=1, border_color=WELL_LINE, corner_radius=12,
            border_spacing=8, text_color=INK, font=_font("mono", 12), scrollbar_button_color=TRACK,
            scrollbar_button_hover_color=GHOST_HOVER, spacing1=1, spacing3=1,
        )
        self.log_text.grid(row=2, column=0, sticky="nsew", padx=PAD - 6, pady=(10, PAD - 6))
        for tag, colour in (("time", FAINT), ("dim", FAINT), ("ok", OK), ("warn", WARM), ("err", BAD), ("head", KICKER)):
            self.log_text.tag_config(tag, foreground=colour)
        self._show_log_placeholder()

    # --- backdrop and corners ---------------------------------------------

    def _on_backdrop_configure(self, event):
        if (event.width, event.height) == self._backdrop_size:
            return
        if self._backdrop_job is not None:
            self.root.after_cancel(self._backdrop_job)
        self._backdrop_job = self.root.after(40, self._redraw_backdrop)

    def _redraw_backdrop(self):
        self._backdrop_job = None
        width, height = self._bg.winfo_width(), self._bg.winfo_height()
        if width < 2 or height < 2:
            return
        try:
            from PIL import ImageTk

            image = _render_backdrop(width, height)
            self._bg_photo = ImageTk.PhotoImage(image)
            self._bg.itemconfigure(self._bg_item, image=self._bg_photo)
            self._bg_image = image
            self._bg_serial += 1
        except Exception:
            logging.debug("backdrop render failed", exc_info=True)
        self._backdrop_size = (width, height)
        self._schedule_match()

    def _schedule_match(self):
        if self._match_job is None and not self._closing:
            self._match_job = self.root.after(30, self._match_backdrop)

    def _match_backdrop(self):
        """Cards take the backdrop behind them; the header chips its colour."""
        self._match_job = None
        width = max(1, self._bg.winfo_width())
        height = max(1, self._bg.winfo_height())

        def at(x, y):
            return _bg_hex(x / width, y / height)

        for card in self._cards:
            x, y = card.winfo_x(), card.winfo_y()
            w, h = card.winfo_width(), card.winfo_height()
            centre = at(x + w / 2, y + h / 2)  # shows only until the backdrop slice is in
            if card.cget("bg_color") != centre:
                card.configure(bg_color=centre)
            self._fill_underlay(card, x, y, w, h)
        self._place_chips()
        for widget in self._chips:
            behind = at(widget.winfo_x() + widget.winfo_width() / 2, widget.winfo_y() + widget.winfo_height() / 2)
            if widget.cget("bg_color") != behind:
                widget.configure(
                    bg_color=behind, fg_color=_mix(behind, "#000000", 0.34), hover_color=_mix(behind, "#000000", 0.16),
                    border_color=_mix(behind, "#ffffff", 0.16),
                )
        self._rewrap()

    def _rewrap(self):
        """Wrap text to the width its grid cell really has."""
        for label in self._wrapping:
            try:
                info = label.grid_info()
                column, row = int(info["column"]), int(info["row"])
                span = int(info.get("columnspan", 1))
                cell = label.master.grid_bbox(column, row, column + span - 1, row)
                pads = [int(p) for p in re.findall(r"\d+", str(info.get("padx", 0)))]
                pad = sum(pads) if len(pads) > 1 else 2 * (pads[0] if pads else 0)
                wrap = max(80, int((cell[2] - pad) / self._scale) - 2)
                if label.cget("wraplength") != wrap:
                    label.configure(wraplength=wrap)
            except (tk.TclError, KeyError, ValueError, TypeError, IndexError):
                pass

    def _autohide_scrollbar(self, frame):
        """Show the Setup scrollbar only when the settings are taller than the card.

        The bar keeps its place in the layout and takes the card's colour when it
        is not needed. Taking it out of the grid and putting it back while the
        window opened left it drawn over the fields, which were cut off."""
        self._setup_scroll_shown = False

        def check():
            try:
                canvas = frame._parent_canvas
                needed = frame.winfo_reqheight() > canvas.winfo_height() + 1
                if needed != self._setup_scroll_shown:
                    self._setup_scroll_shown = needed
                    frame.configure(
                        scrollbar_button_color=TRACK if needed else CARD,
                        scrollbar_button_hover_color=GHOST_HOVER if needed else CARD,
                    )
                    if not needed:
                        canvas.yview_moveto(0)
            except (AttributeError, tk.TclError):
                pass

        try:
            frame._parent_canvas.bind("<Configure>", lambda _e: self.root.after_idle(check), add="+")
            frame.bind("<Configure>", lambda _e: self.root.after_idle(check), add="+")
        except (AttributeError, tk.TclError, ValueError):
            pass
        self.root.after(100, check)  # the first Configure can come before these bindings

    # --- settings ---------------------------------------------------------

    def _host_name(self):
        return "Apollo" if self._get_host() == "apollo" else "Sunshine"

    def _apply_host_labels(self):
        host = self._host_name()
        for key, name in self._field_names.items():
            name.configure(text=_FIELDS[key][0].format(host=host))
        self._library_text.configure(
            text=(
                f"Adds your Steam, Epic, GOG, Xbox and other PC games to {host} with cover art, "
                f"then restarts {host} so they show up in GabeSphere."
            )
        )
        self._no_restart_switch.configure(text=f"Don't restart {host} or start Steam")

    def _set_more_label(self):
        icon = _icon("down" if self._more_open else "right", 12, MUTED)
        if icon:
            text = "Fewer paths" if self._more_open else "More sources and paths"
        else:
            text = ("\u25be  Fewer paths") if self._more_open else ("\u25b8  More sources and paths")
        self._more_btn.configure(text=text, image=icon)

    def _toggle_more(self):
        self._more_open = not self._more_open
        if self._more_open:
            self._more_frame.grid(row=self._more_frame_row, column=0, sticky="ew")
            self.root.after(80, self._reveal_more)
        else:
            self._more_frame.grid_remove()
            self._setup_body._parent_canvas.yview_moveto(0)
        self._set_more_label()

    def _reveal_more(self):
        try:
            body = self._setup_body
            total = max(1, body.winfo_reqheight())
            top = self._more_btn.winfo_y() - 8
            body._parent_canvas.yview_moveto(max(0.0, top / total))
        except (tk.TclError, AttributeError):
            pass

    def _browse(self, key):
        _label, kind, filetypes = _FIELDS[key]
        entry = self.entries[key]
        current = entry.get().strip()
        start = current if os.path.isdir(current) else os.path.dirname(current) if current else ""
        options = {"parent": self.root}
        if start and os.path.isdir(start):
            options["initialdir"] = start
        if kind == "file":
            path = filedialog.askopenfilename(filetypes=list(filetypes or ()), **options)
        else:
            path = filedialog.askdirectory(**options)
        if path:
            entry.delete(0, "end")
            entry.insert(0, path)
            self._validate_fields((key,))

    def _schedule_validate(self):
        if self._validate_job is not None:
            self.root.after_cancel(self._validate_job)
        self._validate_job = self.root.after(350, self._validate_fields)

    def _validate_fields(self, keys=None):
        self._validate_job = None
        for key in keys or self.entries:
            text, colour = _field_state(key, self.entries[key].get().strip())
            self._field_states[key].configure(text=text, text_color=colour)

    def _on_host_change(self, choice):
        """Update path fields to defaults for the selected host."""
        host = choice.lower() if choice else "sunshine"
        if host not in HOST_DEFAULTS:
            host = "sunshine"
        self.host_var.set(host.capitalize())
        defaults = HOST_DEFAULTS[host]
        for key in ("sunshine_apps_json_path", "sunshine_grids_folder", "SUNSHINE_EXE_PATH"):
            self.entries[key].delete(0, "end")
            self.entries[key].insert(0, defaults.get(key, ""))
        self._apply_host_labels()
        self._validate_fields()

    def _load_config(self):
        values, host = load_env_from_file()
        for key, entry in self.entries.items():
            entry.delete(0, "end")
            value = values.get(key, "")
            if value:
                entry.insert(0, value)
        self.host_var.set(host.capitalize())
        self._apply_host_labels()
        self._validate_fields()

    def _get_values(self):
        return {key: entry.get().strip() for key, entry in self.entries.items()}

    def _get_host(self):
        raw = self.host_var.get().strip().lower()
        return raw if raw in ("sunshine", "apollo") else "sunshine"

    def _save_config(self):
        save_env_to_file(self._get_values(), self._get_host())
        self._flash(self._save_btn, "Saved", "Save")

    def _flash(self, button, text, back, ms=1400):
        try:
            button.configure(text=text)
            self.root.after(ms, lambda: button.configure(text=back))
        except tk.TclError:
            pass

    # --- runs -------------------------------------------------------------

    def _set_busy(self, busy, label=None):
        self.running = busy
        state = "disabled" if busy else "normal"
        for button in (self.run_btn, self.preview_btn, self.remove_games_btn, self.mic_btn, self.update_btn):
            try:
                button.configure(state=state)
            except (tk.TclError, AttributeError):
                pass
        try:
            self.run_btn.configure(
                fg_color=ACCENT_DIM if busy else ACCENT,
                text=(label or "Working\u2026") if busy else "Import games",
            )
            if busy:
                self._progress.grid()
                self._progress.start()
                self._set_activity_state(label or "Working\u2026", WARM)
            else:
                self._progress.stop()
                self._progress.grid_remove()
        except tk.TclError:
            pass

    def _set_activity_state(self, text, colour=FAINT):
        try:
            self._activity_state.configure(text=text, text_color=colour)
        except tk.TclError:
            pass

    def _start_run(self, intro, label):
        self._set_busy(True, label)
        self._run_failed = False
        self._log_pending = ""
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._log_placeholder = False
        self._write_line(intro, "head")

    def _on_run(self, dry_run=False):
        if self.running:
            return
        values = self._get_values()
        # SteamGridDB API key is optional; thumbnails use Steam CDN when not set
        missing = [k for k in _REQUIRED if not values.get(k)]
        if missing:
            names = ", ".join(_FIELDS[k][0].format(host=self._host_name()) for k in missing)
            messagebox.showerror("Missing settings", "Please set: " + names)
            return
        # Save so CLI and subprocess see same config
        save_env_to_file(values, self._get_host())
        self._dry_run = bool(dry_run)
        if dry_run:
            self._start_run("Preview: nothing is written.", "Previewing\u2026")
        else:
            self._start_run(f"Importing games into {self._host_name()}.", "Importing\u2026")
        thread = threading.Thread(
            target=run_automation,
            args=(
                values,
                bool(dry_run),
                self.verbose_var.get(),
                self.no_restart_var.get(),
                self.log_queue,
            ),
            daemon=True,
        )
        thread.start()

    def _on_remove_games(self):
        """Remove all games (Steam + manually added); keep only stock apps (Desktop, Steam, Virtual Display)."""
        if self.running:
            return
        values = self._get_values()
        apps_path = values.get("sunshine_apps_json_path", "").strip()
        if not apps_path:
            messagebox.showerror("Missing setting", "Please set the Apps.json path (Sunshine or Apollo config).")
            return
        if not messagebox.askyesno(
            "Remove all games",
            "Remove all games from the host (Steam games + manually added)? Only stock apps (Desktop, Steam, Virtual Display) will be kept, with their thumbnails. Game thumbnails in the grids folder will be removed.\n\nContinue?",
        ):
            return
        save_env_to_file(values, self._get_host())
        self._dry_run = False
        self._start_run("Removing all games (keeping stock apps only).", "Removing\u2026")
        thread = threading.Thread(
            target=run_automation,
            args=(
                values,
                False,
                self.verbose_var.get(),
                self.no_restart_var.get(),
                self.log_queue,
                True,  # remove_games
            ),
            daemon=True,
        )
        thread.start()

    def _start_silent_update_check(self):
        thread = threading.Thread(target=self._silent_update_worker, daemon=True)
        thread.start()

    def _silent_update_worker(self):
        try:
            info = check_for_update()
        except Exception:
            return
        if self._closing or not info.get("newer") or info.get("error"):
            return
        apply_now = auto_update_mode() == "apply"
        if apply_now:
            self._call_soon(lambda: self._apply_update_now(info))
        else:
            self._call_soon(lambda: self._prompt_update(info, silent=True))

    def _on_setup_mic(self):
        """One-button Mic to PC: Windows VB-CABLE + feeder, Linux PipeWire — same UX."""
        if self.running:
            return
        plat = platform_label()
        if sys.platform == "win32":
            accept = messagebox.askyesno(
                "Set up Mic to PC",
                "GabeSphere sends the phone mic to this PC over VBAN.\n\n"
                "On Windows we install VB-CABLE (VB-Audio donationware — "
                "not open source, not bundled) and start a small feeder "
                "that plays the phone into CABLE Input.\n\n"
                "• Stream name: GameSphere\n"
                "• UDP port: 6980\n"
                "• Discord microphone: CABLE Output\n"
                "• VoiceMeeter is not used\n\n"
                "Do you accept VB-Audio’s terms and continue?",
            )
            if not accept:
                return
        else:
            if not messagebox.askyesno(
                "Set up Mic to PC",
                f"Set up mic receive on {plat}?\n\n"
                "Linux uses PipeWire’s open-source VBAN module "
                "(stream GameSphere, UDP 6980).\n\n"
                "Continue?",
            ):
                return

        self._set_busy(True, "Setting up mic\u2026")
        try:
            self.run_btn.configure(text="Import games")
        except tk.TclError:
            pass
        self._clear_log_placeholder()
        self._write_line("")
        self._write_line(f"Set up Mic to PC ({plat})", "head")
        thread = threading.Thread(target=self._setup_mic_worker, daemon=True)
        thread.start()

    def _setup_mic_worker(self):
        def log_line(msg):
            self.log_queue.put(("log", msg + ("" if msg.endswith("\n") else "\n")))

        try:
            result = setup_mic(
                accept_third_party=(sys.platform == "win32"),
                info_only=False,
                log=log_line,
            )
            summary = result.summary()
            log_line(summary)
            self._call_soon(lambda: self._finish_setup_mic(result))
        except Exception as exc:
            self.log_queue.put(("log", f"Mic setup failed: {exc}\n"))
            self._call_soon(
                lambda: self._finish_setup_mic(
                    type("R", (), {"ok": False, "summary": lambda: str(exc), "lan_ips": [], "error": str(exc)})()
                ),
            )

    def _finish_setup_mic(self, result):
        self._set_busy(False)
        ips = getattr(result, "lan_ips", None) or []
        ip_line = ips[0] if ips else "(check log for LAN IP)"
        if getattr(result, "ok", False):
            self._set_activity_state("Mic ready", OK)
            reboot = getattr(result, "reboot_hint", False)
            extra = ""
            if reboot:
                extra = "\n\nReboot Windows once if CABLE Output is missing, then pick it in Discord."
            messagebox.showinfo(
                "Mic to PC",
                f"Mic receive is set up.\n\n"
                f"In GabeSphere → Send mic to PC, enter:\n{ip_line}\n\n"
                f"Port 6980 · stream GameSphere\n\n"
                f"Discord microphone: CABLE Output\n\n"
                f"{getattr(result, 'recording_device_hint', '') or ''}".strip()
                + extra,
            )
        else:
            self._set_activity_state("Mic setup did not finish", BAD)
            err = getattr(result, "error", None) or "See the log for details."
            messagebox.showwarning(
                "Mic to PC",
                f"Setup did not finish cleanly.\n\n{err}\n\n"
                "See docs/MIC-TO-PC.md or the log panel.",
            )

    def _on_check_updates(self):
        if self.running:
            return
        self.update_btn.configure(state="disabled", text="Checking\u2026")
        self._place_chips()
        thread = threading.Thread(target=self._manual_update_worker, daemon=True)
        thread.start()

    def _manual_update_worker(self):
        try:
            info = check_for_update()
        except Exception as exc:
            info = {"error": str(exc), "newer": False, "current": APP_VERSION}
        self._call_soon(lambda: self._finish_manual_update_check(info))

    def _finish_manual_update_check(self, info):
        try:
            self.update_btn.configure(state="normal", text="Updates")
            self._place_chips()
        except Exception:
            pass
        if info.get("error"):
            messagebox.showwarning("Check for updates", format_notice(info))
            return
        if not info.get("newer"):
            messagebox.showinfo("Check for updates", format_notice(info))
            return
        self._prompt_update(info, silent=False)

    def _prompt_update(self, info, silent=False):
        latest = info.get("latest") or info.get("tag") or "a newer version"
        extra = ""
        if info.get("platform") == "win" and not info.get("asset"):
            extra = (
                "\n\nThe Windows installer is not attached to that release yet. "
                "Try again in a minute, or open the release page."
            )
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            # The swap happens after this window has closed, and only the host
            # daemon is started again.
            after = "The app will close to finish the update."
        else:
            after = "The app will relaunch after the update."
        msg = (
            f"Version {latest} is available (you have {info.get('current')}).\n\n"
            f"Download and install it now? {after}"
            f"{extra}"
        )
        if not messagebox.askyesno("Update GabeSphere Companion Tool", msg):
            return
        self._apply_update_now(info)

    def _apply_update_now(self, info):
        self._set_busy(True, "Updating\u2026")
        try:
            self.run_btn.configure(text="Import games")
        except tk.TclError:
            pass
        thread = threading.Thread(target=self._apply_update_worker, args=(info,), daemon=True)
        thread.start()

    def _apply_update_worker(self, info):
        try:
            dest = apply_update(info)
            self._call_soon(lambda: self._update_applied(dest, info))
        except Exception as exc:
            self._call_soon(lambda: self._update_failed(exc, info))

    def _update_applied(self, dest, info):
        deferred = getattr(sys, "frozen", False) and sys.platform in ("win32", "linux")
        if deferred and sys.platform == "win32":
            # The swap runs in a helper after this process exits, so we cannot
            # claim it already succeeded. The helper starts the host daemon
            # again; it does not reopen this window.
            messagebox.showinfo(
                "Update downloaded",
                f"Version {info.get('latest')} is ready.\n\n{dest}\n\n"
                "The app will now close. The update takes a few seconds, then the host daemon "
                "starts again on the new version. Open GabeSphere Companion again after that.",
            )
        elif deferred:
            # The swap runs in a helper after this process exits, so we cannot
            # claim it already succeeded.
            messagebox.showinfo(
                "Update downloaded",
                f"Version {info.get('latest')} is ready.\n\n{dest}\n\n"
                "The app will close and restart on the new version. "
                "If it does not reopen, launch GabeSphere Companion again.",
            )
        else:
            messagebox.showinfo(
                "Update installed",
                f"Updated to {info.get('latest')}.\n\n{dest}\n\nThe app will close so the new version can start.",
            )
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            self._on_close()
            sys.exit(0)
        if sys.platform.startswith("linux"):
            wrapper = os.path.expanduser("~/.local/bin/gamesphere-import")
            if os.path.isfile(wrapper):
                try:
                    os.execv(wrapper, [wrapper])
                except OSError:
                    pass
        self._set_busy(False)

    def _update_failed(self, exc, info):
        self._set_busy(False)
        url = info.get("html_url") or ""
        messagebox.showerror(
            "Update failed",
            f"{exc}\n\nDownload manually:\n{url}",
        )

    # --- host bridge chip -------------------------------------------------

    def _poll_bridge(self):
        self._bridge_job = None
        if self._closing:
            return
        threading.Thread(target=self._bridge_worker, daemon=True).start()

    def _schedule_bridge_poll(self, ms):
        if self._closing:
            return
        if self._bridge_job is not None:
            self.root.after_cancel(self._bridge_job)
        self._bridge_job = self.root.after(ms, self._poll_bridge)

    def _bridge_worker(self):
        try:
            from host_tuning import host_daemon

            if not host_daemon.host_bridge_enabled():
                state = "disabled"
            elif host_daemon.is_running():
                state = "on"
            elif self._bridge_starting or (
                not _BRIDGE_CHECKED.is_set() and time.monotonic() - self._started < 20
            ):
                state = "starting"
            else:
                state = "off"
        except Exception:
            logging.debug("host bridge status failed", exc_info=True)
            state = "unknown"
        self._call_soon(lambda: self._show_bridge(state))

    def _show_bridge(self, state, poll=True):
        if self._closing:
            return
        text, colour = {
            "on": ("Host bridge on", OK),
            "starting": ("Starting host bridge\u2026", WARM),
            "off": ("Host bridge off \u00b7 Start", BAD),
            "disabled": ("Host bridge turned off", FAINT),
            "unknown": ("Host bridge", FAINT),
        }[state]
        changed = state != self._bridge_state
        self._bridge_state = state
        try:
            if changed:
                self._bridge_chip.configure(text=text, image=_dot(colour), hover=state == "off")
                try:
                    self._bridge_chip.configure(cursor="hand2" if state == "off" else "arrow")
                except (tk.TclError, ValueError):
                    pass
                self._place_chips()
                self._schedule_match()
            if poll:
                self._schedule_bridge_poll(1500 if state == "starting" else self.BRIDGE_POLL_MS)
        except tk.TclError:
            pass

    def _on_bridge_chip(self):
        if self._bridge_state != "off" or self._bridge_starting:
            return
        self._bridge_starting = True
        self._show_bridge("starting", poll=False)
        self._schedule_bridge_poll(1500)

        def start():
            try:
                _ensure_host_daemon()
            finally:
                self._bridge_starting = False

        threading.Thread(target=start, daemon=True).start()

    # --- activity log -----------------------------------------------------

    def _show_log_placeholder(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.insert("end", "Import games to fill The Sphere. What the tool does shows up here.", "dim")
        self.log_text.configure(state="disabled")
        self._log_placeholder = True

    def _clear_log_placeholder(self):
        if self._log_placeholder:
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.configure(state="disabled")
            self._log_placeholder = False

    def _clear_log(self):
        if self.running:
            return
        self._log_pending = ""
        self._show_log_placeholder()
        self._set_activity_state("")

    def _copy_log(self):
        text = "" if self._log_placeholder else self.log_text.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._flash(self._copy_btn, "Copied", "Copy", 1200)

    def _write_line(self, line, tag=None):
        """Append one line to the log: time dimmed, warnings and errors in colour."""
        self._clear_log_placeholder()
        at_end = self.log_text.yview()[1] >= 0.999
        self.log_text.configure(state="normal")
        match = _LOG_LINE.match(line)
        if match and tag is None:
            clock, level, message = match.groups()
            self.log_text.insert("end", clock + "  ", "time")
            if level in ("ERROR", "CRITICAL"):
                self._run_failed = True
                self.log_text.insert("end", f"{level.title()}  {message}\n", "err")
            elif level == "WARNING":
                self.log_text.insert("end", f"Warning  {message}\n", "warn")
            elif level == "DEBUG":
                self.log_text.insert("end", message + "\n", "dim")
            else:
                self.log_text.insert("end", message + "\n")
        else:
            if tag == "err":
                self._run_failed = True
            self.log_text.insert("end", line + "\n", tag or ())
        self._trim_log()
        if at_end:
            self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _take_output(self, text, tag=None):
        """Queue output arrives in pieces; write it out a whole line at a time."""
        banners = []
        self._log_pending += text
        while "\n" in self._log_pending:
            line, self._log_pending = self._log_pending.split("\n", 1)
            if line.startswith("BANNER:"):
                banner = line[7:].strip()
                if banner:
                    banners.append(banner)
                    self._write_line(banner, "ok")
                continue
            if not line.strip() and tag == "err":
                continue
            self._write_line(line, tag)
        return banners

    def _finish_run(self):
        if self._log_pending:
            pending, self._log_pending = self._log_pending, ""
            self._write_line(pending)
        self._set_busy(False)
        if self._run_failed:
            self._set_activity_state("Finished with errors", BAD)
        elif getattr(self, "_dry_run", False):
            self._set_activity_state("Preview done", OK)
        else:
            self._set_activity_state("Done", OK)

    def _call_soon(self, fn):
        """Run ``fn`` on the Tk thread; safe to call from any thread.

        Worker threads must not call Tk themselves. With Tcl/Tk 9 an ``after``
        made from another thread is silently lost, because tkinter 3.12 takes
        Tcl 9 for unthreaded and runs the call in the worker's own event loop.
        """
        self._ui_calls.put(fn)

    def _poll_log(self):
        if self._closing:
            return
        while True:
            try:
                fn = self._ui_calls.get_nowait()
            except queue.Empty:
                break
            # Each in its own callback, so a dialog it opens does not hold up the log.
            self.root.after(0, fn)
        banners = []
        try:
            # Cap per tick so a chatty import cannot starve the UI thread.
            for _ in range(self.LOG_DRAIN_PER_TICK):
                msg = self.log_queue.get_nowait()
                if msg[0] == "done":
                    self._finish_run()
                    continue
                banners += self._take_output(msg[1], "err" if msg[0] == "err" else None)
        except queue.Empty:
            pass
        except tk.TclError:
            return  # window went away mid-update
        for text in banners:
            self.root.after(0, lambda t=text: messagebox.showinfo("GabeSphere Companion Tool", t))
        self._schedule_poll()

    def _trim_log(self):
        """Keep the log widget bounded — a full library import emits thousands of lines."""
        try:
            lines = int(self.log_text.index("end-1c").split(".")[0])
            if lines > self.LOG_MAX_LINES:
                self.log_text.delete("1.0", f"{lines - self.LOG_MAX_LINES}.0")
        except (tk.TclError, ValueError):
            pass

    def _schedule_poll(self):
        if self._closing:
            return
        try:
            self.root.after(200, self._poll_log)
        except tk.TclError:
            self._closing = True

    def _on_close(self):
        """Stop the poll loop before teardown so no `after` callback outlives the window."""
        self._closing = True
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def run(self):
        self.root.mainloop()


def main():
    if "--vban-feeder-stop" in sys.argv:
        from vban_feeder import stop_feeder

        raise SystemExit(stop_feeder(print))
    if "--vban-feeder" in sys.argv:
        from vban_feeder import main as feeder_main

        argv = [a for a in sys.argv[1:] if a != "--vban-feeder"]
        raise SystemExit(feeder_main(argv))
    from host_tuning.host_daemon import DAEMON_FLAGS, handle_argv

    if any(flag in sys.argv for flag in DAEMON_FLAGS):
        raise SystemExit(handle_argv(sys.argv[1:]) or 0)
    _request_admin_and_rerun()
    if sys.platform != "win32":
        print("This GUI is intended for Windows. On other platforms use: python main.py")
        # Still allow running for testing on Mac
    if not HAS_CTK:
        message = "CustomTkinter is missing. Install the requirements (uv sync), then open the app again."
        print(message)
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("GabeSphere Companion Tool", message)
        except tk.TclError:
            pass
        raise SystemExit(1)
    try:
        threading.Thread(target=_ensure_host_daemon, daemon=True).start()
        app = SunshineGUI()
        app.run()
    except Exception as e:
        messagebox.showerror("GabeSphere Companion Tool — Error", f"The application failed to start:\n\n{e}")
        raise


def _ensure_host_daemon():
    """Keep JOINPIN / coop / WAN / voice alive after the import wizard closes."""
    try:
        from host_tuning.host_daemon import ensure_running

        result = ensure_running()
        if isinstance(result, dict) and not result.get("ok"):
            # Silent failure here used to mean the bridge looked enabled while
            # nothing was listening on 47998.
            logging.warning("Companion host daemon not started: %s", result)
    except Exception:
        logging.warning("Companion host daemon autostart failed", exc_info=True)
    finally:
        _BRIDGE_CHECKED.set()


if __name__ == "__main__":
    main()
