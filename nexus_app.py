"""Run the Dynamic Task App locally on the Nexus workstation."""

import argparse
import ctypes
import errno
import hashlib
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
from functools import lru_cache
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from stat import S_ISREG
from threading import Condition, Lock, Thread
from urllib.parse import urlsplit
from uuid import uuid4
from xml.etree import ElementTree as ET

from metrics import COD_TASKS, CUT_TASKS, STATIC_MASS_WINDOW, FeedbackError, feedback, static_measurement

ROOT = Path(__file__).resolve().parent
TASKS = {"sldj", "fwdhop"} | CUT_TASKS
TASK_PLATE = 3
STATIC_TRIAL = "static01"
OPTICAL_CAPTURE = (".x2d",)
DEVICE_CAPTURE = (".x1d",)
TRIAL_EXTENSIONS = {*OPTICAL_CAPTURE, *DEVICE_CAPTURE, ".xcp", ".enf", ".c3d", ".trial"}
MAX_FORCE_SECONDS = 120
CUT_CAPTURE_POSTROLL = 0.75
DEFAULT_DATASTREAM_HOST = "localhost:801"
DATASTREAM_SUCCESS = 2
DATASTREAM_NO_FRAME = 10
DATASTREAM_CLIENT_PULL = 1
DATASTREAM_FRAME_TIMEOUT = 2.0
DATASTREAM_FORCE_PLATE_TYPE = 1
# Physical loads on all four plates established the ordered SDK channels.
# The saved system IDs describe geometry and differ from the live SDK IDs.
PLATE_MAPPING_ALGORITHM = "lab-serial-v5"
# Nexus assigns DeviceID per session. Serial numbers identify physical platforms.
LAB_SERIALS = {1: "9551M.1", 2: "9136M.1", 3: "7386M.1", 4: "7387M.1"}
LAB_SYSTEM_PLATES = {25: 4, 26: 3, 27: 1, 28: 2}
LAB_POSITIONS = {1: (-0.3, 2.252), 2: (-0.3, 1.351), 3: (-0.3, 0.45), 4: (0.3, 0.45)}
LAB_STREAM_NAMES = tuple(f"Unnamed Device {device}" for device in (26, 27, 28, 29))
LAB_STREAM_ORDER = (3, 2, 1, 4)
TRIGGER_BROADCAST_ADDRESS = "255.255.255.255"
TRIGGER_SOURCE_PORT = 31


def nexus_force_plate_metadata(folder):
    devices, positions, _ = _system_details(folder)
    return devices, positions


def _system_details(folder, trial=None):
    """Read session IDs, physical serials and plate geometry from the trial or newest system."""
    # Never fall back to older labels if the newest file is incomplete.
    try:
        latest = (Path(folder) / f"{trial}.system" if trial else
                  max(Path(folder).glob("*.system"), key=lambda path: path.stat().st_mtime_ns))
        info = latest.stat()
        return _read_system_plates(latest, info.st_mtime_ns, info.st_size)
    except (ValueError, OSError, ET.ParseError):
        return {}, {}, {}


@lru_cache(maxsize=4)
def _read_system_plates(path, modified_ns, size):
    """Cache by file revision so live status checks avoid repeated XML parsing."""
    root = ET.parse(path).getroot()
    device_to_plate, positions, serials = {}, {}, {}
    for item in root.iter("ParamList"):
        params = {child.attrib.get("name"): child.attrib.get("value")
                  for child in item if child.tag == "Param"}
        if params.get("DeviceCategory") != "Force Plate":
            continue
        try:
            plate = int(params["UserID"]) + 1
            device_id = int(params["DeviceID"])
            position = (float(params["StandardPosition_X"]),
                        float(params["StandardPosition_Y"]))
        except (KeyError, TypeError, ValueError):
            return {}, {}, {}
        if plate in positions or device_id in device_to_plate:
            return {}, {}, {}
        device_to_plate[device_id] = plate
        positions[plate] = position
        serials[plate] = (params.get("PlatformSerial") or "").strip()
    if set(positions) != {1, 2, 3, 4}:
        return {}, {}, {}
    return device_to_plate, positions, serials


def lab_plate_metadata(folder, trial=None):
    """Normalize session-local IDs only after verifying each plate's identity and geometry."""
    if not folder:
        return {}, {}
    devices, positions, serials = _system_details(folder, trial)
    if not devices or serials != LAB_SERIALS or any(
        not math.isclose(actual, expected, abs_tol=1e-6)
        for plate, xy in LAB_POSITIONS.items()
        for actual, expected in zip(positions[plate], xy)
    ):
        return {}, {}
    return LAB_SYSTEM_PLATES, positions


def new_nexus_session(folder):
    """Nexus creates a session marker before it writes the first trial's .system."""
    if not folder:
        return False
    folder = Path(folder)
    try:
        marker = folder / f"{folder.name}.Session.enf"
        with marker.open("rb") as session:
            if b"TYPE=SESSION" not in session.read(1024).upper().replace(b" ", b""):
                return False
        return not any(path.name.casefold() != marker.name.casefold()
                       and path.suffix.lower() in TRIAL_EXTENSIONS | {".system"}
                       for path in folder.iterdir())
    except OSError:
        return False


def capture_plate_metadata(folder, *, first_static=False):
    """Only the initial static can start on the load-checked live order alone."""
    devices, positions = lab_plate_metadata(folder)
    if not devices and first_static and new_nexus_session(folder):
        return LAB_SYSTEM_PLATES, {}
    return devices, positions


def nexus_plate_mapping_version(device_to_plate):
    if device_to_plate != LAB_SYSTEM_PLATES:
        return ""
    encoded = json.dumps([sorted(LAB_SERIALS.items()), sorted(LAB_POSITIONS.items()), LAB_STREAM_NAMES, LAB_STREAM_ORDER])
    digest = hashlib.sha256(encoded.encode("ascii")).hexdigest()[:16]
    return f"{PLATE_MAPPING_ALGORITHM}:{digest}"


def map_datastream_plate_names(device_names, device_to_plate):
    """Accept only the exact ordered live channels verified by loading FP1–FP4."""
    if tuple(device_names) != LAB_STREAM_NAMES:
        observed = ", ".join(device_names) or "none"
        return None, "", (
            f"Expected {', '.join(LAB_STREAM_NAMES)} in that order. Received {observed}. "
            "Restore the calibrated Nexus System and check the plates."
        )
    if device_to_plate != LAB_SYSTEM_PLATES:
        return None, "", (
            "Choose the active session in Nexus setup. Its latest .system file must match "
            "the calibrated plate serials and positions."
        )
    return LAB_STREAM_ORDER, "Lab load calibration", ""


def nexus_plate_heading(folder, start_plate, target_plate):
    """Find the global direction between Nexus FP labels in the saved system setup."""
    _, positions = nexus_force_plate_metadata(folder)
    if start_plate not in positions or target_plate not in positions:
        return None
    dx = positions[target_plate][0] - positions[start_plate][0]
    dy = positions[target_plate][1] - positions[start_plate][1]
    if math.hypot(dx, dy) < 1e-6:
        return None
    return math.degrees(math.atan2(dy, dx))


