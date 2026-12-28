import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from metrics import COD_TASKS, FeedbackError, G, feedback, static_body_mass
from nexus_app import (
    NexusSession,
    ForceStream,
    ViconNativeClient,
    LAB_SYSTEM_PLATES,
    LAB_SERIALS,
    LAB_POSITIONS,
    recover_open_static,
    lab_plate_metadata,
    launcher_server,
    force_options,
    hop_uncertainty_options,
    map_datastream_plate_names,
    nexus_force_plate_metadata,
    nexus_plate_mapping_version,
    nexus_plate_heading,
    static_file_status,
    resolve_trigger_address,
    send_trigger,
)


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
        vectors = self.trace((0.5, (0, 0, G * 70)), (0.2, (0, 0, 0)),
                             (0.2, (90, -250, 900)), (0.3, (0, 0, 0)))
        values = feedback("jumpcut90", {1: vectors, 2: self.trace(
            (1.2, (0, 0, 0)))}, self.hz,
            {**self.settings(heading=90), "platePositions": {1: (0, 1), 2: (0, 0)}})
        self.assertAlmostEqual(values["impulse"], -50, delta=0.1)
        self.assertAlmostEqual(values["gct"], 200, delta=0.5)
        self.assertEqual(values["plate"], 1)

    def test_both_cod_tasks_use_physical_fp3_and_the_45_degree_heading(self):
        off = (0.25, (0, 0, 0))
        for task in COD_TASKS:
            with self.subTest(task=task):
                settings = force_options(task, {"cutHeading": 90, "cutPlate": 2})
                self.assertEqual((settings["plate"], settings["heading"]), (3, 45))
                self.assertEqual(settings["candidatePlates"], [3, 4])
                for sign in (-1, 1):
                    with self.subTest(force_sign=sign):
                        fp3 = self.trace(off, (0.2, (sign * 100, sign * 100, 900)), off)
                        fp4 = self.trace(off, (0.2, (sign * 50, sign * 50, 700)), off)
                        values = feedback(task, {1: [(0, 0, 0)], 3: fp3, 4: fp4}, self.hz, settings)
                        self.assertAlmostEqual(values["impulse"], 20 * 2 ** 0.5, delta=0.1)
                        self.assertAlmostEqual(values["gct"], 200, delta=0.5)
                        self.assertEqual(values["plate"], 3)
        jump_cut = force_options("jumpcut90", {"codHeading": 45})
        self.assertEqual(jump_cut["heading"], 90)
        jump_vectors = self.trace((0.5, (0, 0, G * 70)), (0.2, (0, 0, 0)),
                                  (0.2, (0, 100, 900)), (0.3, (0, 0, 0)))
        self.assertAlmostEqual(feedback("jumpcut90", {3: jump_vectors}, self.hz, jump_cut)["impulse"], 20, delta=0.1)

    def test_cod_uses_the_fp4_with_larger_horizontal_contact_impulse(self):
        off = (0.25, (0, 0, 0))
        fp3 = self.trace(off, (0.2, (80, 80, 700)), off)
        fp4 = self.trace(off, (0.2, (150, 150, 1000)), off)
        values = feedback("anticipatedCODR", {3: fp3, 4: fp4}, self.hz,
                          force_options("anticipatedCODR", {}))
        self.assertEqual(values["plate"], 4)
        self.assertAlmostEqual(values["impulse"], 30 * 2 ** 0.5, delta=0.1)
        self.assertAlmostEqual(values["gct"], 200, delta=0.5)

    def test_mass_sums_quiet_weight_on_fp3_and_fp4(self):
        one_second = self.trace((1.0, (0, 0, 30 * G)))
        one_second_other = self.trace((1.0, (0, 0, 43 * G)))
        self.assertAlmostEqual(static_body_mass(one_second, one_second_other, self.hz), 73)
        # Movement at Stop must not spoil the preceding full second.
        moving = [(0, 0, 0)] * self.hz
        self.assertAlmostEqual(static_body_mass(one_second + moving, one_second_other + moving, self.hz), 73)
        with self.assertRaises(FeedbackError):
            static_body_mass(one_second, moving, self.hz)
        with self.assertRaisesRegex(FeedbackError, "at least 1.0 s"):
            static_body_mass(self.trace((0.5, (0, 0, 30 * G))), self.trace((0.5, (0, 0, 43 * G))), self.hz)
        with self.assertRaises(FeedbackError):
            static_body_mass(self.trace((1.0, (0, 0, 0))), self.trace((1.0, (0, 0, 0))), self.hz)
        with self.assertRaises(FeedbackError):
            static_body_mass(self.trace((0.5, (0, 0, 73 * G)), (0.5, (0, 0, 40 * G))), self.trace((1.0, (0, 0, 0))), self.hz)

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

    def test_forward_hop_detects_quiet_start_and_largest_landing_impulse(self):
        quiet = (0.5, (4, 0, G * 70))
        push = (0.2, (0, -700, 950))
        air = (0.4, (0, 0, 0))
        launch = self.trace(quiet, push, air, (0.2, (0, 0, 0)))
        fp3 = self.trace((1.1, (0, 0, 0)), (0.2, (0, 0, 450)))
        fp4 = self.trace((1.1, (0, 0, 0)), (0.2, (0, 0, 900)))
        settings = force_options("fwdhop", {})
        self.assertIsNone(settings["plate"])
        self.assertIsNone(settings["landing"])
        settings["platePositions"] = {2: (0, 1), 3: (1, 0), 4: (0, 0)}
        values = feedback("fwdhop", {1: self.trace((1.3, (0, 0, 0))),
                                     2: launch, 3: fp3, 4: fp4}, self.hz, settings)
        self.assertAlmostEqual(values["distance"], 80, delta=0.2)
        self.assertEqual(values["takeoffPlate"], 2)
        self.assertEqual(values["landingPlate"], 4)

    def test_jumpcut_uses_quiet_start_plate_instead_of_fixed_fp3(self):
        quiet = self.trace((0.5, (0, 0, G * 70)))
        air = self.trace((0.2, (0, 0, 0)))
        cut = self.trace((0.2, (0, 100, 900)))
        off = self.trace((0.3, (0, 0, 0)))
        values = feedback("jumpcut90", {1: self.trace((1.2, (0, 0, 0))),
                                        2: quiet + air + cut + off},
                          self.hz, {**force_options("jumpcut90", {}),
                                    "platePositions": {1: (0, 1), 2: (0, 0)}})
        self.assertEqual(values["plate"], 2)
        self.assertAlmostEqual(values["impulse"], 20, delta=0.1)

    def test_forward_hop_fallback_heading_points_from_fp1_to_fp3(self):
        settings = force_options("fwdhop", {})
        self.assertEqual(settings["heading"], -90)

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


