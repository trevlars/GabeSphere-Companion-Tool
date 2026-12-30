"""Invite-link JOINREQ: a fresh token lets a guest ask; the host must still accept."""

from __future__ import annotations

import tempfile
import time
import unittest
from unittest import mock

from host_tuning import invite as guest_invite
from host_tuning import join_request
from host_tuning.owner_auth import AuthContext

HOME_GUEST = AuthContext(peer="10.0.4.20", local="10.0.5.42", home=True)
INTERNET_GUEST = AuthContext(peer="198.51.100.7", local="10.0.5.42", home=False)


class InviteJoinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.invite_cfg = mock.patch(
            "host_tuning.invite.config_dir", return_value=self.tmp.name
        )
        self.join_cfg = mock.patch(
            "host_tuning.join_request.config_dir", return_value=self.tmp.name
        )
        self.invite_cfg.start()
        self.join_cfg.start()
        self.addCleanup(self.invite_cfg.stop)
        self.addCleanup(self.join_cfg.stop)
        self.addCleanup(self.tmp.cleanup)
        ident = mock.patch(
            "host_tuning.join_request._identity_fields",
            return_value={
                "hostSteamId": "",
                "hostPersona": "Trevor",
                "hostAvatarUrl": "",
                "wanHost": "203.0.113.9",
                "lanHost": "10.0.5.42",
                "zerotierHost": "",
                "maxPlayers": 4,
            },
        )
        ident.start()
        self.addCleanup(ident.stop)
        from host_tuning import couch_coop

        couch_coop.reset_slots()
        self.addCleanup(couch_coop.reset_slots)
        joined = mock.patch(
            "host_tuning.couch_coop.on_join_accepted", return_value={"ok": True}
        )
        joined.start()
        self.addCleanup(joined.stop)
        creds = mock.patch("host_tuning.sunshine_admin.has_credentials", return_value=True)
        creds.start()
        self.addCleanup(creds.stop)
        clients = mock.patch(
            "host_tuning.sunshine_admin.list_clients", return_value=[]
        )
        clients.start()
        self.addCleanup(clients.stop)
        wan = mock.patch(
            "host_tuning.wan_setup.hosts_for_join",
            return_value={"wanHost": "203.0.113.9", "wanReady": False, "zerotierHost": ""},
        )
        wan.start()
        self.addCleanup(wan.stop)
        ident_snap = mock.patch("host_tuning.host_identity.snapshot", return_value={})
        ident_snap.start()
        self.addCleanup(ident_snap.stop)
        lan = mock.patch("host_tuning.invite._local_lan_ip", return_value="10.0.5.42")
        lan.start()
        self.addCleanup(lan.stop)

    def test_invite_token_waits_for_the_hosts_accept(self):
        minted = guest_invite.mint({"appId": "9", "appName": "Celeste", "hostId": "host1"})
        token = minted["token"]
        self.assertTrue(guest_invite.is_active_invite_token(token))
        self.assertEqual(minted["scope"], "lan")

        req = join_request.create(
            {
                "friendName": "Guest iPad",
                "uuid": "guest-uuid",
                "sessionId": token,
                "appId": "9",
                "appName": "Celeste",
            },
            HOME_GUEST,
        )
        self.assertTrue(req.get("ok"), req)
        self.assertFalse(req.get("preauth"))
        self.assertNotEqual(req.get("status"), "accepted")
        self.assertIn(req["reqId"], [r.get("reqId") for r in join_request.pending().get("requests") or []])
        self.assertEqual(join_request.take_pin_grant(req["reqId"], HOME_GUEST).get("error"), "not_accepted")
        self.assertEqual(join_request.status({"reqId": req["reqId"]}), {"ok": True, "reqId": req["reqId"], "status": "pending"})

        accepted = join_request.ack({"reqId": req["reqId"], "accept": True})
        self.assertEqual(accepted.get("status"), "accepted")
        # First guest of the session takes the first free seat.
        self.assertEqual(accepted.get("playerSlot"), 1)
        # Home-only invite: the guest is never told the PC's internet address.
        self.assertEqual(accepted.get("wanHost"), "")
        self.assertEqual(join_request.status({"reqId": req["reqId"]}).get("wanHost"), "")

        grant = join_request.take_pin_grant(req["reqId"], HOME_GUEST)
        self.assertTrue(grant.get("ok"), grant)
        self.assertEqual(join_request.take_pin_grant(req["reqId"], HOME_GUEST).get("error"), "pin_already_used")
        join_request.release_pin_grant(req["reqId"])
        other_device = AuthContext(peer="10.0.4.99", local="10.0.5.42", home=True)
        self.assertEqual(join_request.take_pin_grant(req["reqId"], other_device).get("error"), "peer_mismatch")
        self.assertTrue(join_request.take_pin_grant(req["reqId"], HOME_GUEST).get("ok"))

    def test_expired_invite_token_is_refused(self):
        minted = guest_invite.mint({"appId": "9", "appName": "Celeste"})
        token = minted["token"]
        data = guest_invite._load()
        data["invites"][0]["expires"] = time.time() - 1
        guest_invite._save(data)
        self.assertFalse(guest_invite.is_active_invite_token(token))

        refused = join_request.create(
            {"friendName": "Guest", "uuid": "guest-uuid", "sessionId": token, "appId": "9"},
            HOME_GUEST,
        )
        self.assertEqual(refused.get("error"), "invite_not_found")

    def test_home_only_invite_refuses_internet_guests(self):
        token = guest_invite.mint({"appId": "9"})["token"]
        refused = join_request.create({"friendName": "Mallory", "token": token}, INTERNET_GUEST)
        self.assertEqual(refused.get("error"), "home_network_required")

    def test_remote_invite_lets_internet_guests_ask(self):
        minted = guest_invite.mint({"appId": "9", "scope": "remote"})
        self.assertIn("wan=203.0.113.9", minted["joinURL"])
        req = join_request.create({"friendName": "Sam", "token": minted["token"]}, INTERNET_GUEST)
        self.assertTrue(req.get("ok"), req)
        accepted = join_request.ack({"reqId": req["reqId"], "accept": True})
        self.assertEqual(accepted.get("wanHost"), "203.0.113.9")
        self.assertTrue(join_request.take_pin_grant(req["reqId"], INTERNET_GUEST).get("ok"))

    def test_anonymous_request_without_token_is_refused(self):
        refused = join_request.create({"friendName": "x", "uuid": "someone"}, HOME_GUEST)
        self.assertEqual(refused.get("error"), "token_required")

    def test_too_many_open_requests_per_token(self):
        token = guest_invite.mint({"appId": "9"})["token"]
        for i in range(join_request.MAX_PENDING_PER_TOKEN):
            ctx = AuthContext(peer=f"10.0.4.{30 + i}", local="10.0.5.42", home=True)
            self.assertTrue(join_request.create({"friendName": f"g{i}", "uuid": f"u{i}", "token": token}, ctx).get("ok"))
        ctx = AuthContext(peer="10.0.4.99", local="10.0.5.42", home=True)
        self.assertEqual(
            join_request.create({"friendName": "one more", "uuid": "u99", "token": token}, ctx).get("error"),
            "too_many_requests",
        )

    def test_uuid_claim_from_another_address_does_not_inherit_a_request(self):
        token = guest_invite.mint({"appId": "9"})["token"]
        req = join_request.create({"friendName": "Alex", "uuid": "alex", "token": token}, HOME_GUEST)
        join_request.ack({"reqId": req["reqId"], "accept": True})
        thief = AuthContext(peer="10.0.4.66", local="10.0.5.42", home=True)
        stolen = join_request.create({"friendName": "Alex", "uuid": "alex", "token": token}, thief)
        self.assertNotEqual(stolen.get("reqId"), req["reqId"])
        self.assertNotEqual(stolen.get("status"), "accepted")

    def test_joinpin_pairs_once_with_a_guest_name(self):
        token = guest_invite.mint({"appId": "9"})["token"]
        req = join_request.create({"friendName": "Alex", "uuid": "alex", "token": token}, HOME_GUEST)
        with mock.patch("host_tuning.sunshine_admin.submit_pin", return_value=(True, "ok")) as submit, mock.patch(
            "host_tuning.invite._record_guest"
        ):
            self.assertEqual(guest_invite.submit_pin({"token": token, "pin": "1234"}, HOME_GUEST).get("error"), "accept_required")
            self.assertEqual(
                guest_invite.submit_pin({"reqId": req["reqId"], "pin": "1234"}, HOME_GUEST).get("error"), "not_accepted"
            )
            join_request.ack({"reqId": req["reqId"], "accept": True})
            self.assertTrue(guest_invite.submit_pin({"reqId": req["reqId"], "pin": "1234"}, HOME_GUEST).get("ok"))
        self.assertEqual(submit.call_count, 1)
        pin, name, address = submit.call_args[0]
        self.assertEqual((pin, address), ("1234", "10.0.4.20"))
        self.assertTrue(name.startswith("GabeSphere guest Alex "))

    def test_rejected_pin_can_be_retried(self):
        token = guest_invite.mint({"appId": "9"})["token"]
        req = join_request.create({"friendName": "Alex", "token": token}, HOME_GUEST)
        join_request.ack({"reqId": req["reqId"], "accept": True})
        with mock.patch("host_tuning.sunshine_admin.submit_pin", return_value=(False, "pin_invalid")):
            self.assertEqual(
                guest_invite.submit_pin({"reqId": req["reqId"], "pin": "12"}, HOME_GUEST).get("error"), "pin_rejected"
            )
        with mock.patch("host_tuning.sunshine_admin.submit_pin", return_value=(True, "ok")), mock.patch(
            "host_tuning.invite._record_guest"
        ):
            self.assertTrue(guest_invite.submit_pin({"reqId": req["reqId"], "pin": "1234"}, HOME_GUEST).get("ok"))

    def test_no_token_requires_host_accept(self):
        pending = join_request.create(
            {
                "friendName": "Buddy tap",
                "uuid": "some-friend",
                "appId": "9",
                "appName": "Celeste",
            }
        )
        self.assertTrue(pending.get("ok"))
        self.assertFalse(pending.get("preauth"))
        self.assertNotEqual(pending.get("status"), "accepted")


if __name__ == "__main__":
    unittest.main()
