"""The GabeSphere Mic feeder never plays the phone mic on a real output.

On Trevor's HTPC (2026-12-23) the feeder's pacat was linked to the PC's default output instead of
gamesphere_mic_sink. A Sunshine stream captures that output, so the phone heard its own mic come
back through the stream: feedback. The feeder now asks PipeWire to fail rather than fall back or
move (node.dont-fallback / node.dont-reconnect), never starts without its sink, and a route check
puts it back on the GabeSphere Mic sink if anything else moves it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from host_tuning import voice_bridge as vb

FEEDER_PID = 210114

# Shape of `pactl list sink-inputs` on the HTPC (PipeWire 1.6), trimmed.
SINK_INPUTS = """Sink Input #6497
\tDriver: PipeWire
\tOwner Module: n/a
\tClient: 6496
\tSink: {feeder_sink}
\tSample Specification: s16le 1ch 48000Hz
\tChannel Map: mono
\tMute: no
\tProperties:
\t\tapplication.name = "pacat"
\t\tapplication.process.id = "210114"
\t\tapplication.process.binary = "pacat"
\t\tmedia.name = "pacat"
\t\tmodule-stream-restore.id = "sink-input-by-application-name:pacat"

Sink Input #7001
\tDriver: PipeWire
\tSink: 13167
\tProperties:
\t\tapplication.name = "PEAK.exe"
\t\tapplication.process.id = "604626"
"""

SHORT_SINKS = (
    "112\tgamesphere_mic_sink\tPipeWire\tfloat32le 1ch 48000Hz\tSUSPENDED\n"
    "13167\talsa_output.pci-0000_00_1f.3.pro-output-0\tPipeWire\ts32le 2ch 48000Hz\tRUNNING\n"
    "17478\talsa_output.pci-0000_01_00.1.hdmi-stereo\tPipeWire\ts32le 2ch 48000Hz\tSUSPENDED\n"
)

SPEAKERS = "alsa_output.pci-0000_00_1f.3.pro-output-0"


class ParseFeederSinkTests(unittest.TestCase):
    def test_finds_the_feeder_by_its_process_id(self):
        listing = SINK_INPUTS.format(feeder_sink="13167")
        self.assertEqual(vb._parse_feeder_sink(listing, SHORT_SINKS, FEEDER_PID), ("6497", SPEAKERS))

    def test_reports_the_mic_sink_when_routed_right(self):
        listing = SINK_INPUTS.format(feeder_sink="112")
        self.assertEqual(
            vb._parse_feeder_sink(listing, SHORT_SINKS, FEEDER_PID), ("6497", "gamesphere_mic_sink")
        )

    def test_other_processes_are_not_the_feeder(self):
        listing = SINK_INPUTS.format(feeder_sink="13167")
        self.assertIsNone(vb._parse_feeder_sink(listing, SHORT_SINKS, 999))

    def test_no_streams(self):
        self.assertIsNone(vb._parse_feeder_sink("", SHORT_SINKS, FEEDER_PID))


class FeederCommandTests(unittest.TestCase):
    def test_targets_the_mic_sink_and_never_falls_back(self):
        cmd = vb._pc_feeder_cmd()
        self.assertEqual(cmd[0], "pacat")
        self.assertIn(f"--device={vb.PC_MIC_SINK}", cmd)
        self.assertIn("--property=node.dont-fallback=true", cmd)
        self.assertIn("--property=node.dont-reconnect=true", cmd)

    def test_keeps_the_pacat_name_bazzite_scripts_skip(self):
        # bazzite-profile-audio.sh leaves sink inputs named exactly "pacat" alone; a new name
        # would get the feeder moved to the HDMI output.
        joined = " ".join(vb._pc_feeder_cmd())
        self.assertNotIn("--client-name", joined)
        self.assertNotIn("application.name", joined)


class RouteCheckTests(unittest.TestCase):
    def setUp(self):
        self.proc = mock.Mock(pid=FEEDER_PID)
        self.proc.poll.return_value = None
        patcher = mock.patch.object(vb, "_pc_proc", self.proc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_moves_the_feeder_back_to_the_mic_sink(self):
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(vb, "_pc_feeder_sink", return_value=("6497", SPEAKERS)), \
                mock.patch.object(vb, "_pactl", return_value=done) as pactl:
            self.assertEqual(vb._check_pc_feeder_route(), "moved")
        pactl.assert_called_once_with("move-sink-input", "6497", vb.PC_MIC_SINK, timeout=3.0)
        self.proc.terminate.assert_not_called()

    def test_leaves_a_correct_route_alone(self):
        with mock.patch.object(vb, "_pc_feeder_sink", return_value=("6497", vb.PC_MIC_SINK)), \
                mock.patch.object(vb, "_pactl") as pactl:
            self.assertIsNone(vb._check_pc_feeder_route())
        pactl.assert_not_called()

    def test_stops_the_feeder_when_it_cannot_be_moved(self):
        failed = subprocess.CompletedProcess([], 1, "", "Failure: No such entity")
        with mock.patch.object(vb, "_pc_feeder_sink", return_value=("6497", SPEAKERS)), \
                mock.patch.object(vb, "_pactl", return_value=failed):
            self.assertEqual(vb._check_pc_feeder_route(), "stopped")
        self.proc.terminate.assert_called_once()

    def test_nothing_to_do_without_a_running_feeder(self):
        self.proc.poll.return_value = 0
        with mock.patch.object(vb, "_pc_feeder_sink") as lookup:
            self.assertIsNone(vb._check_pc_feeder_route())
        lookup.assert_not_called()
        with mock.patch.object(vb, "_pc_proc", None):
            self.assertIsNone(vb._check_pc_feeder_route())

    def test_reads_pactl_in_the_c_locale(self):
        outputs = [
            subprocess.CompletedProcess([], 0, SINK_INPUTS.format(feeder_sink="13167"), ""),
            subprocess.CompletedProcess([], 0, SHORT_SINKS, ""),
        ]
        with mock.patch.object(vb.subprocess, "run", side_effect=outputs) as run:
            self.assertEqual(vb._pc_feeder_sink(FEEDER_PID), ("6497", SPEAKERS))
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"]["LC_ALL"], "C")


class FeederStartTests(unittest.TestCase):
    """The loop is endless; each test stops it through the module's stop event."""

    def setUp(self):
        vb._stop.clear()
        self.addCleanup(vb._stop.clear)
        for name, value in (("_pc_ready", True), ("_pc_proc", None)):
            patcher = mock.patch.object(vb, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_does_not_start_pacat_while_the_sink_is_missing(self):
        with mock.patch.object(vb, "_sink_exists", return_value=False), \
                mock.patch.object(vb.subprocess, "Popen") as popen, \
                mock.patch.object(vb.time, "sleep", side_effect=lambda _s: vb._stop.set()):
            vb._pc_feeder_loop()
        popen.assert_not_called()
        self.assertFalse(vb._pc_ready)

    def test_starts_pacat_with_the_pinned_command_when_the_sink_exists(self):
        proc = mock.Mock()
        proc.poll.return_value = None

        def start(cmd, **_kw):
            vb._stop.set()
            return proc

        with mock.patch.object(vb, "_sink_exists", return_value=True), \
                mock.patch.object(vb.subprocess, "Popen", side_effect=start) as popen, \
                mock.patch.object(vb.time, "sleep"):
            vb._pc_feeder_loop()
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0], vb._pc_feeder_cmd())


if __name__ == "__main__":
    unittest.main()
