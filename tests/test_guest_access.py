"""Guest pairings are removed when the host's session is over."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from host_tuning import guest_access  # noqa: E402


class GuestAccessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = mock.patch("host_tuning.guest_access.config_dir", return_value=self.tmp.name)
        cfg.start()
        self.addCleanup(cfg.stop)
        self.trusted = []
        trusted = mock.patch("host_tuning.join_request.trusted_uuids", side_effect=lambda: list(self.trusted))
        trusted.start()
        self.addCleanup(trusted.stop)
        self.sunshine = {}  # uuid -> name, what Sunshine lists as paired
        self.listing_ok = True
        listing = mock.patch(
            "host_tuning.sunshine_admin.list_clients_checked",
            side_effect=lambda: (
                self.listing_ok,
                [{"uuid": u, "name": n} for u, n in self.sunshine.items()] if self.listing_ok else [],
            ),
        )
        listing.start()
        self.addCleanup(listing.stop)
        self.unpair_ok = True
        self.unpaired = []

        def _unpair(uuid):
            if not self.unpair_ok:
                return False
            self.unpaired.append(uuid)
            self.sunshine.pop(uuid, None)
            return True

        unpair = mock.patch("host_tuning.sunshine_admin.unpair", side_effect=_unpair)
        unpair.start()
        self.addCleanup(unpair.stop)
        guest_access._reset_for_tests()
        self.addCleanup(guest_access._reset_for_tests)

    def pair(self, uuid, token="tok", name=None):
        name = name or guest_access.guest_device_name("Alex", "req" + uuid)
        self.sunshine[uuid] = name
        guest_access.record(uuid, name=name, req_id="req" + uuid, token=token, scope="lan", friend_name="Alex")

    def test_guest_names(self):
        name = guest_access.guest_device_name("  Alex   the   Great  ", "Zq81kd02")
        self.assertEqual(name, "GabeSphere guest Alex the Great Zq81kd")
        self.assertTrue(guest_access.is_guest_name(name))
        self.assertTrue(guest_access.is_guest_name("GabeSphere Guest"))  # the old default name
        self.assertFalse(guest_access.is_guest_name("Trevor's iPhone"))

    def test_unpair_all_but_trusted(self):
        self.pair("g1")
        self.pair("g2")
        self.trusted = ["g2"]
        result = guest_access.unpair_guests("test")
        self.assertEqual(result["unpaired"], ["g1"])
        self.assertTrue(guest_access.is_registered_guest("g2"))
        self.assertFalse(guest_access.is_registered_guest("g1"))

    def test_unpair_only_the_ended_invites_guests(self):
        self.pair("g1", token="a")
        self.pair("g2", token="b")
        guest_access.unpair_guests("invite ended", tokens=["a"])
        self.assertEqual(self.unpaired, ["g1"])
        self.assertTrue(guest_access.is_registered_guest("g2"))

    def test_failed_unpair_stays_recorded(self):
        self.pair("g1")
        self.unpair_ok = False
        result = guest_access.unpair_guests("test")
        self.assertFalse(result["ok"])
        self.assertTrue(guest_access.is_registered_guest("g1"))

    def test_client_sunshine_already_dropped_is_forgotten_without_unpair(self):
        self.pair("g1")
        del self.sunshine["g1"]
        guest_access.unpair_guests("test")
        self.assertEqual(self.unpaired, [])
        self.assertFalse(guest_access.is_registered_guest("g1"))

    def test_unknown_listing_never_forgets_a_guest(self):
        self.pair("g1")
        self.listing_ok = False
        self.unpair_ok = False
        guest_access.unpair_guests("test")
        self.assertTrue(guest_access.is_registered_guest("g1"))

    def test_guest_named_client_missing_from_registry_is_unpaired(self):
        self.sunshine["lost"] = "GabeSphere guest Sam 9a8b7c"
        self.sunshine["owner"] = "Trevor's iPhone"
        guest_access.unpair_guests("sweep")
        self.assertEqual(self.unpaired, ["lost"])
        self.assertIn("owner", self.sunshine)

    def test_grace_timer_unpairs_after_the_session_stays_stopped(self):
        self.pair("g1")
        active = {"on": False}
        guest_access.configure(lambda: active["on"])
        with mock.patch.object(guest_access, "GRACE_SECONDS", 0.05):
            guest_access.on_host_session_stop()
            time.sleep(0.3)
        self.assertEqual(self.unpaired, ["g1"])

    def test_session_restart_within_grace_keeps_guests(self):
        self.pair("g1")
        active = {"on": False}
        guest_access.configure(lambda: active["on"])
        with mock.patch.object(guest_access, "GRACE_SECONDS", 0.2):
            guest_access.on_host_session_stop()
            time.sleep(0.05)
            active["on"] = True
            guest_access.on_host_session_start()
            time.sleep(0.35)
        self.assertEqual(self.unpaired, [])

    def test_sweep_waits_for_grace_then_unpairs(self):
        self.pair("g1")
        active = {"on": True}
        guest_access.configure(lambda: active["on"])
        self.assertIsNone(guest_access.tick(now=1000.0))  # streaming: remembered as active
        active["on"] = False
        self.assertIsNone(guest_access.tick(now=1000.0 + guest_access.GRACE_SECONDS - 1))
        result = guest_access.tick(now=1000.0 + guest_access.GRACE_SECONDS + 1)
        self.assertEqual(result["unpaired"], ["g1"])

    def test_idle_sweep_asks_sunshine_once(self):
        guest_access.configure(lambda: False)
        with mock.patch.object(guest_access, "unpair_guests", wraps=guest_access.unpair_guests) as spy:
            guest_access.tick(now=10_000.0)
            guest_access.tick(now=10_060.0)
            guest_access.tick(now=10_120.0)
        self.assertEqual(spy.call_count, 1)

    def test_daemon_start_unpairs_leftovers_when_idle(self):
        self.pair("g1")
        guest_access.start(lambda: False)
        self.assertEqual(self.unpaired, ["g1"])

    def test_daemon_start_keeps_guests_while_streaming(self):
        self.pair("g1")
        guest_access.start(lambda: True)
        self.assertEqual(self.unpaired, [])

    def test_old_pairing_is_removed_even_while_a_session_looks_active(self):
        self.pair("old")
        self.pair("new")
        data = guest_access._load()
        for g in data["guests"]:
            if g["uuid"] == "old":
                g["pairedAt"] = time.time() - guest_access.MAX_PAIRING_SECONDS - 5
        guest_access._save(data)
        guest_access.configure(lambda: True)
        self.assertIsNone(guest_access.tick(now=5.0))
        self.assertEqual(self.unpaired, ["old"])
        self.assertTrue(guest_access.is_registered_guest("new"))

    def test_trusted_guest_is_never_aged_out(self):
        self.pair("friend")
        self.trusted = ["friend"]
        data = guest_access._load()
        data["guests"][0]["pairedAt"] = 0
        guest_access._save(data)
        self.assertIsNone(guest_access.expire_overdue())
        self.assertEqual(self.unpaired, [])

    def test_state_check_error_keeps_guests(self):
        self.pair("g1")

        def broken():
            raise RuntimeError("monitor gone")

        guest_access.configure(broken)
        self.assertIsNone(guest_access.tick(now=99_999.0))
        self.assertEqual(self.unpaired, [])


if __name__ == "__main__":
    unittest.main()
