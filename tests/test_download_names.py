"""Download names from 1.5.40 on, and the earlier names older copies still carry.

The Windows app, the AppImage and the Flatpak bundle were renamed in 1.5.40.
A copy saved under an earlier name keeps that file name on disk, and older
releases still carry the earlier names, so both have to keep working.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import importlib.util

import gs_updater
import gs_version

_spec = importlib.util.spec_from_file_location(
    "host_daemon_names",
    os.path.join(ROOT, "host_tuning", "host_daemon.py"),
)
hd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hd)

NEW_EXE = "GabeSphereCompanionTool.exe"
OLD_EXE = "GamesphereImportTool.exe"
NEW_APPIMAGE = "GabeSphere-Companion-Tool-x86_64.AppImage"
OLD_APPIMAGE = "GameSphere-Import-Tool-x86_64.AppImage"
OLDEST_APPIMAGE = "GameSphere-Import-Tool.AppImage"
NEW_BUNDLE = "GabeSphere-Companion-Tool.flatpak"
OLD_BUNDLE = "io.github.trevlars.GamesphereImportTool.flatpak"


def _asset(name: str) -> dict:
    return {"name": name, "browser_download_url": f"https://example.invalid/{name}", "size": 10}


def _read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class NameConstantsTests(unittest.TestCase):
    def test_names(self):
        self.assertEqual(gs_version.WINDOWS_EXE_NAME, NEW_EXE)
        self.assertEqual(gs_version.WINDOWS_EXE_LEGACY_NAMES, (OLD_EXE,))
        self.assertEqual(gs_version.APPIMAGE_RELEASE_NAME, NEW_APPIMAGE)
        self.assertEqual(gs_version.APPIMAGE_LEGACY_NAMES, (OLD_APPIMAGE, OLDEST_APPIMAGE))
        self.assertEqual(gs_version.FLATPAK_BUNDLE_NAME, NEW_BUNDLE)
        self.assertEqual(gs_version.FLATPAK_BUNDLE_LEGACY_NAME, OLD_BUNDLE)

    def test_daemon_module_agrees_with_version_module(self):
        self.assertEqual(hd.WINDOWS_EXE_NAME, gs_version.WINDOWS_EXE_NAME)
        self.assertEqual(hd.WINDOWS_EXE_LEGACY_NAMES, gs_version.WINDOWS_EXE_LEGACY_NAMES)

    def test_build_and_release_use_the_same_names(self):
        spec = _read("GabeSphereCompanionTool.spec")
        self.assertIn("name='GabeSphereCompanionTool'", spec)
        build = _read("scripts", "build-linux-portable.sh")
        self.assertIn(f'"$OUT/{NEW_APPIMAGE}"', build)
        self.assertIn(f'"$OUT/{NEW_BUNDLE}"', build)
        workflow = _read(".github", "workflows", "build-release.yml")
        for name in (NEW_EXE, NEW_APPIMAGE, NEW_BUNDLE):
            self.assertIn(f"dist/{name}", workflow)
        for name in (OLD_EXE, OLD_APPIMAGE, OLD_BUNDLE):
            self.assertNotIn(name, workflow)


class LinuxAssetPickTests(unittest.TestCase):
    def test_flatpak_bundle_by_current_name(self):
        assets = [_asset("other.flatpak"), _asset(NEW_BUNDLE), _asset(NEW_APPIMAGE)]
        self.assertEqual(gs_updater.pick_asset(assets, "linux", kind="flatpak")["name"], NEW_BUNDLE)

    def test_flatpak_bundle_by_earlier_name(self):
        assets = [_asset("other.flatpak"), _asset(OLD_BUNDLE)]
        self.assertEqual(gs_updater.pick_asset(assets, "linux", kind="flatpak")["name"], OLD_BUNDLE)

    def test_current_bundle_wins_over_the_earlier_one(self):
        assets = [_asset(OLD_BUNDLE), _asset(NEW_BUNDLE)]
        self.assertEqual(gs_updater.pick_asset(assets, "linux", kind="flatpak")["name"], NEW_BUNDLE)

    def test_appimage_under_either_name(self):
        for name in (NEW_APPIMAGE, OLD_APPIMAGE):
            assets = [_asset("install-linux.sh"), _asset(name)]
            for kind in ("appimage", "frozen"):
                self.assertEqual(gs_updater.pick_asset(assets, "linux", kind=kind)["name"], name)

    def test_git_install_takes_the_installer_script(self):
        assets = [_asset(NEW_BUNDLE), _asset(NEW_APPIMAGE), _asset("install-linux.sh")]
        self.assertEqual(gs_updater.pick_asset(assets, "linux", kind="git")["name"], "install-linux.sh")


@unittest.skipIf(os.name == "nt", "POSIX home layout")
class AppImagePathTests(unittest.TestCase):
    """The Python updater and the shell scripts must find the same file."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="gs-names-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.home, ignore_errors=True))
        self.bin = os.path.join(self.home, ".local", "bin")
        os.makedirs(self.bin)

    def _make(self, name: str) -> str:
        path = os.path.join(self.bin, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def _python_path(self, override: str = "") -> str:
        env = {k: v for k, v in os.environ.items() if k not in ("APPIMAGE", "GAMESPHERE_APPIMAGE")}
        env["HOME"] = self.home
        if override:
            env["GAMESPHERE_APPIMAGE"] = override
        with mock.patch.dict(os.environ, env, clear=True):
            return gs_updater.linux_appimage_path()

    def _shell_path(self, script: str, override: str = "") -> str:
        lines = _read("scripts", script).splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith('APPIMAGE="${GAMESPHERE_APPIMAGE:-'))
        end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
        body = "\n".join(["set -euo pipefail", *lines[start : end + 1], 'printf "%s" "$APPIMAGE"']) + "\n"
        env = {"HOME": self.home, "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if override:
            env["GAMESPHERE_APPIMAGE"] = override
        proc = subprocess.run(["bash", "-c", body], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    SCRIPTS = ("gamesphere-import-update.sh", "gamesphere-host-bridge.sh", "linux-autoupdate-lib.sh")

    def _assert_everywhere(self, expected: str, override: str = "") -> None:
        if not override:
            # An explicit path that does not exist is only a shell-side fallback case.
            self.assertEqual(self._python_path(), expected)
        for script in self.SCRIPTS:
            self.assertEqual(self._shell_path(script, override), expected, script)

    def test_nothing_installed_defaults_to_the_current_name(self):
        self._assert_everywhere(os.path.join(self.bin, NEW_APPIMAGE))

    def test_copy_saved_under_the_earlier_name_is_found(self):
        expected = self._make(OLD_APPIMAGE)
        self._assert_everywhere(expected)

    def test_copy_saved_under_the_oldest_name_is_found(self):
        expected = self._make(OLDEST_APPIMAGE)
        self._assert_everywhere(expected)

    def test_current_name_wins_when_both_exist(self):
        self._make(OLD_APPIMAGE)
        expected = self._make(NEW_APPIMAGE)
        self._assert_everywhere(expected)

    def test_explicit_path_wins(self):
        self._make(NEW_APPIMAGE)
        custom = self._make("my-companion.AppImage")
        self.assertEqual(self._python_path(custom), custom)
        for script in self.SCRIPTS:
            self.assertEqual(self._shell_path(script, custom), custom, script)

    def test_missing_explicit_path_falls_back_to_an_earlier_copy(self):
        expected = self._make(OLD_APPIMAGE)
        self._assert_everywhere(expected, override=os.path.join(self.home, "gone.AppImage"))


@unittest.skipIf(os.name == "nt", "bash updater")
class ShellUpdaterAssetTests(unittest.TestCase):
    """The unattended updater reads the release list with its own embedded Python."""

    def _pick(self, names) -> dict:
        lines = _read("scripts", "gamesphere-import-update.sh").splitlines()
        start = next(i for i, line in enumerate(lines) if line.endswith("<<'PY'")) + 1
        end = next(i for i in range(start, len(lines)) if lines[i] == "PY")
        program = "\n".join(lines[start:end]) + "\n"
        release = {
            "tag_name": "v9.9.9",
            "draft": False,
            "prerelease": False,
            "assets": [_asset(name) for name in names],
        }
        with tempfile.TemporaryDirectory() as tmp:
            api = os.path.join(tmp, "releases.json")
            with open(api, "w", encoding="utf-8") as fh:
                json.dump([release], fh)
            meta = os.path.join(tmp, "meta")
            proc = subprocess.run(
                [sys.executable, "-c", program, meta, "file://" + api],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            shown = subprocess.run(
                ["bash", "-c", 'source "$1"; printf "%s\\n%s\\n%s\\n%s\\n%s" "$ERROR" "$TAG" "$INSTALL_SH" "$FLATPAK_URL" "$APPIMAGE_URL"', "_", meta],
                capture_output=True,
                text=True,
                timeout=20,
            )
        self.assertEqual(shown.returncode, 0, shown.stderr)
        error, tag, install_sh, flatpak_url, appimage_url = shown.stdout.split("\n")
        return {"error": error, "tag": tag, "install": install_sh, "flatpak": flatpak_url, "appimage": appimage_url}

    def test_release_with_current_names(self):
        got = self._pick([NEW_EXE, NEW_APPIMAGE, NEW_BUNDLE, "install-flatpak.sh", "install-linux.sh"])
        self.assertEqual(got["error"], "")
        self.assertEqual(got["tag"], "v9.9.9")
        self.assertTrue(got["install"].endswith("/install-linux.sh"))
        self.assertTrue(got["flatpak"].endswith("/" + NEW_BUNDLE))
        self.assertTrue(got["appimage"].endswith("/" + NEW_APPIMAGE))

    def test_release_with_earlier_names(self):
        got = self._pick([OLD_EXE, OLD_APPIMAGE, OLD_BUNDLE, "install-linux.sh"])
        self.assertTrue(got["flatpak"].endswith("/" + OLD_BUNDLE))
        self.assertTrue(got["appimage"].endswith("/" + OLD_APPIMAGE))

    def test_current_bundle_wins_over_the_earlier_one(self):
        got = self._pick([OLD_BUNDLE, NEW_BUNDLE])
        self.assertTrue(got["flatpak"].endswith("/" + NEW_BUNDLE))

    def test_any_bundle_is_better_than_none(self):
        got = self._pick(["Something-Else.flatpak"])
        self.assertTrue(got["flatpak"].endswith("/Something-Else.flatpak"))

    def test_no_bundle_leaves_the_field_empty(self):
        got = self._pick([NEW_EXE, "install-linux.sh"])
        self.assertEqual(got["flatpak"], "")
        self.assertEqual(got["appimage"], "")


@unittest.skipIf(os.name == "nt", "bash installer")
class FlatpakInstallerTests(unittest.TestCase):
    """Run install-flatpak.sh against stand-ins for curl and flatpak."""

    CURL = r'''#!/usr/bin/env bash
# Stand-in for curl: logs the URL, serves repo files for raw URLs, fails on request.
url=""; out=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    http*) url="$1"; shift ;;
    *) shift ;;
  esac
done
echo "$url" >>"$STUB_LOG_DIR/curl.log"
while IFS= read -r pattern; do
  [[ -n "$pattern" && "$url" == *"$pattern"* ]] && exit 22
done <<<"${STUB_CURL_FAIL:-}"
case "$url" in
  https://raw.githubusercontent.com/trevlars/GabeSphere-Companion-Tool/*)
    rest="${url#https://raw.githubusercontent.com/trevlars/GabeSphere-Companion-Tool/}"
    rest="${rest#*/}"
    [[ -f "$STUB_REPO/$rest" ]] || exit 22
    cp "$STUB_REPO/$rest" "$out"
    ;;
  *) printf 'bundle from %s\n' "$url" >"$out" ;;
esac
'''
    RECORDER = '''#!/usr/bin/env bash
echo "$(basename "$0") $*" >>"$STUB_LOG_DIR/commands.log"
'''

    def setUp(self):
        import shutil

        self.tmp = tempfile.mkdtemp(prefix="gs-flatpak-install-")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home = os.path.join(self.tmp, "home")
        self.stubs = os.path.join(self.tmp, "stubs")
        self.logs = os.path.join(self.tmp, "logs")
        self.scratch = os.path.join(self.tmp, "scratch")
        for path in (self.home, self.stubs, self.logs, self.scratch):
            os.makedirs(path)
        self._stub("curl", self.CURL)
        # Nothing below may reach the real machine.
        for name in ("flatpak", "systemctl", "loginctl", "sudo", "udevadm"):
            self._stub(name, self.RECORDER)

    def _stub(self, name: str, body: str) -> None:
        path = os.path.join(self.stubs, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(path, 0o755)

    def _run(self, fail: str = "") -> subprocess.CompletedProcess:
        env = {
            "HOME": self.home,
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "TMPDIR": self.scratch,
            "STUB_LOG_DIR": self.logs,
            "STUB_REPO": ROOT,
            "STUB_CURL_FAIL": fail,
            "GAMESPHERE_IMPORT_REF": "v9.9.9",
            "GAMESPHERE_INSTALL_FROM_FILE": "1",
            # Stop before systemd and the host daemon: this test is about downloads.
            "GAMESPHERE_AUTO_UPDATE": "0",
            "GAMESPHERE_ENABLE_HOST_BRIDGE": "0",
        }
        return subprocess.run(
            ["bash", os.path.join(ROOT, "scripts", "install-flatpak.sh")],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    def _log(self, name: str) -> list:
        path = os.path.join(self.logs, name)
        if not os.path.isfile(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return fh.read().splitlines()

    RELEASE = "https://github.com/trevlars/GabeSphere-Companion-Tool/releases/download/v9.9.9/"
    RAW = "https://raw.githubusercontent.com/trevlars/GabeSphere-Companion-Tool/v9.9.9/"

    def test_installs_the_bundle_and_reads_helpers_from_the_tagged_source(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        urls = self._log("curl.log")
        self.assertIn(self.RELEASE + NEW_BUNDLE, urls)
        self.assertNotIn(self.RELEASE + OLD_BUNDLE, urls)
        for rel in (
            "scripts/gamesphere-import-update.sh",
            "scripts/linux-autoupdate-lib.sh",
            "scripts/systemd/gamesphere-import-update.service",
            "scripts/systemd/gamesphere-import-update.timer",
        ):
            self.assertIn(self.RAW + rel, urls)
        # The bundle is the only thing taken from the release itself.
        self.assertEqual([u for u in urls if u.startswith(self.RELEASE)], [self.RELEASE + NEW_BUNDLE])
        commands = self._log("commands.log")
        self.assertIn(f"flatpak install --user -y {self.scratch}/{NEW_BUNDLE}", commands)
        self.assertFalse([c for c in commands if c.startswith(("systemctl", "sudo", "loginctl"))], commands)
        updater = os.path.join(self.home, ".local", "bin", "gamesphere-import-update.sh")
        self.assertTrue(os.access(updater, os.X_OK))
        with open(updater, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), _read("scripts", "gamesphere-import-update.sh"))
        units = os.path.join(self.home, ".config", "systemd", "user")
        for unit in ("gamesphere-import-update.service", "gamesphere-import-update.timer"):
            with open(os.path.join(units, unit), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), _read("scripts", "systemd", unit))

    def test_older_release_still_installs_from_its_earlier_bundle_name(self):
        proc = self._run(fail=NEW_BUNDLE)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        urls = self._log("curl.log")
        self.assertIn(self.RELEASE + NEW_BUNDLE, urls)
        self.assertIn(self.RELEASE + OLD_BUNDLE, urls)
        self.assertIn(f"flatpak install --user -y {self.scratch}/{NEW_BUNDLE}", self._log("commands.log"))

    def test_no_bundle_at_all_stops_before_installing(self):
        proc = self._run(fail=NEW_BUNDLE + "\n" + OLD_BUNDLE)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse([c for c in self._log("commands.log") if c.startswith("flatpak install")])


class WindowsProcessNameTests(unittest.TestCase):
    """Names the update helper stops before it swaps the file."""

    def test_current_copy(self):
        self.assertEqual(
            gs_updater.windows_process_names(r"C:\Tools\GabeSphereCompanionTool.exe"),
            ["GabeSphereCompanionTool", "GamesphereImportTool"],
        )

    def test_renamed_copy_comes_first(self):
        self.assertEqual(
            gs_updater.windows_process_names(r"C:\Users\me\Downloads\GabeSphereCompanionTool (1).exe"),
            ["GabeSphereCompanionTool (1)", "GabeSphereCompanionTool", "GamesphereImportTool"],
        )

    def test_copy_still_under_the_earlier_name(self):
        self.assertEqual(
            gs_updater.windows_process_names(r"D:\old\GamesphereImportTool.exe"),
            ["GamesphereImportTool", "GabeSphereCompanionTool"],
        )

    def test_pattern_characters_are_left_out(self):
        self.assertEqual(
            gs_updater.windows_process_names(r"C:\x\Tool[1].exe"),
            ["GabeSphereCompanionTool", "GamesphereImportTool"],
        )

    def test_update_script_stops_every_name_before_copying(self):
        script = gs_updater.windows_update_script(
            r"C:\Tools\It's Mine.exe", r"C:\Temp\new.exe", r"C:\Temp\previous.exe", 4242
        )
        lines = script.splitlines()
        stop = next(i for i, line in enumerate(lines) if line.startswith("Get-Process -Name "))
        self.assertEqual(
            lines[stop],
            "Get-Process -Name 'It''s Mine','GabeSphereCompanionTool','GamesphereImportTool'"
            " -ErrorAction SilentlyContinue | Stop-Process -Force",
        )
        copy = next(i for i, line in enumerate(lines) if "Copy-Item -LiteralPath $source" in line)
        self.assertLess(stop, copy)
        self.assertIn("$ownerPid = 4242", lines)
        self.assertNotIn("GamesphereImportTool.exe", script)


class EarlierDownloadDaemonTests(unittest.TestCase):
    """A daemon started by a pre-1.5.40 download runs under the earlier file name."""

    OURS = r"C:\Tools\GabeSphereCompanionTool.exe"

    def _row(self, image: str, pid: int = 4242) -> str:
        return f'"{image}","{pid}","Console","1","41,220 K"'.lower()

    def _pid(self, *, row, exe=OURS, platform="win32", frozen=True, pid=4242):
        with mock.patch.object(sys, "platform", platform), mock.patch.object(
            sys, "frozen", frozen, create=True
        ), mock.patch.object(hd, "daemon_command", lambda: [exe, "--host-daemon"]), mock.patch.object(
            hd, "_read_pid", lambda: pid
        ), mock.patch.object(hd, "_windows_tasklist_row", lambda _pid: row):
            return hd._windows_legacy_daemon_pid()  # noqa: SLF001

    def test_earlier_download_is_found(self):
        self.assertEqual(self._pid(row=self._row(OLD_EXE)), 4242)

    def test_our_own_daemon_is_left_alone(self):
        self.assertIsNone(self._pid(row=self._row(NEW_EXE)))

    def test_unrelated_process_on_a_recycled_pid_is_left_alone(self):
        self.assertIsNone(self._pid(row=self._row("notepad.exe")))

    def test_no_process_or_unknown(self):
        self.assertIsNone(self._pid(row=""))
        self.assertIsNone(self._pid(row=None))

    def test_only_a_frozen_windows_copy_takes_over(self):
        self.assertIsNone(self._pid(row=self._row(OLD_EXE), frozen=False))
        self.assertIsNone(self._pid(row=self._row(OLD_EXE), platform="linux"))

    def test_copy_still_saved_under_the_earlier_name_does_not_stop_itself(self):
        self.assertIsNone(self._pid(row=self._row(OLD_EXE), exe=r"C:\Tools\GamesphereImportTool.exe"))

    def test_own_pid_is_never_returned(self):
        self.assertIsNone(self._pid(row=self._row(OLD_EXE), pid=os.getpid()))

    def test_both_names_count_as_the_companion(self):
        with mock.patch.object(hd, "daemon_command", lambda: [self.OURS, "--host-daemon"]):
            for image in (NEW_EXE, OLD_EXE, "python.exe"):
                self.assertTrue(hd._windows_image_is_ours(self._row(image)), image)  # noqa: SLF001
            for image in ("sunshine.exe", "notepad.exe"):
                self.assertFalse(hd._windows_image_is_ours(self._row(image)), image)  # noqa: SLF001

    def test_renamed_copy_counts_as_the_companion(self):
        with mock.patch.object(hd, "daemon_command", lambda: [r"C:\x\My Companion.exe", "--host-daemon"]):
            self.assertTrue(hd._windows_image_is_ours(self._row("My Companion.exe")))  # noqa: SLF001


if __name__ == "__main__":
    unittest.main()
