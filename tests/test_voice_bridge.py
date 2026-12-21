"""Existing Companion UDP mixer (GSVC) — do not start a second mixer."""

from __future__ import annotations

import os
import socket
import struct
import sys
import time
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import importlib.util

_spec = importlib.util.spec_from_file_location(
    "voice_bridge",
    os.path.join(ROOT, "host_tuning", "voice_bridge.py"),
)
voice_bridge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(voice_bridge)


def _pkt(slot: int, seq: int, pcm: bytes) -> bytes:
    samples = len(pcm) // 2
    return (
        voice_bridge.MAGIC
        + bytes([voice_bridge.VERSION, slot & 0xFF])
        + struct.pack("!HHH", seq, samples, voice_bridge.SAMPLE_RATE)
        + pcm
    )


class VoiceBridgeTests(unittest.TestCase):
    def setUp(self):
        voice_bridge.stop()
        self.port = 48029
        self.wan_port = 48028
        st = voice_bridge.start(port=self.port, wan_port=self.wan_port)
        self.assertTrue(st.get("ok"))
        self.assertEqual(st.get("port"), self.port)
        self.assertEqual(st.get("voiceWanPort"), self.wan_port)

    def tearDown(self):
        voice_bridge.stop()

    def test_parse_rejects_bad_magic(self):
        self.assertIsNone(voice_bridge._parse(b"XXXX" + b"\x00" * 12))
        pcm = b"\x00\x01" * 8
        row = voice_bridge._parse(_pkt(1, 3, pcm))
        self.assertIsNotNone(row)
        self.assertEqual(row["slot"], 1)
        self.assertEqual(row["seq"], 3)
        self.assertEqual(row["pcm"], pcm)

    def test_mix_minus_two_clients(self):
        a = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        b = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        a.settimeout(1.0)
        b.settimeout(1.0)
        dest = ("127.0.0.1", self.port)
        n = voice_bridge.FRAME_SAMPLES
        pcm_a = struct.pack("<h", 1000) * n
        pcm_b = struct.pack("<h", 2000) * n
        try:
            a.sendto(_pkt(0, 1, pcm_a), dest)
            # Solo ACK (silence) — drain so it does not confuse the next recv.
            try:
                a.recvfrom(4096)
            except socket.timeout:
                pass
            time.sleep(0.05)
            b.sendto(_pkt(1, 1, pcm_b), dest)
            data, _ = b.recvfrom(4096)
            parsed = voice_bridge._parse(data)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["pcm"], pcm_a)
            a.sendto(_pkt(0, 2, pcm_a), dest)
            data, _ = a.recvfrom(4096)
            parsed = voice_bridge._parse(data)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["pcm"], pcm_b)
        finally:
            a.close()
            b.close()

    def test_internet_port_replies_from_itself(self):
        # A phone behind NAT only hears replies that come from the port it sent to.
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        c.settimeout(1.0)
        pcm = struct.pack("<h", 500) * voice_bridge.FRAME_SAMPLES
        try:
            c.sendto(_pkt(0, 1, pcm), ("127.0.0.1", self.wan_port))
            data, src = c.recvfrom(4096)
            self.assertEqual(src[1], self.wan_port)
            self.assertIsNotNone(voice_bridge._parse(data))
            st = voice_bridge.status()
            self.assertEqual(st.get("voiceWanPort"), self.wan_port)
            self.assertEqual(st.get("clients"), 1)
            self.assertEqual(st.get("slots"), [0])
        finally:
            c.close()

    def test_mix_minus_across_ports(self):
        # A guest at home (main port) and the host on the internet (internet port) hear each other.
        home = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        away = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        home.settimeout(1.0)
        away.settimeout(1.0)
        n = voice_bridge.FRAME_SAMPLES
        pcm_home = struct.pack("<h", 1000) * n
        pcm_away = struct.pack("<h", 2000) * n
        try:
            home.sendto(_pkt(1, 1, pcm_home), ("127.0.0.1", self.port))
            try:
                home.recvfrom(4096)
            except socket.timeout:
                pass
            time.sleep(0.05)
            away.sendto(_pkt(0, 1, pcm_away), ("127.0.0.1", self.wan_port))
            data, src = away.recvfrom(4096)
            self.assertEqual(src[1], self.wan_port)
            self.assertEqual(voice_bridge._parse(data)["pcm"], pcm_home)
            home.sendto(_pkt(1, 2, pcm_home), ("127.0.0.1", self.port))
            data, src = home.recvfrom(4096)
            self.assertEqual(src[1], self.port)
            self.assertEqual(voice_bridge._parse(data)["pcm"], pcm_away)
        finally:
            home.close()
            away.close()

    def test_internet_port_zero_turns_it_off(self):
        voice_bridge.stop()
        st = voice_bridge.start(port=self.port, wan_port=0)
        self.assertTrue(st.get("ok"))
        self.assertEqual(st.get("voiceWanPort"), 0)
        self.assertEqual(voice_bridge.status().get("voiceWanPort"), 0)

    def test_busy_internet_port_is_skipped(self):
        voice_bridge.stop()
        holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        holder.bind(("0.0.0.0", self.wan_port))
        try:
            st = voice_bridge.start(port=self.port, wan_port=self.wan_port)
            self.assertTrue(st.get("ok"))
            self.assertEqual(st.get("voiceWanPort"), 0)
            # The main port still works.
            c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            c.settimeout(1.0)
            try:
                c.sendto(_pkt(0, 1, b"\x00\x00" * voice_bridge.FRAME_SAMPLES), ("127.0.0.1", self.port))
                data, src = c.recvfrom(4096)
                self.assertEqual(src[1], self.port)
            finally:
                c.close()
        finally:
            holder.close()

    def test_stop_closes_both_ports(self):
        voice_bridge.stop()
        for port in (self.port, self.wan_port):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.bind(("0.0.0.0", port))
            finally:
                s.close()


if __name__ == "__main__":
    unittest.main()