def write_lab_setup(folder):
    root = ET.Element("System")
    mapping = LAB_SYSTEM_PLATES
    positions = {1: (-0.3, 2.252), 2: (-0.3, 1.351),
                 3: (-0.3, 0.45), 4: (0.3, 0.45)}
    for device_id, plate in mapping.items():
        item = ET.SubElement(root, "ParamList")
        for name, value in (("UserID", plate - 1), ("DeviceID", device_id),
                            ("DeviceCategory", "Force Plate"), ("PlatformSerial", LAB_SERIALS[plate]),
                            ("StandardPosition_X", positions[plate][0]),
                            ("StandardPosition_Y", positions[plate][1])):
            ET.SubElement(item, "Param", name=name, value=str(value))
    ET.ElementTree(root).write(Path(folder) / "static01.system")


class CaptureTests(unittest.TestCase):
    @patch("nexus_app.socket.socket")
    def test_udp_packet_uses_trial_name_and_unique_id(self, factory):
        sender = factory.return_value.__enter__.return_value
        name = "jumpcut90_01"
        send_trigger("Start", name, "127.0.0.1", 30, 1)
        send_trigger("Stop", name, "127.0.0.1", 30, 1)
        start, start_fallback, stop, stop_fallback = (
            call.args for call in sender.sendto.call_args_list
        )
        self.assertEqual(start[1], ("255.255.255.255", 30))
        self.assertEqual(start_fallback[1], ("127.0.0.1", 30))
        self.assertTrue(start[0].endswith(b"\0"))
        self.assertEqual(start[0], start_fallback[0])
        self.assertEqual(stop[0], stop_fallback[0])
        a, b = ET.fromstring(start[0][:-1]), ET.fromstring(stop[0][:-1])
        self.assertEqual((a.tag, b.tag), ("CaptureStart", "CaptureStop"))
        self.assertEqual(a.find("Name").get("VALUE"), name)
        self.assertEqual(a.find("Notes").get("VALUE"), "Calibration trial")
        self.assertNotEqual(a.find("PacketID").get("VALUE"), b.find("PacketID").get("VALUE"))
        sender.bind.assert_called_with(("", 31))
        factory.assert_called_with(socket.AF_INET, socket.SOCK_DGRAM)

    @patch("nexus_app.ForceStream")
    @patch("nexus_app.local_udp_listener_addresses", return_value=["127.0.0.1"])
    @patch("nexus_app.send_trigger")
    def test_new_session_static_checks_metadata_after_stop(self, trigger, _listeners, stream_factory):
        for outcome in ("valid", "missing", "mismatch"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                (folder / f"{folder.name}.Session.enf").write_bytes(b"[Node Information]\nTYPE=SESSION\n")
                session = NexusSession()
                stream = stream_factory.return_value
                stream.begin_capture.return_value = 2000
                stream.end_capture.return_value = ({3: [(0, 0, 30 * G)] * 2000, 4: [(0, 0, 40 * G)] * 2000}, 2000, "")
                config = {"folder": str(folder)}
                result = session.start({"task": "static01", "config": config})
                self.assertEqual(result["trial"], "static01")
                stream.wait_ready.assert_called_with({3, 4})
                self.assertEqual(trigger.call_args.args[:2], ("Start", "static01"))
                (folder / "static01.x1d").write_bytes(b"test")
                if outcome == "valid":
                    write_lab_setup(folder)
                elif outcome == "mismatch":
                    (folder / "static01.system").write_text("<System/>")
                with patch("nexus_app.find_capture", return_value=outcome != "missing") as check:
                    result = session.stop()
                self.assertIn(".system", check.call_args.kwargs["extensions"])
                self.assertTrue(result["saved"])
                if outcome == "valid":
                    self.assertAlmostEqual(result["values"]["mass"], 70)
                else:
                    self.assertEqual(result["values"], {})
                    self.assertIn("withheld", result["warning"])
                    with self.assertRaises(FeedbackError):
                        session.start({"task": "static01", "retry": True, "config": config})

    @patch("nexus_app.ForceStream")
    @patch("nexus_app.local_udp_listener_addresses", return_value=["127.0.0.1"])
    @patch("nexus_app.send_trigger")
    def test_static_save_unlocks_only_the_current_session(self, trigger, _listeners, stream_factory):
        session = NexusSession()
        stream = stream_factory.return_value
        hz = 2000
        stream.begin_capture.return_value = hz
        stream.end_capture.return_value = ({3: [(0, 0, 30 * G)] * hz, 4: [(0, 0, 40 * G)] * hz}, hz, "")
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as other:
            write_lab_setup(folder)
            device_to_plate, _ = nexus_force_plate_metadata(folder)
            mapping_version = nexus_plate_mapping_version(device_to_plate)
            config = {"folder": folder}
            cut = {"task": "anticipatedCODR", "rep": 1, "config": config}
            static = {"task": "static01", "config": config}
            with self.assertRaisesRegex(ValueError, "Record and save static01"):
                session.start(cut)
            trigger.assert_not_called()

            self.assertEqual(session.start(static)["trial"], "static01")
            self.assertEqual(session.status(folder)["active"], "static01")
            Path(folder, "static01.x1d").write_bytes(b"Synthetic device data")
            self.assertIsNone(session.status(folder)["staticId"])
            static_result = session.stop()
            self.assertTrue(static_result["saved"])
            self.assertAlmostEqual(static_result["values"]["mass"], 70)
            self.assertEqual(static_result["values"]["massWindowSeconds"], 1.0)
            self.assertEqual(static_result["mappingVersion"], mapping_version)
            self.assertFalse(static_result["staticOptical"])
            self.assertEqual(NexusSession().status(folder)["staticId"], static_result["staticId"])
            self.assertEqual(session.start(static)["staticId"], static_result["staticId"])
            static_retry = session.start({**static, "retry": True})
            self.assertEqual(static_retry["trial"], "static01_retry01")
            self.assertEqual(session.status(folder)["activeRepTrial"], "static01")
            Path(folder, "static01_retry01.x1d").write_bytes(b"Fresh quiet-standing device data")
            Path(folder, "static01_retry01.system").write_bytes(Path(folder, "static01.system").read_bytes())
            static_retry_result = session.stop()
            self.assertTrue(static_retry_result["saved"])
            self.assertEqual(static_retry_result["repTrial"], "static01")
            self.assertEqual(static_retry_result["values"]["massWindowSeconds"], 1.0)
            self.assertEqual(static_retry_result["staticTrialName"], "static01_retry01")
            config.update(mass=70, massMappingVersion=static_retry_result["mappingVersion"],
                          massStaticId=static_retry_result["staticId"])
            self.assertIsNone(session.status(other)["staticId"])
            with self.assertRaisesRegex(ValueError, "Record and save static01"):
                session.start({**cut, "config": {"folder": other}})

            started = session.start(cut)
            self.assertEqual(started["trial"], "anticipatedCODR_01")
            stream.wait_ready.assert_any_call({3, 4})
            stream.wait_ready.assert_called_with({3, 4})
            stream.begin_capture.assert_called_with({3, 4})
            vectors = [(0, 0, 0)] * 500 + [(100, 100, 900)] * 400 + [(0, 0, 0)] * 500
            stream.end_capture.return_value = ({3: vectors}, hz, "")
            Path(folder, "anticipatedCODR_01.x2d").write_bytes(b"Synthetic optical data")
            cut_result = session.stop()
            self.assertTrue(cut_result["saved"])
            self.assertAlmostEqual(cut_result["values"]["impulse"], 20 * 2 ** 0.5, delta=0.1)
            with self.assertRaisesRegex(ValueError, "already exists"):
                session.start(cut)
            Path(folder, "anticipatedCODR_01_retry01.x2d").write_bytes(b"Previous retry capture")
            retry = session.start({**cut, "retry": True})
            self.assertEqual(retry["trial"], "anticipatedCODR_01_retry02")
            self.assertEqual(retry["repTrial"], "anticipatedCODR_01")
            self.assertEqual(retry["retryAttempt"], 2)
            self.assertEqual(trigger.call_args_list[-1].args[:2], ("Start", "anticipatedCODR_01_retry02"))
            Path(folder, "anticipatedCODR_01_retry02.x2d").write_bytes(b"Saved retry capture")
            retry_result = session.stop()
            self.assertTrue(retry_result["saved"])
            self.assertEqual(retry_result["trial"], "anticipatedCODR_01_retry02")
            self.assertEqual(retry_result["repTrial"], "anticipatedCODR_01")
            unanticipated = {"task": "unanticipatedCODR", "rep": 5, "config": config}
            extra_attempt = session.start(unanticipated)
            self.assertEqual(extra_attempt["trial"], "unanticipatedCOD_05")
            Path(folder, "unanticipatedCOD_05.x2d").write_bytes(b"Saved fifth unanticipated attempt")
            with self.assertRaisesRegex(ValueError, "Choose L or R"):
                session.stop()
            extra_result = session.stop({"cutDirection": "L"})
            self.assertTrue(extra_result["saved"])
            self.assertEqual(extra_result["trial"], "unanticipatedCOD_05")
            self.assertEqual(extra_result["repTrial"], "unanticipatedCODR_05")
            self.assertEqual(extra_result["cutDirection"], "L")
            with self.assertRaisesRegex(ValueError, "attempt 01–9999"):
                session.start({"task": "anticipatedCODR", "rep": 5, "config": config})
        self.assertEqual([call.args[:2] for call in trigger.call_args_list], [
            ("Start", "static01"), ("Stop", "static01"),
            ("Start", "static01_retry01"), ("Stop", "static01_retry01"),
            ("Start", "anticipatedCODR_01"), ("Stop", "anticipatedCODR_01"),
            ("Start", "anticipatedCODR_01_retry02"), ("Stop", "anticipatedCODR_01_retry02"),
            ("Start", "unanticipatedCOD_05"), ("Stop", "unanticipatedCOD_05"),
        ])
        self.assertIsNone(trigger.call_args_list[0].args[-1])

    @patch("nexus_app.ForceStream")
    @patch("nexus_app.local_udp_listener_addresses", return_value=["127.0.0.1"])
    @patch("nexus_app.send_trigger")
    def test_dynamic_plate_tasks_capture_all_four_nexus_force_plates(self, trigger, _listeners, stream_factory):
        session = NexusSession()
        stream = stream_factory.return_value
        stream.begin_capture.return_value = 2000
        stream.end_capture.return_value = ({}, 2000, "")
        with tempfile.TemporaryDirectory() as folder:
            write_lab_setup(folder)
            mapping = LAB_SYSTEM_PLATES
            Path(folder, "static01.x1d").write_bytes(b"Saved static device data")
            static = static_file_status(Path(folder))
            version = nexus_plate_mapping_version(mapping)
            config = {"folder": folder, "mass": 70,
                      "massStaticId": static["staticId"], "massMappingVersion": version}

            for task in ("fwdhop", "jumpcut90"):
                started = session.start({"task": task, "rep": 1, "config": config})
                self.assertEqual(started["trial"], task + "_01")
                stream.wait_ready.assert_called_with({1, 2, 3, 4})
                stream.begin_capture.assert_called_with({1, 2, 3, 4})
                Path(folder, task + "_01.x2d").write_bytes(b"Synthetic optical capture")
                result = session.stop()
                self.assertTrue(result["saved"])

        self.assertEqual([call.args[:2] for call in trigger.call_args_list], [
            ("Start", "fwdhop_01"), ("Stop", "fwdhop_01"),
            ("Start", "jumpcut90_01"), ("Stop", "jumpcut90_01"),
        ])

    @patch("nexus_app.ForceStream")
    @patch("nexus_app.send_trigger")
    def test_incomplete_static_cannot_unlock_tasks_or_be_overwritten(self, trigger, _stream):
        session = NexusSession()
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "static01.x2d").write_bytes(b"Optical data only")
            Path(folder, "static01.x1d").touch()
            self.assertIsNone(session.status(folder)["staticId"])
            config = {"folder": folder}
            with self.assertRaisesRegex(ValueError, "Incomplete static01"):
                session.start({"task": "static01", "config": config})
            with self.assertRaisesRegex(ValueError, "Record and save static01"):
                session.start({"task": "unanticipatedCODR", "rep": 1, "config": config})
        trigger.assert_not_called()

    @patch("nexus_app.ForceStream")
    @patch("nexus_app.send_trigger")
    def test_static_requires_nexus_device_mapping_before_trigger(self, trigger, stream_factory):
        session = NexusSession()
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(FeedbackError, "force-plate mapping is missing"):
                session.start({"task": "static01", "config": {"folder": folder}})
        trigger.assert_not_called()
        stream_factory.return_value.begin_capture.assert_not_called()