def local_udp_listener_addresses(port):
    """Return IPv4 addresses where the local Nexus process listens on port."""
    if os.name != "nt":
        return []
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
        get_table = iphlpapi.GetExtendedUdpTable
        get_table.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_int,
                              ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        get_table.restype = ctypes.c_ulong
        required = ctypes.c_ulong(0)
        result = get_table(None, ctypes.byref(required), 0, socket.AF_INET, 1, 0)
        if result not in (0, 122) or required.value < 4:
            return []
        table = ctypes.create_string_buffer(required.value)
        result = get_table(ctypes.cast(table, ctypes.c_void_p), ctypes.byref(required),
                           0, socket.AF_INET, 1, 0)
        if result != 0 or required.value < 4:
            return []

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        open_process.restype = ctypes.c_void_p
        query_image = kernel32.QueryFullProcessImageNameW
        query_image.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p,
                                ctypes.POINTER(ctypes.c_ulong)]
        query_image.restype = ctypes.c_int
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        raw = table.raw
        count = struct.unpack_from("<I", raw, 0)[0]
        row_size = 12  # MIB_UDPROW_OWNER_PID: address, port, process id
        if count > (required.value - 4) // row_size:
            return []
        result_addresses = []
        for row in range(count):
            address_value, port_value, pid = struct.unpack_from("<III", raw, 4 + row * row_size)
            if socket.ntohs(port_value & 0xFFFF) != int(port):
                continue
            handle = open_process(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                continue
            try:
                image = ctypes.create_unicode_buffer(32768)
                image_size = ctypes.c_ulong(len(image))
                if not query_image(handle, 0, image, ctypes.byref(image_size)):
                    continue
                if Path(image.value).name.casefold() != "nexus.exe":
                    continue
            finally:
                close_handle(handle)
            address = socket.inet_ntoa(struct.pack("<I", address_value))
            if address not in result_addresses:
                result_addresses.append(address)
        return result_addresses
    except (AttributeError, OSError, TypeError, ValueError):
        return []


def resolve_trigger_addresses(address, port, listener_addresses=None):
    """Route a loopback shortcut to every local interface bound by Nexus."""
    target = ipaddress.IPv4Address(address)
    if not target.is_loopback:
        return [str(target)], ""
    listeners = (local_udp_listener_addresses(port) if listener_addresses is None
                 else listener_addresses)
    parsed = []
    for listener in listeners:
        try:
            parsed.append(ipaddress.IPv4Address(listener))
        except ipaddress.AddressValueError:
            continue
    if any(item.is_unspecified for item in parsed):
        return [str(target)], ""
    addresses = [str(item) for item in parsed if not item.is_multicast]
    if addresses:
        if len(addresses) == 1 and addresses[0] == str(target):
            return addresses, ""
        destinations = ", ".join(addresses)
        return addresses, f"Sending a UDP broadcast and local Nexus triggers to {destinations}."
    raise ValueError(
        f"No local Nexus UDP receiver was found on port {port}. In Nexus, set Start/Stop over network to Receive, then Arm and Lock."
    )


def resolve_trigger_address(address, port, listener_addresses=None):
    """Return one routed address for callers that need a single destination."""
    addresses, note = resolve_trigger_addresses(address, port, listener_addresses)
    return addresses[0], note


def choose_nexus_session_folder(current=""):
    """Show a native folder picker for the existing session directory open in Nexus."""
    root = None
    try:
        import tkinter as tk
        from tkinter import filedialog

        candidates = [Path(current).expanduser() if current else None, ROOT.parent, ROOT]
        initial_dir = next((path for path in candidates if path and path.is_dir()), Path.cwd())
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update_idletasks()
        return filedialog.askdirectory(
            parent=root,
            title="Choose the participant or pilot session folder open in Nexus",
            initialdir=str(initial_dir),
            mustexist=True,
        )
    except Exception as exc:
        raise ValueError("Could not open the folder picker. Enter the existing Nexus session folder path manually.") from exc
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass


def send_trigger(action, name, address, port, rep):
    packet = ET.Element(f"Capture{action}", {"RESULT": "SUCCESS"} if action == "Stop" else {})
    ET.SubElement(packet, "Name", VALUE=name)
    if action == "Start":
        notes = "Calibration trial" if rep == 1 else ""
        ET.SubElement(packet, "Notes", VALUE=notes)
        ET.SubElement(packet, "Description", VALUE="")
    ET.SubElement(packet, "DatabasePath", VALUE="")
    ET.SubElement(packet, "Delay", VALUE="33")
    ET.SubElement(packet, "PacketID", VALUE=str(uuid4().int % 2147483647))
    declaration = b'<?xml version="1.0" encoding="UTF-8" standalone="no" ?>'
    payload = declaration + ET.tostring(packet, encoding="utf-8") + b"\0"
    destinations = address if isinstance(address, (list, tuple)) else [address]
    errors = []
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            sender.bind(("", TRIGGER_SOURCE_PORT))
        except OSError:
            pass
        for destination in [TRIGGER_BROADCAST_ADDRESS, *destinations]:
            try:
                sender.sendto(payload, (destination, port))
            except OSError as exc:
                errors.append(exc)
            else:
                sent += 1
    if not sent and errors:
        raise errors[0]


class _COutputCount(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("result", ctypes.c_int), ("count", ctypes.c_uint)]


class _COutputFrameNumber(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("result", ctypes.c_int), ("frame", ctypes.c_uint)]


class _COutputFrameRate(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("result", ctypes.c_int), ("rate", ctypes.c_double)]


class _COutputForceVector(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("result", ctypes.c_int), ("vector", ctypes.c_double * 3)]


def _datastream_c_directory():
    configured = os.environ.get("VICON_DATASTREAM_C_PATH")
    candidates = [Path(configured)] if configured else []
    candidates.extend((
        Path(r"C:\Program Files\Vicon\DataStream SDK\Win64\C"),
        Path(r"C:\Program Files (x86)\Vicon\DataStream SDK\Win64\C"),
    ))
    for candidate in candidates:
        if candidate.is_file() and candidate.name.lower() == "vicondatastreamsdk_c.dll":
            candidate = candidate.parent
        if (candidate / "ViconDataStreamSDK_C.dll").is_file():
            return candidate
    return None


class ViconNativeClient:
    """Small ctypes adapter for the installed Vicon DataStream C SDK."""

    def __init__(self, host, device_to_plate=None):
        self.device_to_plate = {int(device): int(plate)
                                for device, plate in (device_to_plate or {}).items()}
        self.force_plate_ids = None
        self.mapping_ready = False
        self.mapping_source = ""
        self.mapping_error = "Waiting for Nexus force-plate device names."
        directory = _datastream_c_directory()
        if directory is None:
            raise FeedbackError(
                "Vicon DataStream SDK Win64 C API was not found. Install the Vicon DataStream SDK or set "
                "VICON_DATASTREAM_C_PATH to its Win64\\C folder."
            )
        self.dll_directory = os.add_dll_directory(str(directory)) if hasattr(os, "add_dll_directory") else None
        loader = ctypes.WinDLL if os.name == "nt" else ctypes.CDLL
        self.library = loader(str(directory / "ViconDataStreamSDK_C.dll"))
        self.client = None
        self._bind()
        self.client = self.library.Client_Create()
        if not self.client:
            raise FeedbackError("The Vicon DataStream SDK could not create a client.")
        if not self.library.Client_Connect(self.client, host.encode("utf-8")):
            self.close()
            raise FeedbackError(f"Could not connect to Vicon DataStream at {host}. Check Nexus is in Live mode.")
        self._check(self.library.Client_EnableDeviceData(self.client), "Enable Nexus device data")
        # Pre-fetch prevents decoding both plates from holding up Nexus frame reception.
        self._check(self.library.Client_SetStreamMode(self.client, DATASTREAM_CLIENT_PULL),
                    "Set Vicon client-pull mode")

    def _bind(self):
        lib = self.library
        lib.Client_Create.argtypes = []
        lib.Client_Create.restype = ctypes.c_void_p
        lib.Client_Destroy.argtypes = [ctypes.c_void_p]
        lib.Client_Destroy.restype = None
        lib.Client_Connect.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        lib.Client_Connect.restype = ctypes.c_int
        lib.Client_IsConnected.argtypes = [ctypes.c_void_p]
        lib.Client_IsConnected.restype = ctypes.c_int
        lib.Client_Disconnect.argtypes = [ctypes.c_void_p]
        lib.Client_Disconnect.restype = ctypes.c_int
        lib.Client_EnableDeviceData.argtypes = [ctypes.c_void_p]
        lib.Client_EnableDeviceData.restype = ctypes.c_int
        lib.Client_SetStreamMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.Client_SetStreamMode.restype = ctypes.c_int
        lib.Client_GetFrame.argtypes = [ctypes.c_void_p]
        lib.Client_GetFrame.restype = ctypes.c_int
        lib.Client_GetFrameNumber.argtypes = [ctypes.c_void_p, ctypes.POINTER(_COutputFrameNumber)]
        lib.Client_GetFrameNumber.restype = None
        lib.Client_GetFrameRate.argtypes = [ctypes.c_void_p, ctypes.POINTER(_COutputFrameRate)]
        lib.Client_GetFrameRate.restype = None
        lib.Client_GetForcePlateCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(_COutputCount)]
        lib.Client_GetForcePlateCount.restype = None
        lib.Client_GetDeviceCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(_COutputCount)]
        lib.Client_GetDeviceCount.restype = None
        lib.Client_GetDeviceName.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)
        ]
        lib.Client_GetDeviceName.restype = ctypes.c_int
        lib.Client_GetForcePlateSubsamples.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(_COutputCount)]
        lib.Client_GetForcePlateSubsamples.restype = None
        lib.Client_GetGlobalForceVectorForSubsample.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(_COutputForceVector)
        ]
        lib.Client_GetGlobalForceVectorForSubsample.restype = None

    @staticmethod
    def _check(result, action):
        if result != DATASTREAM_SUCCESS:
            raise FeedbackError(f"{action} failed (Vicon DataStream result {result}).")

    def _discover_force_plate_ids(self, count):
        # Clear the previous frame's labels before any SDK call can fail.
        self.mapping_ready = False
        self.mapping_source = ""
        self.force_plate_ids = ()
        devices = _COutputCount()
        self.library.Client_GetDeviceCount(self.client, ctypes.byref(devices))
        if devices.result != DATASTREAM_SUCCESS:
            self.mapping_error = "Nexus DataStream did not provide its device list."
            return
        names = []
        for index in range(devices.count):
            name = ctypes.create_string_buffer(128)
            device_type = ctypes.c_int()
            result = self.library.Client_GetDeviceName(
                self.client, index, len(name), name, ctypes.byref(device_type)
            )
            if result != DATASTREAM_SUCCESS:
                self.mapping_error = f"Could not read Nexus device {index + 1}. Check the active System."
                return
            if device_type.value == DATASTREAM_FORCE_PLATE_TYPE:
                names.append(name.value.decode("utf-8", "replace"))
        if len(names) != count:
            self.mapping_error = (
                f"Nexus reports {count} force plates but listed {len(names)} force-plate devices."
            )
            return
        plate_ids, source, error = map_datastream_plate_names(names, self.device_to_plate)
        if plate_ids is None:
            self.mapping_error = error
            return
        self.force_plate_ids = plate_ids
        self.mapping_ready = True
        self.mapping_source = source
        self.mapping_error = ""

    def mapping_status(self):
        return {
            "mappingReady": self.mapping_ready,
            "mappingSource": self.mapping_source,
            "mappingError": self.mapping_error,
            "plateMapping": {str(index + 1): plate for index, plate in enumerate(self.force_plate_ids or ())},
        }

    def next_frame(self):
        no_frame_since = None
        while True:
            if not self.library.Client_IsConnected(self.client):
                raise FeedbackError("The Vicon DataStream connection to Nexus closed.")
            result = self.library.Client_GetFrame(self.client)
            if result == DATASTREAM_SUCCESS:
                break
            if result == DATASTREAM_NO_FRAME:
                # ClientPull can return between camera ticks. Keep the subscription
                # through short gaps, then reconnect if Nexus stays idle.
                if no_frame_since is None:
                    no_frame_since = time.monotonic()
                elif time.monotonic() - no_frame_since >= DATASTREAM_FRAME_TIMEOUT:
                    raise FeedbackError("No new Vicon DataStream frame arrived within 2 seconds.")
                time.sleep(0.001)
                continue
            raise FeedbackError(f"Vicon DataStream could not read a live frame (result {result}).")
        frame = _COutputFrameNumber()
        rate = _COutputFrameRate()
        plate_count = _COutputCount()
        self.library.Client_GetFrameNumber(self.client, ctypes.byref(frame))
        self.library.Client_GetFrameRate(self.client, ctypes.byref(rate))
        self.library.Client_GetForcePlateCount(self.client, ctypes.byref(plate_count))
        self._check(frame.result, "Read frame number")
        self._check(rate.result, "Read Nexus frame rate")
        self._check(plate_count.result, "Discover Nexus force plates")
        if not math.isfinite(rate.rate) or rate.rate <= 0:
            raise FeedbackError("Nexus returned an invalid camera frame rate.")
        # A system change can reorder four channels without changing the count.
        self._discover_force_plate_ids(plate_count.count)
        if not self.mapping_ready:
            return frame.frame, rate.rate, {}

        vectors = {}
        for index, plate_id in enumerate(self.force_plate_ids):
            subsamples = _COutputCount()
            self.library.Client_GetForcePlateSubsamples(self.client, index, ctypes.byref(subsamples))
            if subsamples.result != DATASTREAM_SUCCESS:
                # Nexus can publish a frame before device subsample metadata is ready.
                # Keep the connection alive and let the next frame refresh this plate.
                vectors[str(plate_id)] = []
                continue
            values = []
            for subsample in range(subsamples.count):
                force = _COutputForceVector()
                self.library.Client_GetGlobalForceVectorForSubsample(
                    self.client, index, subsample, ctypes.byref(force)
                )
                if force.result != DATASTREAM_SUCCESS:
                    values = []
                    break
                values.append(list(force.vector))
            vectors[str(plate_id)] = values
        return frame.frame, rate.rate, vectors

    def close(self):
        if self.client:
            try:
                if self.library.Client_IsConnected(self.client):
                    self.library.Client_Disconnect(self.client)
            finally:
                self.library.Client_Destroy(self.client)
                self.client = None
        if self.dll_directory:
            self.dll_directory.close()
            self.dll_directory = None


