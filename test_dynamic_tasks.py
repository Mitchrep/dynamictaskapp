import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from metrics import FeedbackError, G, feedback
from nexus_app import NexusSession, hop_uncertainty_options, send_trigger


class MetricsTests(unittest.TestCase):
    hz = 2400

    def settings(self, heading=0, landing=1):
        return {"plate": 1, "landing": landing, "threshold": 20, "heading": heading, "mass": 70}

    def trace(self, *segments):
        return [force for duration, force in segments for _ in range(round(duration * self.hz))]

    def test_drop_flight_uses_rebound_not_initial_drop(self):
        vectors = self.trace((0.3, (0, 0, 0)), (0.2, (0, 0, 700)),
                             (0.5, (0, 0, 0)), (0.3, (0, 0, 700)))
        values = feedback("sldj", {1: vectors}, self.hz, self.settings())
        self.assertAlmostEqual(values["flight"], 500, delta=0.5)
        self.assertAlmostEqual(values["height"], 100 * G / 32, delta=0.05)

    def test_cut_integrates_signed_force_and_reports_contact_time(self):
        vectors = self.trace((0.3, (0, 0, 0)), (0.2, (90, -250, 900)), (0.3, (0, 0, 0)))
        values = feedback("jumpcut90", {1: vectors}, self.hz, self.settings(heading=90))
        self.assertAlmostEqual(values["impulse"], -50, delta=0.1)
        self.assertAlmostEqual(values["gct"], 200, delta=0.5)

    def test_hop_uses_quiet_start_and_requires_landing(self):
        quiet = (0.5, (4, 0, G * 70))
        push = (0.2, (704, 0, 950))
        air = (0.4, (0, 0, 0))
        land = (0.2, (0, 0, 900))
        both = self.trace(quiet, push, air, land)
        launch = self.trace(quiet, push, air, (0.2, (0, 0, 0)))
        landing = self.trace((1.1, (0, 0, 0)), land)
        for samples, plate in [({1: both}, 1), ({1: launch, 2: landing}, 2)]:
            values = feedback("fwdhop", samples, self.hz, self.settings(landing=plate))
            self.assertAlmostEqual(values["distance"], 80, delta=0.2)
        with self.assertRaisesRegex(FeedbackError, "lands"):
            feedback("fwdhop", {1: launch}, self.hz, self.settings())

    def test_hop_hardware_settings_widen_range_without_moving_estimate(self):
        vectors = self.trace((0.5, (0, 0, G * 70)), (0.2, (700, 0, 950)),
                             (0.4, (0, 0, 0)), (0.2, (0, 0, 900)))
        settings = self.settings()
        default = feedback("fwdhop", {1: vectors}, self.hz, settings)
        self.assertEqual(default["uncertainty"]["status"], "partial")
        settings["uncertainty"] = hop_uncertainty_options({
            "hopForceProfile": "bms600900", "hopSource": "analog", "hopNativeHz": "1200",
            "hopForwardNV": "100", "hopVerticalNV": "100",
        })
        configured = feedback("fwdhop", {1: vectors}, self.hz, settings)
        self.assertEqual(configured["uncertainty"]["status"], "configured")
        self.assertEqual(default["distance"], configured["distance"])
        self.assertLess(configured["uncertainty"]["lower"], default["uncertainty"]["lower"])
        self.assertGreater(configured["uncertainty"]["upper"], default["uncertainty"]["upper"])
        self.assertEqual(settings["uncertainty"]["adc_x"], 1)
        digital = hop_uncertainty_options({"hopSource": "digital", "hopForwardNV": "100"})
        self.assertNotIn("adc_x", digital)

    def test_hop_rate_controls_sampling_allowance_on_two_plates(self):
        launch = self.trace((0.5, (0, 0, G * 70)), (0.2, (700, 0, 950)), (0.6, (0, 0, 0)))
        landing = self.trace((1.1, (0, 0, 0)), (0.2, (0, 0, 900)))
        settings = self.settings(landing=2)
        samples = {1: launch, 2: landing}
        fast = feedback("fwdhop", samples, self.hz, settings)["uncertainty"]
        settings["uncertainty"] = {"native_hz": 1200}
        slow = feedback("fwdhop", samples, self.hz, settings)["uncertainty"]
        self.assertLess(slow["lower"], fast["lower"])
        self.assertGreater(slow["upper"], fast["upper"])

    def test_hop_noisy_flight_keeps_distance_and_flags_timing(self):
        vectors = self.trace((0.5, (0, 0, G * 70)), (0.2, (700, 0, 950)),
                             (0.19, (0, 0, 0)), (0.002, (0, 0, -30)),
                             (0.208, (0, 0, 0)), (0.2, (0, 0, 900)))
        result = feedback("fwdhop", {1: vectors}, self.hz, self.settings())
        self.assertAlmostEqual(result["distance"], 80, delta=0.2)
        self.assertEqual(result["uncertainty"], {"status": "timing_unclear"})


class CaptureTests(unittest.TestCase):
    @patch("nexus_app.socket.socket")
    def test_udp_packet_uses_trial_name_and_unique_id(self, factory):
        sender = factory.return_value.__enter__.return_value
        name = "jumpcut90_01"
        send_trigger("Start", name, "127.0.0.1", 30, 1)
        send_trigger("Stop", name, "127.0.0.1", 30, 1)
        start, stop = (call.args for call in sender.sendto.call_args_list)
        self.assertEqual(start[1], ("127.0.0.1", 30))
        self.assertTrue(start[0].endswith(b"\0"))
        a, b = ET.fromstring(start[0][:-1]), ET.fromstring(stop[0][:-1])
        self.assertEqual((a.tag, b.tag), ("CaptureStart", "CaptureStop"))
        self.assertEqual(a.find("Name").get("VALUE"), name)
        self.assertEqual(a.find("Notes").get("VALUE"), "Calibration trial")
        self.assertNotEqual(a.find("PacketID").get("VALUE"), b.find("PacketID").get("VALUE"))
        factory.assert_called_with(socket.AF_INET, socket.SOCK_DGRAM)

    @patch("nexus_app.send_trigger")
    def test_capture_only_persists_file_check_and_refuses_duplicate(self, trigger):
        session = NexusSession()
        with tempfile.TemporaryDirectory() as folder:
            settings = {"task": "anticipatedCODR", "rep": 1, "config": {"folder": folder}}
            expected = session.start(settings)["trial"]
            self.assertEqual(session.status()["active"], "anticipatedCODR_01")
            Path(folder, expected + ".x2d").write_bytes(b"Synthetic capture")
            self.assertTrue(session.stop()["saved"])
            self.assertIsNone(session.status()["active"])
            with self.assertRaisesRegex(ValueError, "already exists"):
                session.start(settings)
        self.assertEqual([call.args[0] for call in trigger.call_args_list], ["Start", "Stop"])


if __name__ == "__main__":
    unittest.main()