class NexusMappingTests(unittest.TestCase):
    def test_new_session_accepts_renumbered_hardware_and_blocks_serial_swap(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            write_lab_setup(folder)
            path = folder / "static01.system"
            root = ET.parse(path).getroot()
            devices = {1: 28, 2: 27, 3: 26, 4: 29}
            for item in root:
                params = {child.get("name"): child for child in item}
                plate = int(params["UserID"].get("value")) + 1
                params["DeviceID"].set("value", str(devices[plate]))
            ET.ElementTree(root).write(path)
            self.assertEqual(lab_plate_metadata(folder)[0], LAB_SYSTEM_PLATES)
            self.assertEqual(lab_plate_metadata(folder, "static01")[0], LAB_SYSTEM_PLATES)
            self.assertFalse(lab_plate_metadata(folder, "static01_retry01")[0])
            for item in root:
                params = {child.get("name"): child for child in item}
                plate = int(params["UserID"].get("value")) + 1
                if plate in (1, 2):
                    params["PlatformSerial"].set("value", LAB_SERIALS[3 - plate])
            ET.ElementTree(root).write(path)
            self.assertFalse(lab_plate_metadata(folder)[0])
            self.assertFalse(recover_open_static(folder, {"staticTrialName": "static01"}))

    @patch("nexus_app.ForceStream")
    @patch("nexus_app.recover_open_static")
    def test_new_session_clears_previous_static_result_before_next_folder(self, recover, stream_factory):
        session = NexusSession()
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            Path(first, "static01.x1d").write_bytes(b"sample")
            recover.return_value = {"staticId": static_file_status(Path(first))["staticId"]}
            session.configure({"folder": first})
            self.assertTrue(session.status()["recoveredStatic"])
            session.last_result = {"trial": "static01"}
            session.configure({"clearFolder": True})
            self.assertIsNone(session.status()["last"])
            self.assertIsNone(session.status()["recoveredStatic"])
            session.configure({"folder": second})
            self.assertIsNone(session.status()["staticId"])
            self.assertIsNone(session.status()["last"])
            recover.assert_called_once()

    def test_startup_sync_keeps_selected_folder_until_explicit_clear(self):
        session = NexusSession()
        session.force_stream = Mock()
        session.force_stream.configure.return_value = {"state": "streaming"}
        with tempfile.TemporaryDirectory() as folder:
            with patch("nexus_app.nexus_session_folder", side_effect=lambda value: Path(value)), \
                    patch("nexus_app.static_file_status", return_value={}):
                session.configure({"host": "localhost:801", "folder": folder})
                session.configure({"host": "localhost:801", "folder": ""})
                self.assertEqual(session.session_path, folder)
                self.assertEqual(session.force_stream.configure.call_args.args[1], Path(folder))
                session.configure({"host": "localhost:801", "folder": "", "clearFolder": True})
                self.assertEqual(session.session_path, "")
                self.assertIsNone(session.force_stream.configure.call_args.args[1])

    def test_lab_loads_override_saved_fp1_fp2_labels(self):
        mapping = {25: 4, 26: 3, 27: 1, 28: 2}
        plates, source, error = map_datastream_plate_names(
            ["Unnamed Device 26", "Unnamed Device 27", "Unnamed Device 28", "Unnamed Device 29"], mapping
        )
        self.assertEqual(plates, (3, 2, 1, 4))
        self.assertIn("Lab load calibration", source)
        self.assertEqual(error, "")

    def test_changed_order_rename_duplicate_missing_or_extra_channel_blocks_mapping(self):
        names = [f"Unnamed Device {n}" for n in range(26, 30)]
        for observed in (names[::-1], names[:3], names + ["FP5"], names[:3] + [names[0]],
                         names[:3] + ["Unnamed Device 30"], ["FP3", "FP2", "FP1", "FP4"]):
            with self.subTest(observed=observed):
                plates, source, error = map_datastream_plate_names(observed, LAB_SYSTEM_PLATES)
                self.assertIsNone(plates)
                self.assertFalse(source)
                self.assertIn("Expected", error)

    def test_saved_mapping_change_blocks_even_with_same_four_live_channels(self):
        for mapping in ({}, {29: 4, 26: 3, 28: 1, 27: 2}, {25: 4, 26: 3, 27: 2, 28: 1}):
            plates, _, error = map_datastream_plate_names(
                [f"Unnamed Device {n}" for n in range(26, 30)], mapping
            )
            self.assertIsNone(plates)
            self.assertIn(".system", error)
            self.assertFalse(nexus_plate_mapping_version(mapping))

    @patch("nexus_app.send_trigger")
    @patch("nexus_app.ForceStream")
    def test_mismatch_blocks_static_trigger(self, stream, trigger):
        with tempfile.TemporaryDirectory() as folder:
            with patch("nexus_app.nexus_force_plate_metadata", return_value=({25: 4, 26: 3, 27: 2, 28: 1}, {})):
                with self.assertRaisesRegex(FeedbackError, "differs"):
                    NexusSession().start({"task": "static01", "config": {"folder": folder}})
            stream.return_value.begin_capture.assert_not_called()
            trigger.assert_not_called()

    def test_same_count_reorder_clears_live_labels_and_invalidates_rep(self):
        client = object.__new__(ViconNativeClient)
        client.client = None
        client.device_to_plate = LAB_SYSTEM_PLATES
        client.library = Mock()
        names = [f"Unnamed Device {n}" for n in range(26, 30)]

        def device_count(handle, count):
            count._obj.result = 2
            count._obj.count = len(names)

        def device_name(handle, index, size, name, kind):
            name.value = names[index].encode()
            kind._obj.value = 1
            return 2

        client.library.Client_GetDeviceCount.side_effect = device_count
        client.library.Client_GetDeviceName.side_effect = device_name
        with patch.object(ForceStream, "configure"):
            stream = ForceStream()

        def frame(number):
            client._discover_force_plate_ids(4)
            vectors = {str(i): [[0, 0, -800]] for i in (1, 2, 3, 4)} if client.mapping_ready else {}
            stream._accept_frame(dict(frame=number, rate=200, vectors=vectors,
                                      **client.mapping_status()), stream.generation)

        frame(1)
        stream.begin_capture({3, 4})
        names[0], names[1] = names[1], names[0]
        frame(2)
        status = stream.status()
        self.assertEqual(status["state"], "mapping-error")
        self.assertEqual(status["plates"], [])
        self.assertEqual(status["plateMapping"], {})
        with self.assertRaisesRegex(FeedbackError, "Expected"):
            stream.wait_ready({1, 2, 3, 4})
        self.assertIn("Expected", stream.end_capture()[2])
        with self.assertRaisesRegex(FeedbackError, "Expected"):
            stream.begin_capture({3, 4})
        names[0], names[1] = names[1], names[0]
        frame(3)
        self.assertEqual(stream.status()["state"], "streaming")

    @patch("nexus_app.open_edge")
    @patch("nexus_app.HTTPConnection")
    @patch("nexus_app.LocalAppServer")
    def test_launcher_skips_legacy_server(self, server, connection, edge):
        import errno
        server.side_effect = [OSError(errno.EADDRINUSE, "busy"), "new server"]
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"active": null}'
        self.assertEqual(launcher_server(8765, False), "new server")
        self.assertEqual(server.call_args.args[0][1], 8767)
        edge.assert_not_called()

    def test_hop_heading_uses_nexus_fp1_to_fp3_positions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = ET.Element("System")
            for user_id, device_id, x, y in ((0, 28, -0.3, 2.252), (1, 27, -0.3, 1.351),
                                             (2, 26, -0.3, 0.45), (3, 29, 0.3, 0.45)):
                item = ET.SubElement(root, "ParamList")
                for name, value in (("UserID", user_id), ("DeviceID", device_id),
                                    ("DeviceCategory", "Force Plate"),
                                    ("StandardPosition_X", x), ("StandardPosition_Y", y)):
                    ET.SubElement(item, "Param", name=name, value=str(value))
            ET.ElementTree(root).write(Path(folder) / "static01.system")
            self.assertEqual(nexus_force_plate_metadata(folder)[0], {28: 1, 27: 2, 26: 3, 29: 4})
            self.assertAlmostEqual(nexus_plate_heading(folder, 1, 3), -90)
            self.assertEqual(lab_plate_metadata(folder), ({}, {}))

            for item in root:
                params = {element.get("name"): element for element in item}
                plate = int(params["UserID"].get("value")) + 1
                ET.SubElement(item, "Param", name="PlatformSerial", value=LAB_SERIALS[plate])
            ET.ElementTree(root).write(Path(folder) / "static01.system")
            self.assertEqual(lab_plate_metadata(folder)[0], LAB_SYSTEM_PLATES)
            params["StandardPosition_X"].set("value", "1.1234")
            ET.ElementTree(root).write(Path(folder) / "static01.system")
            self.assertEqual(lab_plate_metadata(folder), ({}, {}))

    def test_loopback_routes_to_nexus_bound_local_interface(self):
        with patch("nexus_app.local_udp_listener_addresses", return_value=["192.168.10.1"]):
            address, note = resolve_trigger_address("127.0.0.1", 30)
        self.assertEqual(address, "192.168.10.1")
        self.assertIn("UDP broadcast", note)

    def test_loopback_fails_clearly_when_nexus_is_not_listening(self):
        with patch("nexus_app.local_udp_listener_addresses", return_value=[]):
            with self.assertRaisesRegex(ValueError, "No local Nexus UDP receiver"):
                resolve_trigger_address("127.0.0.1", 30)


if __name__ == "__main__":
    unittest.main()