def stream_forces(host, device_to_plate=None):
    """Keep the native DataStream client alive and emit every available plate."""
    while True:
        client = None
        try:
            client = ViconNativeClient(host, device_to_plate)
            print(json.dumps({"kind": "status", "connected": True, "host": host,
                              **client.mapping_status()}), flush=True)
            while True:
                frame, rate, vectors = client.next_frame()
                print(json.dumps({"kind": "frame", "frame": frame, "rate": rate, "vectors": vectors,
                                  **client.mapping_status()}), flush=True)
        except Exception as exc:
            print(json.dumps({
                "kind": "status", "connected": False, "host": host,
                "error": str(exc) or type(exc).__name__,
            }), flush=True)
        finally:
            if client:
                client.close()
        time.sleep(1.5)


class ForceStream:
    """One persistent DataStream feed, shared by the live display and trial capture."""

    def __init__(self, host=DEFAULT_DATASTREAM_HOST):
        self.lock = Lock()
        self.changed = Condition(self.lock)
        self.host = ""
        self.process = None
        self.thread = None
        self.generation = 0
        self.connected = False
        self.error = ""
        self.last_frame = None
        self.last_received = None
        self.frame_rate = None
        self.force_rate = None
        self.vectors = {}
        self.plates = []
        self.plate_count = 0
        self.folder = None
        self.first_static = False
        self.device_to_plate = {}
        self.mapping_version = ""
        self.mapping_ready = False
        self.mapping_source = ""
        self.mapping_error = "Waiting for Nexus force-plate mapping."
        self.plate_mapping = {}
        self.capture = None
        self.configure(host)

    def configure(self, host, folder=None):
        host = str(host or DEFAULT_DATASTREAM_HOST).strip()
        if not host or len(host) > 255 or any(char in host for char in "\r\n\0"):
            raise ValueError("Enter the Nexus DataStream host and port, for example localhost:801.")
        device_to_plate, positions = capture_plate_metadata(folder, first_static=True)
        mapping_version = nexus_plate_mapping_version(device_to_plate)
        with self.lock:
            if self.capture:
                raise ValueError("Stop the current Nexus trial before changing the DataStream host.")
            self.folder = folder
            self.first_static = bool(device_to_plate and not positions)
            if (self.host == host and self.device_to_plate == device_to_plate
                    and self.process and self.process.poll() is None):
                return self._status_locked()
            previous_process, previous_thread = self.process, self.thread
            self.generation += 1
            generation = self.generation
            self.process = None
            self.thread = None
            self.host = host
            self.connected = False
            self.error = ""
            self.last_frame = None
            self.last_received = None
            self.frame_rate = None
            self.force_rate = None
            self.vectors = {}
            self.plates = []
            self.plate_count = 0
            self.device_to_plate = device_to_plate
            self.mapping_version = mapping_version
            self.mapping_ready = False
            self.mapping_source = ""
            self.mapping_error = "Waiting for Nexus force-plate device names."
            self.plate_mapping = {}
            self.changed.notify_all()
        if previous_process and previous_process.poll() is None:
            previous_process.terminate()
            try:
                previous_process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                previous_process.kill()
        if previous_thread:
            previous_thread.join(timeout=2)
        try:
            process = subprocess.Popen(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--force-stream", host,
                 json.dumps(device_to_plate)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            with self.changed:
                self.error = f"Could not start the Vicon DataStream worker: {exc}"
                self.changed.notify_all()
            return self.status()
        with self.changed:
            self.process = process
            self.thread = Thread(target=self._read, args=(process, generation), daemon=True)
            self.thread.start()
            self.changed.notify_all()
        return self.status()

    def _read(self, process, generation):
        try:
            for line in process.stdout:
                payload = json.loads(line)
                if payload.get("kind") == "status":
                    with self.changed:
                        if generation != self.generation:
                            return
                        self.connected = bool(payload.get("connected"))
                        self.error = payload.get("error", "")
                        if self.capture:
                            self.capture["error"] = "Nexus reconnected during capture. Check the mapping and retry."
                        self.last_received = None
                        self.plates = []
                        self.vectors = {}
                        self._set_mapping_locked(payload)
                        self.changed.notify_all()
                    continue
                if payload.get("kind") == "frame":
                    self._accept_frame(payload, generation)
        except Exception as exc:
            with self.changed:
                if generation == self.generation:
                    self.connected = False
                    self.error = f"Could not read the Vicon DataStream worker: {exc}"
                    self.changed.notify_all()
        finally:
            if process.stdout:
                process.stdout.close()
            with self.changed:
                if generation == self.generation and process.poll() is not None:
                    self.connected = False
                    if not self.error:
                        self.error = "The Vicon DataStream worker stopped."
                    self.changed.notify_all()

    def _accept_frame(self, payload, generation):
        frame = int(payload["frame"])
        rate = float(payload["rate"])
        vectors = payload["vectors"]
        summaries = []
        counts = set()
        for raw_plate, samples in vectors.items():
            plate = int(raw_plate)
            counts.add(len(samples))
            if samples:
                mean = [sum(float(sample[axis]) for sample in samples) / len(samples) for axis in range(3)]
                summaries.append({"id": plate, "fx": mean[0], "fy": mean[1], "fz": mean[2]})
        with self.changed:
            if generation != self.generation:
                return
            self._set_mapping_locked(payload)
            if self.capture and self.mapping_ready:
                self._record_locked(frame, rate, vectors)
            self.connected = True
            self.error = ""
            self.last_frame = frame
            self.last_received = time.monotonic()
            self.frame_rate = rate
            self.force_rate = rate * next(iter(counts)) if len(counts) == 1 and counts and next(iter(counts)) else None
            self.vectors = vectors
            self.plate_count = len(vectors)
            self.plates = sorted(summaries, key=lambda item: item["id"])
            self.changed.notify_all()

    def _set_mapping_locked(self, payload):
        expected = {str(index): plate for index, plate in enumerate(LAB_STREAM_ORDER, 1)}
        self.mapping_ready = bool(payload.get("mappingReady")) and payload.get("plateMapping") == expected
        self.mapping_source = str(payload.get("mappingSource") or "")
        self.mapping_error = str(payload.get("mappingError") or "")
        self.plate_mapping = expected if self.mapping_ready else {}
        if not self.mapping_ready and not self.mapping_error:
            self.mapping_error = "The live channel labels differ from the locked FP3, FP2, FP1, FP4 order."
        if self.capture and not self.mapping_ready:
            self.capture["error"] = self.mapping_error

    def _record_locked(self, frame, rate, vectors):
        capture = self.capture
        if capture["error"]:
            return
        skipped = 0
        if capture["previous_frame"] is not None and frame != capture["previous_frame"] + 1:
            previous = capture["previous_frame"]
            if frame <= previous:
                capture["error"] = f"DataStream returned out-of-order frame {frame} after {previous}."
                return
            if not capture["cut"]:
                capture["error"] = f"DataStream dropped {frame - previous - 1} frame(s) during the rep (frame gap {previous} to {frame})."
                return
            skipped = (frame - previous - 1) * capture["subsamples"]
        capture["previous_frame"] = frame
        selected = {str(plate) for plate in capture["plates"]}
        if not selected <= vectors.keys():
            missing = ", ".join(sorted(selected - vectors.keys()))
            capture["error"] = f"Selected force plate(s) {missing} disappeared from the active Nexus system."
            return
        lengths = {len(vectors[plate]) for plate in selected}
        if len(lengths) != 1 or 0 in lengths:
            capture["error"] = "Selected plates must stream synchronised force samples at the same rate."
            return
        hz = rate * next(iter(lengths))
        if not math.isfinite(hz) or hz < 200:
            capture["error"] = f"Force feed is {hz:g} Hz. Check Nexus device streaming and subsamples."
            return
        if next(iter(lengths)) != capture["subsamples"] or not math.isclose(hz, capture["hz"]):
            capture["error"] = "The force sampling rate changed during the rep."
            return
        if any(not math.isfinite(float(number)) for plate in selected for sample in vectors[plate] for number in sample):
            capture["error"] = "DataStream returned invalid force samples."
            return
        if len(next(iter(capture["samples"].values()))) + skipped + capture["subsamples"] > MAX_FORCE_SECONDS * hz:
            capture["error"] = "Force feedback has a 120 s limit per rep."
            return
        for plate in capture["plates"]:
            # Keep missing time explicit on both channels. Never splice a plant across a gap.
            if skipped:
                capture["samples"][plate].extend([None] * skipped)
            # Vicon reports force on the plate; feedback uses force on the athlete.
            capture["samples"][plate].extend(tuple(-float(value) for value in sample) for sample in vectors[str(plate)])

    def _status_locked(self):
        fresh = self.last_received is not None and time.monotonic() - self.last_received <= 2
        state = "mapping-error" if self.connected and fresh and not self.mapping_ready else (
            "streaming" if self.connected and fresh and self.plates else
            "no-force-data" if self.connected and fresh and self.plate_count else
            "waiting" if self.connected else "error" if self.error else "connecting"
        )
        age_ms = round((time.monotonic() - self.last_received) * 1000) if self.last_received is not None else None
        return {
            "state": state, "connected": self.connected and fresh, "host": self.host,
            "error": self.error, "frame": self.last_frame, "frameRate": self.frame_rate,
            "forceRate": self.force_rate, "ageMs": age_ms,
            "mappingReady": self.mapping_ready, "mappingSource": self.mapping_source,
            "mappingError": self.mapping_error, "mappingVersion": self.mapping_version,
            "plateCount": self.plate_count if fresh else 0,
            "plateIds": sorted(item["id"] for item in self.plates) if fresh and self.mapping_ready else [],
            "plateMapping": self.plate_mapping,
            "plates": list(self.plates) if fresh and self.mapping_ready else [],
        }

    def status(self):
        # Recheck the latest session file on browser polls, outside the frame lock.
        with self.lock:
            folder = self.folder
            host = self.host
            missing_system = not self.device_to_plate
            collecting = self.capture is not None
            collecting_first = collecting and self.first_static
        # Nexus may write a partial file during a capture. Stop validates the final
        # static file after the device data and system file have finished saving.
        saved = lab_plate_metadata(folder)[0] if folder else {}
        if not saved and new_nexus_session(folder):
            if missing_system and not collecting:
                return self.configure(host, folder)
            with self.lock:
                return dict(self._status_locked(), firstStatic=True, mappingSource="Live channels · first static only")
        if collecting_first and not saved:
            with self.lock:
                return dict(self._status_locked(), firstStatic=True, mappingSource="Live channels · first static only")
        if saved and missing_system:
            # A new session may receive its first system file after startup.
            return self.configure(host, folder)
        if folder and not saved:
            with self.lock:
                if folder == self.folder:
                    error = "Session system file missing or changed. Check the plate serials and positions in Nexus setup."
                    if self.capture:
                        self.capture["error"] = error
                    return dict(self._status_locked(), state="mapping-error", mappingReady=False,
                                mappingError=error, mappingSource="", plateMapping={}, plates=[], plateIds=[])
        with self.lock:
            return self._status_locked()

    def wait_ready(self, plates, timeout=5):
        required = {int(plate) for plate in plates}
        deadline = time.monotonic() + timeout
        with self.changed:
            while True:
                status = self._status_locked()
                if status["state"] == "mapping-error":
                    raise FeedbackError(status["mappingError"] or
                                        "Nexus force-plate labels could not be matched to the active System.")
                available = {item["id"] for item in self.plates}
                sample_counts = {len(self.vectors.get(str(plate), [])) for plate in required}
                if status["state"] == "streaming" and required <= available and len(sample_counts) == 1 and 0 not in sample_counts:
                    hz = self.frame_rate * next(iter(sample_counts))
                    if not math.isfinite(hz) or hz < 200:
                        raise FeedbackError(f"Force feed is {hz:g} Hz. Check Nexus device streaming and subsamples.")
                    return hz
                if status["state"] == "streaming" and not required <= available:
                    reported = ", ".join(str(plate) for plate in sorted(available)) or "none"
                    raise FeedbackError(f"Selected Nexus force plate is unavailable. DataStream reports plate(s) {reported}.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if status["state"] == "no-force-data":
                        detail = "Nexus is sending live frames but no force plate subsamples. Check the force plate devices are active in Nexus and Device Data is enabled."
                    else:
                        detail = status["error"] or "No live force frames from Nexus. Check Nexus is in Live mode and Device Data is enabled."
                    raise FeedbackError(detail)
                self.changed.wait(min(remaining, 0.5))

    def begin_capture(self, plates, *, cut=False):
        with self.changed:
            status = self._status_locked()
            if not self.mapping_ready:
                raise FeedbackError(self.mapping_error or
                                    "Nexus force-plate labels could not be matched to the active System.")
            if status["state"] != "streaming":
                if status["state"] == "no-force-data":
                    raise FeedbackError("Nexus is live but the force plate devices are not sending subsamples. Check their status in Nexus.")
                raise FeedbackError(status["error"] or "The live Nexus force stream stopped before the trial started.")
            required = {int(plate) for plate in plates}
            available = {item["id"] for item in self.plates}
            if not required <= available:
                raise FeedbackError("A selected force plate is not present in the active Nexus System.")
            counts = {len(self.vectors.get(str(plate), [])) for plate in required}
            if len(counts) != 1 or 0 in counts:
                raise FeedbackError("Selected plates must stream synchronised force samples at the same rate.")
            hz = self.frame_rate * next(iter(counts))
            if not math.isfinite(hz) or hz < 200:
                raise FeedbackError(f"Force feed is {hz:g} Hz. Check Nexus device streaming and subsamples.")
            self.capture = {
                "plates": required, "samples": {plate: [] for plate in required}, "hz": hz,
                "previous_frame": None, "error": "", "subsamples": next(iter(counts)), "cut": cut,
            }
            return hz

    def end_capture(self, post_roll=0.0):
        # Leave the collector attached briefly after the Nexus stop trigger. The
        # Vicon DataStream pull loop can still be processing the final frames,
        # including the cut's toe-off, when the operator presses Stop.
        if post_roll:
            time.sleep(max(0.0, min(float(post_roll), 2.0)))
        with self.changed:
            capture = self.capture
            self.capture = None
            self.changed.notify_all()
            if not capture:
                return {}, None, "No force trial was being collected."
            return capture["samples"], capture["hz"], capture["error"]

    def close(self):
        with self.lock:
            process, thread = self.process, self.thread
            self.generation += 1
            self.process = None
            self.thread = None
            self.changed.notify_all()
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
        if thread:
            thread.join(timeout=2)


def nexus_session_folder(path):
    if isinstance(path, str):
        folder = Path(path.strip())
        if folder.is_absolute() and folder.is_dir():
            return folder
    raise ValueError("Choose the exact session folder open in Nexus in Nexus setup.")


def trial_files(folder, trial):
    trial = trial.lower()
    return [file for file in folder.iterdir()
            if file.suffix.lower() in TRIAL_EXTENSIONS
            and (file.stem.lower() == trial or file.name.lower() == f"{trial}.trial.enf")
            and file.is_file()]


def capture_signature(folder, name, extensions):
    """Return the sizes and write times of all required Nexus files, if present."""
    signature = []
    for extension in extensions:
        try:
            file = (folder / (name + extension)).stat()
        except FileNotFoundError:
            return None
        if not S_ISREG(file.st_mode) or file.st_size == 0:
            return None
        signature.append((file.st_size, file.st_mtime_ns))
    return signature


def static_file_status(folder):
    candidates = []
    for path in folder.iterdir():
        if (path.is_file() and path.suffix.lower() == ".x1d"
                and re.fullmatch(r"static01(?:_retry\d+)?", path.stem, re.IGNORECASE)):
            signature = capture_signature(folder, path.stem, DEVICE_CAPTURE)
            if signature:
                candidates.append((path.stat().st_mtime_ns, path.stem, signature))
    if not candidates:
        return {"staticId": None, "staticOptical": False}
    _, trial_name, device_file = max(candidates)
    size, modified = device_file[0]
    return {"staticId": f"{size}:{modified}", "staticOptical": bool(
        capture_signature(folder, trial_name, OPTICAL_CAPTURE)), "staticTrialName": trial_name}


def find_capture(folder, name, timeout=20, *, extensions=OPTICAL_CAPTURE):
    """Wait for all requested Nexus files to appear and finish changing."""
    deadline = time.monotonic() + timeout
    previous = None
    while time.monotonic() < deadline:
        signature = capture_signature(folder, name, extensions)
        if signature is not None and signature == previous:
            return True
        previous = signature
        time.sleep(0.25)
    return False


def hop_uncertainty_options(config):
    profile = config.get("hopForceProfile", "unknown")
    source = config.get("hopSource", "unknown")
    if profile not in {"unknown", "bms600900", "custom"} or source not in {"unknown", "analog", "digital"}:
        raise ValueError("Check the hop force plate and acquisition settings.")

    def optional_number(key, low, high):
        raw = config.get(key)
        if raw in (None, ""):
            return None
        value = float(raw)
        if not low <= value <= high:
            raise ValueError(f"Check the hop uncertainty inputs. Expected a value from {low:g} to {high:g}.")
        return value

    scale, cross = None, None
    if profile == "bms600900":
        scale, cross = 0.005, 0.002
    if profile == "custom":
        scale_percent = optional_number("hopForceAccuracy", 0, 100)
        cross_percent = optional_number("hopCrosstalk", 0, 100)
        scale = scale_percent / 100 if scale_percent is not None else None
        cross = cross_percent / 100 if cross_percent is not None else None

    adc = {}
    if source == "analog":
        for axis, key in (("adc_x", "hopForwardNV"), ("adc_z", "hopVerticalNV")):
            newtons_per_volt = optional_number(key, 0.001, 1_000_000)
            if newtons_per_volt is not None:
                # Vicon Lock Lab's published 10 mV figure is one sensitivity allowance.
                adc[axis] = 0.010 * newtons_per_volt
    return dict(scale=scale, cross=cross, source=source,
                native_hz=optional_number("hopNativeHz", 10, 192_000), **adc)


def force_options(task, config):
    if task not in TASKS:
        return {}
    threshold = float(config.get("threshold", 20))
    heading = 0.0
    if task == "fwdhop":
        heading = float(config.get("hopHeading", -90))
    elif task in COD_TASKS:
        heading = float(config.get("codHeading", 45))
    elif task in CUT_TASKS:
        heading = float(config.get("cutHeading", 90))
    mass = float(config["mass"]) if task == "fwdhop" and config.get("mass") else None
    if not 5 <= threshold <= 100 or not math.isfinite(heading):
        raise ValueError("Check the heading and 5–100 N contact threshold in Nexus setup.")
    if mass is not None and not 15 <= mass <= 300:
        raise ValueError("Enter a body mass between 15 and 300 kg, or leave it blank.")
    options = dict(plate=TASK_PLATE, landing=TASK_PLATE, threshold=threshold, heading=heading, mass=mass)
    if task in COD_TASKS:
        options["candidatePlates"] = [3, 4]
    if task == "fwdhop":
        # Takeoff and landing plates are detected from the synchronized traces.
        options["plate"] = None
        options["landing"] = None
        options["uncertainty"] = hop_uncertainty_options(config)
    elif task == "jumpcut90":
        # Use the loaded quiet-standing plate as the jump-cut plate.
        options["plate"] = None
    return options


def read_open_trial(folder, trial, cut_settings=None):
    """The SDK reads the operator's current trial without switching Nexus modes."""
    if not trial or not lab_plate_metadata(folder, trial)[0] or not lab_plate_metadata(folder)[0]:
        return None
    files = (*DEVICE_CAPTURE, ".system")
    signature = capture_signature(folder, trial, files)
    if not signature:
        return None
    root = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Vicon"
    python = root / "Nexus2.20" / "Python" / "python.exe"
    if not python.is_file():
        return None
    try:
        args = [str(python), "-B", str(ROOT / "read_nexus_static.py"), str(folder), trial,
                json.dumps(LAB_POSITIONS)]
        if cut_settings:
            args.append(json.dumps(cut_settings))
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=8, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        measurement = json.loads(result.stdout.strip().splitlines()[-1])
        if (not measurement or not 200 <= measurement["hz"] <= 10000
                or capture_signature(folder, trial, files) != signature or not lab_plate_metadata(folder, trial)[0]
                or not lab_plate_metadata(folder)[0]):
            return None
        if cut_settings:
            return measurement
        if not 15 <= measurement["mass"] <= 300 or not 0 <= measurement["massWindowStart"] <= 120:
            return None
        return measurement
    except (OSError, subprocess.SubprocessError, TypeError, KeyError, ValueError, IndexError):
        return None


def recover_open_static(folder, static):
    """Recover an existing static only from the matching trial open in Nexus."""
    trial = static.get("staticTrialName")
    measurement = read_open_trial(folder, trial)
    if not measurement or static_file_status(folder) != static:
        return None
    return dict(trial=trial, repTrial=STATIC_TRIAL, saved=True, id=uuid4().hex,
                mappingVersion=nexus_plate_mapping_version(LAB_SYSTEM_PLATES),
                values=dict(mass=measurement["mass"], massWindowSeconds=STATIC_MASS_WINDOW,
                            massWindowStart=measurement["massWindowStart"]),
                hz=measurement["hz"], recovered=True, warning="", **static)


def recover_open_cut(folder, config, static):
    """Recover feedback only when the matching saved cut is open in Nexus."""
    root = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Vicon"
    python = root / "Nexus2.20" / "Python" / "python.exe"
    if not python.is_file():
        return None
    try:
        options = force_options("anticipatedCODR", config)
        result = subprocess.run(
            [str(python), "-B", str(ROOT / "read_nexus_static.py"), str(folder), "--current",
             json.dumps(LAB_POSITIONS), json.dumps(options)],
            capture_output=True, text=True, timeout=8, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        recording = json.loads(result.stdout.strip().splitlines()[-1])
        if not recording or not 200 <= recording["hz"] <= 10000:
            return None
        trial = recording["trial"]
        match = re.fullmatch(r"(anticipatedCODR|unanticipatedCOD)_([0-9]{2,4})(?:_retry[0-9]+)?", trial)
        files = (*DEVICE_CAPTURE, *OPTICAL_CAPTURE, ".system")
        signature = capture_signature(folder, trial, files) if match else None
        if (not signature or static_file_status(folder) != static
                or not lab_plate_metadata(folder, trial)[0] or not lab_plate_metadata(folder)[0]):
            return None
        task = "unanticipatedCODR" if match.group(1) == "unanticipatedCOD" else match.group(1)
        rep_trial = f"{task}_{match.group(2)}"
        return dict(trial=trial, repTrial=rep_trial, retryAttempt=None,
                    values=recording["values"], warning="", saved=True, hz=recording["hz"],
                    id=uuid4().hex, mappingVersion=nexus_plate_mapping_version(LAB_SYSTEM_PLATES),
                    triggerAddress="", cutDirection=None, recovered=True)
    except (OSError, subprocess.SubprocessError, TypeError, KeyError, ValueError, IndexError):
        return None


def recover_latest_saved_cut(folder):
    """Offer the newest saved cut for direct Nexus Review recovery after a session restart."""
    candidates = []
    try:
        for path in Path(folder).iterdir():
            match = re.fullmatch(
                r"(anticipatedCODR|unanticipatedCOD[LR]?)_([0-9]{2,4})(?:_retry[0-9]+)?\.x2d",
                path.name, re.IGNORECASE,
            )
            if (not match or not path.is_file()
                    or not capture_signature(folder, path.stem, (*DEVICE_CAPTURE, ".system"))
                    or not lab_plate_metadata(folder, path.stem)[0]):
                continue
            candidates.append((path.stat().st_mtime_ns, path.stem, match))
    except OSError:
        return None
    if not candidates:
        return None
    _, trial, match = max(candidates, key=lambda item: item[0])
    task = "unanticipatedCODR" if match.group(1).lower().startswith("unanticipated") else "anticipatedCODR"
    rep_trial = f"{task}_{match.group(2)}"
    return dict(
        trial=trial, repTrial=rep_trial, retryAttempt=None, values={},
        warning=f"Saved Nexus data found for {trial}. Open it in Nexus Review and choose Read saved cut from Nexus.",
        saved=True, hz=None, id=uuid4().hex,
        mappingVersion=nexus_plate_mapping_version(LAB_SYSTEM_PLATES),
        triggerAddress="", cutDirection=match.group(1)[-1].upper() if task == "unanticipatedCODR"
        and match.group(1)[-1].upper() in {"L", "R"} else None,
        recovered=True,
    )


class NexusSession:
    def __init__(self):
        self.lock = Lock()
        self.active = None
        self.last_result = None
        self.recovered_static = None
        self.force_stream = ForceStream()
        self.session_path = ""

    def status(self, session_path=""):
        with self.lock:
            active = self.active
            static = {"staticId": None, "staticOptical": False}
            session_path = session_path or self.session_path
            if session_path and (not active or active["trial"] != STATIC_TRIAL):
                try:
                    static = static_file_status(nexus_session_folder(session_path))
                except (ValueError, OSError):
                    pass
            return {"firstStaticSupported": True, "finalCutContact": True, "plateLock": PLATE_MAPPING_ALGORITHM,
                    "active": active["trial"] if active else None,
                    "recoveredStatic": self.recovered_static if session_path == self.session_path else None,
                    "activeRepTrial": active["repTrial"] if active else None,
                    "last": self.last_result,
                    "stream": self.force_stream.status(), "sessionFolder": self.session_path, **static}

    def configure(self, data):
        with self.lock:
            if self.active:
                raise ValueError("Stop the current Nexus trial before changing the DataStream host.")
            requested_folder = str(data.get("folder") or "").strip()
            if data.get("clearFolder") is True:
                folder = None
            elif requested_folder:
                folder = nexus_session_folder(requested_folder)
            else:
                # Initial page syncs can arrive before browser storage has loaded
                # the selected folder. Keep the active mapping unless the operator
                # explicitly clears it or starts a new participant session.
                folder = nexus_session_folder(self.session_path) if self.session_path else None
            static = static_file_status(folder) if folder else {}
            stream = self.force_stream.configure(data.get("host"), folder)
            if str(folder or "") != self.session_path:
                self.last_result = None
                self.recovered_static = None
            self.session_path = str(folder) if folder else ""
            prior = self.last_result or {}
            current_mass = prior.get("staticId") == static.get("staticId") and prior.get("values", {}).get("mass")
            if (folder and static.get("staticId") and not current_mass
                    and (self.recovered_static or {}).get("staticId") != static["staticId"]):
                self.recovered_static = recover_open_static(folder, static)
                if self.recovered_static and prior.get("staticId") == static["staticId"]:
                    self.last_result = None
            if folder and static.get("staticId") and not self.last_result:
                self.last_result = recover_open_cut(folder, data, static)
            if folder and static.get("staticId") and not self.last_result:
                self.last_result = recover_latest_saved_cut(folder)
            return {"stream": stream, "folder": self.session_path, **static}

    def review_cut(self, data):
        with self.lock:
            if self.active:
                raise ValueError("Finish the active capture before reading a saved cut.")
            config = data["config"]
            folder = nexus_session_folder(config["folder"])
            trial = data["trial"]
            if (str(folder) != self.session_path or not data.get("staticId")
                    or static_file_status(folder)["staticId"] != data["staticId"]):
                raise ValueError("Select the original Nexus session for this rep.")
            if not re.fullmatch(r"(?:anticipatedCODR|unanticipatedCOD[LR]?)_\d{2,4}(?:_retry\d+)?", trial):
                raise ValueError("Select an anticipated or unanticipated cut.")
            options = force_options("unanticipatedCODR" if trial.startswith("un") else "anticipatedCODR", config)
            result = read_open_trial(folder, trial, options)
            if not result or static_file_status(folder)["staticId"] != data["staticId"]:
                raise ValueError(f"Open {trial} in Nexus Review for this session. Check the FP3 and FP4 force channels and plate mapping.")
            match = re.fullmatch(r"(anticipatedCODR|unanticipatedCOD)([LR]?)_(\d{2,4})(?:_retry\d+)?", trial)
            task = "unanticipatedCODR" if match.group(1) == "unanticipatedCOD" else match.group(1)
            recovered = dict(
                trial=trial, repTrial=f"{task}_{match.group(3)}", saved=True,
                values=result["values"], hz=result["hz"], id=uuid4().hex,
                mappingVersion=nexus_plate_mapping_version(LAB_SYSTEM_PLATES),
                recovered=True, warning="", cutDirection=match.group(2) or None,
            )
            if self.last_result and self.last_result["trial"] == trial:
                self.last_result.update(recovered)
            else:
                self.last_result = recovered
            return recovered

    def start(self, data):
        with self.lock:
            if self.active:
                raise ValueError("Stop the current Nexus trial first.")
            task, rep = data["task"], data.get("rep")
            is_static = task == STATIC_TRIAL
            valid_rep = type(rep) is int and 1 <= rep <= (9999 if task == "unanticipatedCODR" else 4)
            if not is_static and (task not in TASKS or not valid_rep):
                raise ValueError("Choose a rep 01–04, or an unanticipated cut attempt 01–9999.")
            rep_trial = STATIC_TRIAL if is_static else f"{task}_{rep:02d}"
            # The final left/right side is not known until the unanticipated
            # movement is complete. Keep the Nexus capture name neutral instead
            # of saving an unconfirmed R suffix.
            nexus_base = (f"unanticipatedCOD_{rep:02d}" if task == "unanticipatedCODR" else rep_trial)
            retry = data.get("retry") is True
            trial = nexus_base
            retry_attempt = None
            if is_static:
                rep = None
            config = data["config"]
            folder = nexus_session_folder(config["folder"])
            static = static_file_status(folder)
            if is_static and static["staticId"] and not retry:
                return {"trial": STATIC_TRIAL, "saved": True, **static}
            if not is_static and not static["staticId"]:
                raise ValueError("Record and save static01 in this Nexus session before starting a task.")
            if retry:
                if is_static and not static["staticId"]:
                    raise ValueError("Save static01 in Nexus before repeating its body-mass measurement.")
                retry_attempt = 1
                trial = f"{nexus_base}_retry{retry_attempt:02d}"
                while trial_files(folder, trial):
                    retry_attempt += 1
                    trial = f"{nexus_base}_retry{retry_attempt:02d}"
            elif trial_files(folder, trial):
                if is_static:
                    raise ValueError("Incomplete static01 files already exist. Check that the trial has finished saving in Nexus. "
                                     "If the capture is incomplete, rename it in Nexus before retrying.")
                raise ValueError(f"{trial} already exists in the Nexus session folder. Select an unused rep.")
            device_to_plate, positions = capture_plate_metadata(folder, first_static=is_static and not retry)
            first_static = bool(is_static and device_to_plate and not positions)
            mapping_version = nexus_plate_mapping_version(device_to_plate)
            if not mapping_version:
                raise FeedbackError(
                    "Nexus force-plate mapping is missing or differs from the lab calibration. "
                    "Check the selected session’s latest .system file, platform serials and plate positions."
                )
            if not is_static:
                if not lab_plate_metadata(folder, static["staticTrialName"])[0]:
                    raise FeedbackError("The saved static trial has a different force plate setup. Verify it in Nexus.")
                if task not in COD_TASKS:
                    if (config.get("massMappingVersion") != mapping_version
                            or config.get("massStaticId") != static["staticId"]):
                        raise ValueError(
                            "The saved body mass does not match the current Nexus force-plate mapping and static file. "
                            "Repeat static01 with one foot on FP3 and one on FP4, stand still for at least 1 second, "
                            "then stop the static trial."
                        )
                    try:
                        mass = float(config.get("mass"))
                    except (TypeError, ValueError):
                        mass = None
                    if mass is None or not 15 <= mass <= 300:
                        raise ValueError("Repeat static01 to capture a valid combined FP3 + FP4 body mass before starting tasks.")
            address = str(ipaddress.IPv4Address(config.get("address") or "127.0.0.1"))
            port = int(config.get("port") or 30)
            if not 1 <= port <= 65535:
                raise ValueError("Enter a UDP port between 1 and 65535.")
            addresses, route_note = resolve_trigger_addresses(address, port)
            route_note = route_note or (
                f"Sending the Nexus trigger by UDP broadcast and directly to {', '.join(addresses)}."
            )
            options = force_options(task, config)
            if task in {"fwdhop", "jumpcut90"}:
                options["platePositions"] = positions
            hz = None
            force_warning = ""
            self.force_stream.configure(config.get("host") or DEFAULT_DATASTREAM_HOST, folder)
            if is_static or task in COD_TASKS:
                self.force_stream.wait_ready({3, 4})
                hz = self.force_stream.begin_capture({3, 4}, cut=task in COD_TASKS)
            else:
                plates = ({1, 2, 3, 4} if task in {"fwdhop", "jumpcut90"} else
                          {options["plate"], options["landing"]})
                self.force_stream.wait_ready(plates)
                hz = self.force_stream.begin_capture(plates)
            if not capture_plate_metadata(folder, first_static=first_static)[0]:
                self.force_stream.end_capture()
                raise FeedbackError("The session plate setup changed while connecting. Check Nexus setup.")
            try:
                send_trigger("Start", trial, addresses, port, rep)
            except OSError:
                if hz is not None:
                    self.force_stream.end_capture()
                raise
            self.active = dict(trial=trial, repTrial=rep_trial, retryAttempt=retry_attempt,
                               task=task, rep=rep, folder=folder,
                               options=options, force_capture=hz is not None, force_warning=force_warning,
                               firstStatic=first_static, mappingVersion=mapping_version,
                               address=addresses, port=port, id=uuid4().hex)
            return {"trial": trial, "repTrial": rep_trial, "retryAttempt": retry_attempt,
                    "hz": hz, "triggerAddress": ", ".join(addresses), "routeNote": route_note}

    def stop(self, data=None):
        with self.lock:
            active = self.active
            if not active:
                return self.last_result
            cut_direction = (data or {}).get("cutDirection")
            if active["task"] == "unanticipatedCODR" and cut_direction not in {"L", "R"}:
                raise ValueError("Choose L or R for this unanticipated cut before stopping the Nexus capture.")
            if active["task"] != "unanticipatedCODR" and cut_direction is not None:
                raise ValueError("A cut direction can only be selected for an unanticipated cut.")
            trial, task = active["trial"], active["task"]
            send_trigger("Stop", trial, active["address"], active["port"], active["rep"])
            is_static = active["repTrial"] == STATIC_TRIAL
            values, warning = {}, active["force_warning"]
            hz = None
            if active["force_capture"]:
                try:
                    samples, hz, capture_error = self.force_stream.end_capture(
                        CUT_CAPTURE_POSTROLL if task in COD_TASKS else 0.0
                    )
                    if capture_error:
                        raise FeedbackError(capture_error)
                    if not is_static and not lab_plate_metadata(active["folder"])[0]:
                        raise FeedbackError("The Nexus system file changed during capture. Verify the mapping and retry.")
                    if is_static:
                        values["mass"], values["massWindowStart"] = static_measurement(samples[3], samples[4], hz)
                        values["massWindowSeconds"] = STATIC_MASS_WINDOW
                    else:
                        values = feedback(task, samples, hz, active["options"])
                except FeedbackError as exc:
                    warning = str(exc)
            static = {}
            try:
                extensions = DEVICE_CAPTURE if is_static else OPTICAL_CAPTURE
                if is_static:
                    extensions = (*DEVICE_CAPTURE, ".system")
                saved = find_capture(active["folder"], trial, extensions=extensions)
                if is_static:
                    static = static_file_status(active["folder"])
                    if (not saved or not lab_plate_metadata(active["folder"], trial)[0]
                            or not lab_plate_metadata(active["folder"])[0]):
                        values = {}
                        warning = (
                            f"Body mass withheld. Check {trial}.system for the calibrated plate serials "
                            "and positions in Nexus setup."
                        )
                    saved = bool(static.get("staticId") and
                                 static.get("staticTrialName", "").lower() == trial.lower())
            except OSError as exc:
                saved = False
                warning = f"{warning} Session folder check failed ({exc}).".strip()
            if is_static and not saved:
                values = {}
                warning = (
                    f"No saved static01 device file (.x1d) was found in {active['folder']}. "
                    "Check the active Nexus session and the Device Data setting."
                )
            elif not saved and not warning:
                warning = (
                    f"No matching .x2d capture was found in {active['folder']}. Confirm this is the exact "
                    "participant or pilot session folder open in Nexus, and that Optical Camera Data is selected."
                )
            if is_static:
                self.recovered_static = None
            self.last_result = dict(trial=trial, repTrial=active["repTrial"],
                                    retryAttempt=active["retryAttempt"],
                                    values=values, warning=warning, saved=saved,
                                    hz=hz, id=active["id"], mappingVersion=active["mappingVersion"],
                                    triggerAddress=", ".join(active["address"]),
                                    cutDirection=cut_direction, **static)
            self.active = None
            return self.last_result

    def close(self):
        self.force_stream.close()


class RequestHandler(BaseHTTPRequestHandler):
    def write_response(self, status, payload, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(payload)

    def write_json(self, status, data):
        self.write_response(status, json.dumps(data).encode(), "application/json; charset=utf-8")

    def local_request(self):
        allowed = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        return host in allowed and (not origin or origin == f"http://{host}")

    def do_GET(self):
        if not self.local_request():
            return self.write_json(HTTPStatus.FORBIDDEN, {"error": "Open the local app address."})
        path = urlsplit(self.path).path
        if path == "/":
            return self.write_response(HTTPStatus.OK, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/status":
            return self.write_json(HTTPStatus.OK, self.server.session.status())
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if not self.local_request() or self.headers.get_content_type() != "application/json":
            return self.write_json(HTTPStatus.FORBIDDEN, {"error": "Use the local app window."})
        try:
            path = urlsplit(self.path).path
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 8192:
                raise ValueError("Invalid request length.")
            data = json.loads(self.rfile.read(length))
            if path == "/api/configure":
                result = self.server.session.configure(data)
            elif path == "/api/status":
                result = self.server.session.status(data.get("folder", ""))
            elif path == "/api/pick-folder":
                result = {"folder": choose_nexus_session_folder(data.get("current", ""))}
            elif path == "/api/start":
                result = self.server.session.start(data)
            elif path == "/api/stop":
                result = self.server.session.stop(data)
            elif path == "/api/review-cut":
                result = self.server.session.review_cut(data)
            else:
                return self.send_error(HTTPStatus.NOT_FOUND)
            self.write_json(HTTPStatus.OK, result)
        except (ValueError, TypeError, KeyError, OSError) as exc:
            self.write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def open_edge(url):
    edge = shutil.which("msedge.exe") or shutil.which("msedge")
    if edge is None:
        roots = (
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("PROGRAMFILES"),
            os.environ.get("LOCALAPPDATA"),
        )
        edge = next(
            (
                str(Path(root) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
                for root in roots
                if root
                and (Path(root) / "Microsoft" / "Edge" / "Application" / "msedge.exe").is_file()
            ),
            None,
        )
    if edge is None:
        print("Microsoft Edge was not found. Open this address manually: " + url, flush=True)
    else:
        subprocess.Popen([edge, "--new-window", "--start-fullscreen", url], close_fds=True)


class LocalAppServer(ThreadingHTTPServer):
    def server_bind(self):
        # Windows otherwise allows a second app to share an older server's port.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def launcher_server(port, no_browser):
    """Reopen a compatible server or start a separate one for a legacy session."""
    try:
        return LocalAppServer(("127.0.0.1", port), RequestHandler)
    except OSError as exc:
        if no_browser or exc.errno not in {errno.EADDRINUSE, 10013, 10048}:
            raise

    connection = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/api/status")
        response = connection.getresponse()
        status = json.loads(response.read(65536)) if response.status == 200 else {}
        if (status.get("plateLock") == PLATE_MAPPING_ALGORITHM and status.get("firstStaticSupported")
                and status.get("finalCutContact")):
            open_edge(f"http://127.0.0.1:{port}/")
            return None
    except (OSError, HTTPException, ValueError, AttributeError):
        pass
    finally:
        connection.close()
    if port in (8765, 8767, 8768, 8769):
        next_port = 8767 if port == 8765 else port + 1
        print(f"Port {port} is busy. Checking the app on {next_port}.", flush=True)
        return launcher_server(next_port, no_browser)
    raise OSError(f"Port {port} is busy. Check the running app version before launching again.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Local browser port, independent of Nexus UDP.")
    parser.add_argument("--no-browser", action="store_true", help="Leave browser launch to the operator.")
    args = parser.parse_args()
    server = launcher_server(args.port, args.no_browser)
    if server is None:
        return
    with server:
        server.session = NexusSession()
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Dynamic Task App is running at {url}", flush=True)
        if not args.no_browser:
            open_edge(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            if server.session.active:
                print("Check the active capture in Nexus and stop it there before closing Nexus.")
        finally:
            server.session.close()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--force-stream":
        stream_forces(sys.argv[2], json.loads(sys.argv[3]))
    else:
        main()
