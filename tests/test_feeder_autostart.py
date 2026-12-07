"""The Windows mic feeder's logon entry follows the copy of the app that is in use.

The entry stores the full path of the exe. A copy saved under a new file name
(1.5.40 renamed the download) or moved to another folder has to take the entry
with it, or the feeder keeps starting from the old file and stops starting at
all once that file is deleted.
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import vban_feeder

OLD = r"C:\Tools\GamesphereImportTool.exe --vban-feeder"
NEW_EXE = r"C:\Tools\GabeSphereCompanionTool.exe"
NEW = NEW_EXE + " --vban-feeder"


class _FakeRegistry:
    """Just enough of ``winreg`` for one Run key."""

    HKEY_CURRENT_USER = "HKCU"
    KEY_QUERY_VALUE = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self, values=None, openable=True, exists=True):
        self.values = dict(values or {})
        self.openable = openable
        self.exists = exists
        self.closed = 0

    def OpenKey(self, _hive, _path, _reserved=0, _access=0):  # noqa: N802
        if not self.exists:
            raise FileNotFoundError("no Run key")
        if not self.openable:
            raise OSError("access denied")
        return "run-key"

    def QueryValueEx(self, _key, name):  # noqa: N802
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], self.REG_SZ

    def SetValueEx(self, _key, name, _reserved, _kind, value):  # noqa: N802
        self.values[name] = value

    def CloseKey(self, _key):  # noqa: N802
        self.closed += 1


class RepointAutostartTests(unittest.TestCase):
    NAME = vban_feeder.RUN_VALUE_NAME

    def _repoint(self, registry, *, exe=NEW_EXE, frozen=True, platform="win32"):
        with mock.patch.dict(sys.modules, {"winreg": registry}), mock.patch.object(
            sys, "platform", platform
        ), mock.patch.object(sys, "frozen", frozen, create=True), mock.patch.object(sys, "executable", exe):
            return vban_feeder.repoint_autostart()

    def test_entry_for_the_earlier_file_moves_to_this_copy(self):
        registry = _FakeRegistry({self.NAME: OLD})
        self.assertTrue(self._repoint(registry))
        self.assertEqual(registry.values[self.NAME], NEW)
        self.assertEqual(registry.closed, 1)

    def test_no_entry_means_nothing_is_created(self):
        registry = _FakeRegistry()
        self.assertFalse(self._repoint(registry))
        self.assertEqual(registry.values, {})
        self.assertEqual(registry.closed, 1)

    def test_entry_already_on_this_copy_is_left_alone(self):
        registry = _FakeRegistry({self.NAME: NEW.upper()})
        self.assertFalse(self._repoint(registry))
        self.assertEqual(registry.values[self.NAME], NEW.upper())

    def test_folder_with_a_space_is_quoted(self):
        registry = _FakeRegistry({self.NAME: OLD})
        self.assertTrue(self._repoint(registry, exe=r"C:\My Tools\GabeSphereCompanionTool.exe"))
        self.assertEqual(
            registry.values[self.NAME], r'"C:\My Tools\GabeSphereCompanionTool.exe" --vban-feeder'
        )

    def test_source_checkout_does_not_take_the_entry(self):
        registry = _FakeRegistry({self.NAME: OLD})
        self.assertFalse(self._repoint(registry, frozen=False))
        self.assertEqual(registry.values[self.NAME], OLD)

    def test_other_platforms_do_nothing(self):
        registry = _FakeRegistry({self.NAME: OLD})
        self.assertFalse(self._repoint(registry, platform="linux"))
        self.assertEqual(registry.values[self.NAME], OLD)

    def test_unreadable_registry_is_not_an_error(self):
        self.assertFalse(self._repoint(_FakeRegistry({self.NAME: OLD}, openable=False)))

    def test_profile_without_a_run_key_is_not_an_error(self):
        # A fresh Windows profile has no Run key until something registers an entry.
        self.assertFalse(self._repoint(_FakeRegistry(exists=False)))


@unittest.skipUnless(os.name == "nt", "needs Windows")
class RealRegistryTests(unittest.TestCase):
    """The same thing against the real Run key, under a value name only this test uses."""

    NAME = "GabeSphereCompanionFeederAutostartTest"
    RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"

    def setUp(self):
        import winreg

        self.winreg = winreg
        self._delete()
        self.addCleanup(self._delete)

    def _open(self, access):
        # CreateKeyEx: a fresh profile has no Run key until something registers an entry.
        return self.winreg.CreateKeyEx(self.winreg.HKEY_CURRENT_USER, self.RUN, 0, access)

    def _set(self, value):
        key = self._open(self.winreg.KEY_SET_VALUE)
        self.winreg.SetValueEx(key, self.NAME, 0, self.winreg.REG_SZ, value)
        self.winreg.CloseKey(key)

    def _get(self):
        key = self._open(self.winreg.KEY_QUERY_VALUE)
        try:
            return self.winreg.QueryValueEx(key, self.NAME)[0]
        except FileNotFoundError:
            return None
        finally:
            self.winreg.CloseKey(key)

    def _delete(self):
        key = self._open(self.winreg.KEY_SET_VALUE)
        try:
            self.winreg.DeleteValue(key, self.NAME)
        except FileNotFoundError:
            pass
        finally:
            self.winreg.CloseKey(key)

    def _repoint(self):
        with mock.patch.object(vban_feeder, "RUN_VALUE_NAME", self.NAME), mock.patch.object(
            sys, "frozen", True, create=True
        ), mock.patch.object(sys, "executable", NEW_EXE):
            return vban_feeder.repoint_autostart()

    def test_entry_for_the_earlier_file_moves_to_this_copy(self):
        self._set(OLD)
        self.assertTrue(self._repoint())
        self.assertEqual(self._get(), NEW)
        self.assertFalse(self._repoint())
        self.assertEqual(self._get(), NEW)

    def test_no_entry_means_nothing_is_created(self):
        self.assertFalse(self._repoint())
        self.assertIsNone(self._get())


if __name__ == "__main__":
    unittest.main()
