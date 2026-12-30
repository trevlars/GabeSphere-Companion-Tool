"""Bridge owner authentication: SIG1 signatures checked against Sunshine's paired clients.

The bridge used to take INVITE, JOINACK, TRUSTED, … from anybody who could reach TCP
47998, and INVITE + JOINPIN paired any Moonlight client with Sunshine. These tests pin
down who may send what now.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TESTS = os.path.dirname(os.path.abspath(__file__))
for path in (ROOT, TESTS):
    if path not in sys.path:
        sys.path.insert(0, path)

import bridge_test_keys as keys  # noqa: E402
from host_tuning import guest_access, owner_auth, x509_rsa  # noqa: E402

OWNER_KEY = keys.rsa_key(2048, seed=11)
GUEST_KEY = keys.rsa_key(2048, seed=12)
STRANGER_KEY = keys.rsa_key(2048, seed=13)


class X509Tests(unittest.TestCase):
    def test_openssl_certificate_and_signature(self):
        with open(os.path.join(TESTS, "fixtures", "openssl_client_signature.json"), encoding="utf-8") as fh:
            fixture = json.load(fh)
        der = x509_rsa.pem_to_der(fixture["certificate"])
        self.assertIsNotNone(der)
        key = x509_rsa.rsa_public_key(der)
        self.assertIsNotNone(key)
        message = base64.b64decode(fixture["message_b64"])
        signature = base64.b64decode(fixture["signature_b64"])
        self.assertTrue(x509_rsa.verify_pkcs1_sha256(key[0], key[1], message, signature))
        self.assertFalse(x509_rsa.verify_pkcs1_sha256(key[0], key[1], message + b" ", signature))
        self.assertFalse(x509_rsa.verify_pkcs1_sha256(key[0], key[1], message, signature[:-1] + b"\x00"))

    def test_rejects_weak_and_malformed_keys(self):
        n, e, _ = keys.rsa_key(1024, seed=5)
        self.assertIsNone(x509_rsa.rsa_public_key(keys.certificate_der(n, e)))
        self.assertIsNone(x509_rsa.rsa_public_key(b"\x30\x03\x02\x01\x01"))
        self.assertIsNone(x509_rsa.rsa_public_key(b""))
        self.assertIsNone(x509_rsa.pem_to_der("not a certificate"))

    def test_round_trip_with_generated_key(self):
        n, e, d = OWNER_KEY
        der = keys.certificate_der(n, e)
        self.assertEqual(x509_rsa.rsa_public_key(der), (n, e))
        sig = keys.sign(n, d, b"payload")
        self.assertTrue(x509_rsa.verify_pkcs1_sha256(n, e, b"payload", sig))


class _StateFileMixin:
    def make_state(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = os.path.join(self.tmp.name, "sunshine_state.json")
        devices = [
            {"name": "Trevor's iPhone", "uuid": "OWNER-UUID", "cert": keys.certificate_pem(*OWNER_KEY[:2])},
            {
                "name": "GabeSphere guest Alex abc123",
                "uuid": "GUEST-UUID",
                "cert": keys.certificate_pem(*GUEST_KEY[:2]),
            },
            {"name": "broken", "uuid": "BROKEN", "cert": "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"},
        ]
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({"root": {"named_devices": devices}}, fh)
        for target, value in (
            ("host_tuning.owner_auth._state_path", self.state_path),
            ("host_tuning.guest_access.config_dir", self.tmp.name),
        ):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        owner_auth._reset_for_tests()
        self.addCleanup(owner_auth._reset_for_tests)


class AuthenticateTests(_StateFileMixin, unittest.TestCase):
    def setUp(self):
        self.make_state()
        self.now = 1_800_000_000
        home = mock.patch("host_tuning.home_network.is_home_network_peer", return_value=True)
        home.start()
        self.addCleanup(home.stop)

    def auth(self, verb, arg, peer="10.0.4.20"):
        return owner_auth.authenticate(verb, arg, peer, "10.0.5.42", now=self.now)

    def test_owner_signature(self):
        arg = keys.signed_arg("INVITE", '{"appId":"9"}', OWNER_KEY, seconds=self.now)
        ctx, payload = self.auth("INVITE", arg)
        self.assertEqual(ctx.error, "")
        self.assertTrue(ctx.signed)
        self.assertTrue(ctx.owner)
        self.assertEqual(ctx.device_uuid, "OWNER-UUID")
        self.assertEqual(payload, '{"appId":"9"}')

    def test_guest_named_device_is_not_owner(self):
        arg = keys.signed_arg("INVITE", "{}", GUEST_KEY, seconds=self.now)
        ctx, _ = self.auth("INVITE", arg)
        self.assertTrue(ctx.signed)
        self.assertTrue(ctx.device_is_guest)
        self.assertFalse(ctx.owner)

    def test_registered_guest_is_not_owner_even_without_prefix(self):
        guest_access.record("OWNER-UUID", name="Trevor's iPhone", req_id="r1", token="t", scope="lan")
        arg = keys.signed_arg("INVITE", "{}", OWNER_KEY, seconds=self.now)
        ctx, _ = self.auth("INVITE", arg)
        self.assertTrue(ctx.signed)
        self.assertFalse(ctx.owner)

    def test_unknown_device(self):
        arg = keys.signed_arg("INVITE", "{}", STRANGER_KEY, seconds=self.now)
        ctx, payload = self.auth("INVITE", arg)
        self.assertEqual(ctx.error, "unknown_device")
        self.assertEqual(payload, "")
        self.assertFalse(ctx.owner)

    def test_tampered_payload(self):
        arg = keys.signed_arg("INVITE", '{"scope":"lan"}', OWNER_KEY, seconds=self.now)
        ctx, _ = self.auth("INVITE", arg.replace('"lan"', '"remote"'))
        self.assertEqual(ctx.error, "bad_signature")

    def test_signature_is_bound_to_the_verb(self):
        arg = keys.signed_arg("JOINPENDING", "", OWNER_KEY, seconds=self.now)
        ctx, _ = self.auth("INVITE", arg)
        self.assertEqual(ctx.error, "bad_signature")

    def test_stale_and_future_timestamps(self):
        for seconds in (self.now - 301, self.now + 301):
            ctx, _ = self.auth("INVITE", keys.signed_arg("INVITE", "{}", OWNER_KEY, seconds=seconds))
            self.assertEqual(ctx.error, "stale_signature")

    def test_replay_is_refused(self):
        arg = keys.signed_arg("INVITE", "{}", OWNER_KEY, seconds=self.now, nonce="ab" * 16)
        first, _ = self.auth("INVITE", arg)
        self.assertTrue(first.owner)
        second, _ = self.auth("INVITE", arg)
        self.assertEqual(second.error, "replayed_signature")

    def test_malformed_envelopes(self):
        for arg in ("SIG1:", "SIG1:abc:1:2:3", "SIG1:" + "0" * 64 + ":notnum:" + "ab" * 16 + ":AAAA:{}"):
            ctx, payload = self.auth("INVITE", arg)
            self.assertEqual(ctx.error, "bad_signature_format", arg)
            self.assertEqual(payload, "")

    def test_unsigned_is_anonymous_and_loopback_is_owner(self):
        ctx, payload = self.auth("INVITE", '{"appId":"9"}')
        self.assertFalse(ctx.owner)
        self.assertEqual(payload, '{"appId":"9"}')
        local, _ = owner_auth.authenticate("INVITE", "{}", "127.0.0.1", "127.0.0.1", now=self.now)
        self.assertTrue(local.owner)
        self.assertTrue(local.home)


class _FakeMonitor:
    session_active = False
    _recent_lines = []


class BridgeGateTests(_StateFileMixin, unittest.TestCase):
    """The real handler over TCP. Connections come from 127.0.0.1, so the loopback check is
    patched to look like a peer on the LAN or the internet."""

    def setUp(self):
        self.make_state()
        from host_tuning import bridge
        from host_tuning.config import HostTuningConfig

        self.peer_is_loopback = False
        self.peer_is_home = True
        patches = [
            mock.patch("host_tuning.bridge.load_config", return_value=HostTuningConfig()),
            mock.patch("host_tuning.bridge.link_speed.find_wired_adapter", return_value=""),
            mock.patch("host_tuning.home_network.is_loopback", side_effect=lambda ip: self.peer_is_loopback),
            mock.patch(
                "host_tuning.home_network.is_home_network_peer", side_effect=lambda peer, local: self.peer_is_home
            ),
            mock.patch("host_tuning.invite.config_dir", return_value=self.tmp.name),
            mock.patch("host_tuning.join_request.config_dir", return_value=self.tmp.name),
            mock.patch("host_tuning.sunshine_admin.has_credentials", return_value=True),
            mock.patch("host_tuning.sunshine_admin.list_clients", return_value=[]),
            mock.patch("host_tuning.invite._local_lan_ip", return_value="10.0.5.42"),
            mock.patch("host_tuning.host_identity.snapshot", return_value={}),
            mock.patch("host_tuning.join_request._identity_fields", return_value={"lanHost": "10.0.5.42"}),
            mock.patch("host_tuning.wan_setup.hosts_for_join", return_value={"wanHost": "203.0.113.9"}),
            mock.patch("host_tuning.couch_coop.on_join_accepted", return_value={"ok": True}),
        ]
        from host_tuning import couch_coop

        couch_coop.reset_slots()
        self.addCleanup(couch_coop.reset_slots)
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), bridge._BridgeHandler)
        self.server.session_monitor = _FakeMonitor()
        self.server.app_stores_provider = None
        self.server.playtimes_provider = None
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def send(self, line: str) -> str:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall((line + "\n").encode("utf-8"))
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        return data.decode("utf-8").strip()

    def send_json(self, line: str):
        return json.loads(self.send(line))

    def signed(self, verb: str, payload: str, key=OWNER_KEY) -> str:
        return f"{verb} " + keys.signed_arg(verb, payload, key, seconds=int(time.time()))

    def test_owner_verbs_refuse_anonymous_callers(self):
        for verb in ("INVITE", "JOINACK", "JOINPENDING", "TRUSTED", "WANNAPLAY", "COOPKICK", "SLOTSWAP", "BUDDYSET", "WANSETUP"):
            reply = self.send_json(f"{verb} {{}}")
            self.assertEqual(reply.get("error"), "owner_required", verb)

    def test_invite_from_the_internet_is_refused_even_on_old_lan_rules(self):
        self.peer_is_home = False
        self.assertEqual(self.send_json("INVITE {}").get("error"), "owner_required")

    def test_signed_owner_invite_mints_a_home_only_token(self):
        reply = self.send_json(self.signed("INVITE", json.dumps({"appId": "9", "appName": "Celeste"})))
        self.assertTrue(reply.get("ok"), reply)
        self.assertEqual(reply.get("scope"), "lan")
        self.assertNotIn("wan=", reply.get("joinURL", ""))
        self.assertEqual(reply.get("wanHost"), "")

    def test_guest_signature_cannot_mint(self):
        reply = self.send_json(self.signed("INVITE", "{}", key=GUEST_KEY))
        self.assertEqual(reply.get("error"), "owner_required")

    def test_loopback_may_mint(self):
        self.peer_is_loopback = True
        self.assertTrue(self.send_json("INVITE {}").get("ok"))

    def test_bad_signature_is_refused_on_any_verb(self):
        arg = keys.signed_arg("CAPS", "", OWNER_KEY, seconds=int(time.time()))
        reply = self.send_json("JOINSTATUS " + arg)
        self.assertEqual(reply.get("error"), "bad_signature")

    def test_token_alone_never_pairs(self):
        token = self.send_json(self.signed("INVITE", "{}"))["token"]
        with mock.patch("host_tuning.sunshine_admin.submit_pin", return_value=(True, "ok")) as submit:
            reply = self.send_json("JOINPIN " + json.dumps({"token": token, "pin": "1234"}))
        self.assertEqual(reply.get("error"), "accept_required")
        submit.assert_not_called()

    def test_full_guest_join_needs_the_hosts_accept(self):
        token = self.send_json(self.signed("INVITE", json.dumps({"appId": "9"})))["token"]
        req = self.send_json("JOINREQ " + json.dumps({"token": token, "friendName": "Alex", "uuid": "g1"}))
        self.assertTrue(req.get("ok"), req)
        self.assertFalse(req.get("preauth"))
        req_id = req["reqId"]

        with mock.patch("host_tuning.sunshine_admin.submit_pin", return_value=(True, "ok")) as submit:
            early = self.send_json("JOINPIN " + json.dumps({"reqId": req_id, "pin": "1234"}))
            self.assertEqual(early.get("error"), "not_accepted")
            self.assertEqual(self.send_json("JOINSTATUS " + json.dumps({"reqId": req_id})).get("status"), "pending")

            pending = self.send_json(self.signed("JOINPENDING", ""))
            self.assertIn(req_id, [r["reqId"] for r in pending["requests"]])
            self.assertEqual(pending["requests"][0]["network"], "home")
            acked = self.send_json(self.signed("JOINACK", json.dumps({"reqId": req_id, "accept": True})))
            self.assertEqual(acked.get("status"), "accepted")

            with mock.patch("host_tuning.invite._record_guest"):
                paired = self.send_json("JOINPIN " + json.dumps({"reqId": req_id, "pin": "1234"}))
                self.assertTrue(paired.get("ok"), paired)
                again = self.send_json("JOINPIN " + json.dumps({"reqId": req_id, "pin": "1234"}))
            self.assertEqual(again.get("error"), "pin_already_used")
        self.assertEqual(submit.call_count, 1)
        name = submit.call_args[0][1]
        self.assertTrue(name.startswith("GabeSphere guest Alex"), name)

    def test_home_only_invite_refuses_internet_guests(self):
        token = self.send_json(self.signed("INVITE", "{}"))["token"]
        self.peer_is_home = False
        reply = self.send_json("JOINREQ " + json.dumps({"token": token, "friendName": "Mallory"}))
        self.assertEqual(reply.get("error"), "home_network_required")

    def test_join_request_without_token_needs_a_signature(self):
        self.assertEqual(
            self.send_json("JOINREQ " + json.dumps({"friendName": "x", "uuid": "OWNER-UUID"})).get("error"),
            "token_required",
        )
        own = self.send_json(self.signed("JOINREQ", json.dumps({"friendName": "Trevor's iPad"})))
        self.assertEqual(own.get("status"), "accepted")
        self.assertTrue(own.get("preauth"))
        guest = self.send_json(self.signed("JOINREQ", json.dumps({"friendName": "Alex"}), key=GUEST_KEY))
        self.assertEqual(guest.get("error"), "token_required")

    def test_playreg_needs_home_network_or_signature(self):
        self.peer_is_home = False
        reply = self.send_json("PLAYREG " + json.dumps({"uuid": "x", "name": "x"}))
        self.assertEqual(reply.get("error"), "home_network_required")

    def test_repeated_refusals_log_one_warning(self):
        from host_tuning import bridge

        bridge._refusal_logged.clear()
        with self.assertLogs(level="DEBUG") as logs:
            for _ in range(5):
                self.send_json("JOINPENDING")
        warnings = [r for r in logs.records if r.levelname == "WARNING" and "JOINPENDING" in r.getMessage()]
        self.assertEqual(len(warnings), 1)

    def test_caps_still_open_and_advertises_signatures(self):
        self.peer_is_home = False
        caps = self.send("CAPS")
        self.assertTrue(caps.startswith("CAPS "))
        self.assertIn("SIG1", caps.split())


if __name__ == "__main__":
    unittest.main()
