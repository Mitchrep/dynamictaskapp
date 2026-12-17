"""Run the Dynamic Task App locally on the Nexus workstation."""

import argparse
import ctypes
import ipaddress
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Condition, Lock, Thread
from urllib.parse import urlsplit
from uuid import uuid4
from xml.etree import ElementTree as ET

from metrics import FeedbackError, feedback

ROOT = Path(__file__).resolve().parent
TASKS = {"sldj", "fwdhop", "jumpcut90", "anticipatedCODR", "unanticipatedCODR"}
FORCE_TASKS = {"sldj", "fwdhop", "jumpcut90"}
TRIAL_EXTENSIONS = {".x2d", ".xcp", ".enf", ".c3d", ".trial"}
MAX_FORCE_SECONDS = 120
DEFAULT_DATASTREAM_HOST = "localhost:801"
DATASTREAM_SUCCESS = 2
DATASTREAM_NO_FRAME = 10
DATASTREAM_FRAME_TIMEOUT = 2.0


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
    if action == "Start" and rep == 1:
        ET.SubElement(packet, "Notes", VALUE="Calibration trial")
    ET.SubElement(packet, "Delay", VALUE="0")
    ET.SubElement(packet, "PacketID", VALUE=str(uuid4().int % 2147483647))
    payload = ET.tostring(packet, encoding="utf-8", xml_declaration=True) + b"\0"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sender.sendto(payload, (address, port))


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

    def __init__(self, host):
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
        self._check(self.library.Client_SetStreamMode(self.client, 2), "Set Vicon server-push mode")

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

    def next_frame(self):
        no_frame_since = None
        while True:
            if not self.library.Client_IsConnected(self.client):
                raise FeedbackError("The Vicon DataStream connection to Nexus closed.")
            result = self.library.Client_GetFrame(self.client)
            if result == DATASTREAM_SUCCESS:
                break
            if result == DATASTREAM_NO_FRAME:
                # Server-push can briefly have no new camera frame ready. Keep this
                # client subscribed for short gaps, then reconnect if Nexus stays idle.
                if no_frame_since is None:
                    no_frame_since = time.monotonic()
                elif time.monotonic() - no_frame_since >= DATASTREAM_FRAME_TIMEOUT:
                    raise FeedbackError("No new Vicon DataStream frame arrived within 2 seconds.")
                time.sleep(0.005)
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

        vectors = {}
        for index in range(plate_count.count):
            subsamples = _COutputCount()
            self.library.Client_GetForcePlateSubsamples(self.client, index, ctypes.byref(subsamples))
            if subsamples.result != DATASTREAM_SUCCESS:
                # Nexus can publish a frame before device subsample metadata is ready.
                # Keep the connection alive and let the next frame refresh this plate.
                vectors[str(index + 1)] = []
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
            # Nexus names plates #1..N; the SDK API itself indexes them 0..N-1.
            vectors[str(index + 1)] = values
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


def stream_forces(host):
    """Keep the native DataStream client alive and emit every available plate."""
    while True:
        client = None
        try:
            client = ViconNativeClient(host)
            print(json.dumps({"kind": "status", "connected": True, "host": host}), flush=True)
            while True:
                frame, rate, vectors = client.next_frame()
                print(json.dumps({"kind": "frame", "frame": frame, "rate": rate, "vectors": vectors}), flush=True)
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
        self.capture = None
        self.configure(host)

    def configure(self, host):
        host = str(host or DEFAULT_DATASTREAM_HOST).strip()
        if not host or len(host) > 255 or any(char in host for char in "\r\n\0"):
            raise ValueError("Enter the Nexus DataStream host and port, for example localhost:801.")
        with self.lock:
            if self.capture:
                raise ValueError("Stop the current Nexus trial before changing the DataStream host.")
            if self.host == host and self.process and self.process.poll() is None:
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
                [sys.executable, "-B", str(Path(__file__).resolve()), "--force-stream", host],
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
            if self.capture:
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

    def _record_locked(self, frame, rate, vectors):
        capture = self.capture
        if capture["error"]:
            return
        if capture["previous_frame"] is not None and frame != capture["previous_frame"] + 1:
            capture["error"] = "DataStream dropped frames during the rep."
            return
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
        if not math.isclose(hz, capture["hz"]):
            capture["error"] = "The force sampling rate changed during the rep."
            return
        if any(not math.isfinite(float(number)) for plate in selected for sample in vectors[plate] for number in sample):
            capture["error"] = "DataStream returned invalid force samples."
            return
        if len(next(iter(capture["samples"].values()))) + next(iter(lengths)) > MAX_FORCE_SECONDS * hz:
            capture["error"] = "Force feedback has a 120 s limit per rep."
            return
        for plate in capture["plates"]:
            # Vicon reports force on the plate; feedback uses force on the athlete.
            capture["samples"][plate].extend(tuple(-float(value) for value in sample) for sample in vectors[str(plate)])

    def _status_locked(self):
        fresh = self.last_received is not None and time.monotonic() - self.last_received <= 2
        state = "streaming" if self.connected and fresh and self.plates else (
            "no-force-data" if self.connected and fresh and self.plate_count else
            "waiting" if self.connected else "error" if self.error else "connecting"
        )
        age_ms = round((time.monotonic() - self.last_received) * 1000) if self.last_received is not None else None
        return {
            "state": state, "connected": self.connected and fresh, "host": self.host,
            "error": self.error, "frame": self.last_frame, "frameRate": self.frame_rate,
            "forceRate": self.force_rate, "ageMs": age_ms,
            "plateCount": self.plate_count if fresh else 0,
            "plateIds": list(range(1, self.plate_count + 1)) if fresh else [],
            "plates": list(self.plates) if fresh else [],
        }

    def status(self):
        with self.lock:
            return self._status_locked()

    def wait_ready(self, plates, timeout=5):
        required = {int(plate) for plate in plates}
        deadline = time.monotonic() + timeout
        with self.changed:
            while True:
                status = self._status_locked()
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

    def begin_capture(self, plates):
        with self.changed:
            status = self._status_locked()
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
                "previous_frame": None, "error": "",
            }
            return hz

    def end_capture(self):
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


def trial_files(folder, trial):
    trial = trial.lower()
    return [file for file in folder.iterdir()
            if file.is_file() and file.suffix.lower() in TRIAL_EXTENSIONS
            and (file.stem.lower() == trial or file.name.lower() == f"{trial}.trial.enf")]


def find_capture(folder, name, timeout=4):
    """Look for Nexus's optical capture file after Stop in Receive mode."""
    deadline = time.monotonic() + timeout
    previous = None
    while time.monotonic() < deadline:
        for file in trial_files(folder, name):
            if file.suffix.lower() != ".x2d":
                continue
            stat = file.stat()
            signature = (stat.st_size, stat.st_mtime_ns)
            if stat.st_size > 0 and signature == previous:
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
    if task not in FORCE_TASKS:
        return {}
    plate = int(config["hopPlate"] if task == "fwdhop" else
                config["cutPlate"] if task == "jumpcut90" else config["dropPlate"])
    landing = int(config["hopLanding"] or plate) if task == "fwdhop" else plate
    threshold = float(config["threshold"])
    heading = float(config["hopHeading" if task == "fwdhop" else "cutHeading"]) if task != "sldj" else 0
    mass = float(config["mass"]) if task == "fwdhop" and config.get("mass") else None
    if plate < 1 or landing < 1 or not 5 <= threshold <= 100 or not math.isfinite(heading):
        raise ValueError("Check the plate IDs, heading and 5–100 N contact threshold in Setup.")
    if mass is not None and not 15 <= mass <= 300:
        raise ValueError("Enter a body mass between 15 and 300 kg, or leave it blank.")
    options = dict(plate=plate, landing=landing, threshold=threshold, heading=heading, mass=mass)
    if task == "fwdhop":
        options["uncertainty"] = hop_uncertainty_options(config)
    return options


class NexusSession:
    def __init__(self):
        self.lock = Lock()
        self.active = None
        self.last_result = None
        self.force_stream = ForceStream()

    def status(self):
        with self.lock:
            active = self.active
            return {"active": active["trial"] if active else None, "last": self.last_result,
                    "stream": self.force_stream.status()}

    def configure(self, data):
        with self.lock:
            if self.active:
                raise ValueError("Stop the current Nexus trial before changing the DataStream host.")
            return {"stream": self.force_stream.configure(data.get("host"))}

    def start(self, data):
        with self.lock:
            if self.active:
                raise ValueError("Stop the current Nexus trial first.")
            task, rep = data["task"], data["rep"]
            if task not in TASKS or type(rep) is not int or rep not in range(1, 5):
                raise ValueError("Choose one of the five tasks and rep 01–04.")
            trial = f"{task}_{rep:02d}"
            config = data["config"]
            folder = Path(config["folder"].strip())
            if not folder.is_absolute() or not folder.is_dir():
                raise ValueError("Setup needs the full path of the active Nexus session folder.")
            if trial_files(folder, trial):
                raise ValueError(f"{trial} already exists in the Nexus session folder. Select an unused rep.")
            address = str(ipaddress.IPv4Address(config.get("address") or "127.0.0.1"))
            port = int(config.get("port") or 30)
            if not 1 <= port <= 65535:
                raise ValueError("Enter a UDP port between 1 and 65535.")
            options = force_options(task, config)
            hz = None
            if options:
                self.force_stream.configure(config.get("host") or DEFAULT_DATASTREAM_HOST)
                hz = self.force_stream.wait_ready({options["plate"], options["landing"]})
            try:
                send_trigger("Start", trial, address, port, rep)
            except OSError:
                raise
            if options:
                try:
                    hz = self.force_stream.begin_capture({options["plate"], options["landing"]})
                except FeedbackError:
                    try:
                        send_trigger("Stop", trial, address, port, rep)
                    except OSError:
                        pass
                    raise
            self.active = dict(trial=trial, task=task, rep=rep, folder=folder,
                               options=options, address=address, port=port, id=uuid4().hex)
            return {"trial": trial, "hz": hz}

    def stop(self):
        with self.lock:
            active = self.active
            if not active:
                return self.last_result
            trial, task = active["trial"], active["task"]
            send_trigger("Stop", trial, active["address"], active["port"], active["rep"])
            values, warning = {}, ""
            hz = None
            if active["options"]:
                try:
                    samples, hz, capture_error = self.force_stream.end_capture()
                    if capture_error:
                        raise FeedbackError(capture_error)
                    values = feedback(task, samples, hz, active["options"])
                except FeedbackError as exc:
                    warning = str(exc)
            try:
                saved = find_capture(active["folder"], trial)
            except OSError as exc:
                saved = False
                warning = f"{warning} Session folder check failed ({exc}).".strip()
            self.last_result = dict(trial=trial, values=values, warning=warning, saved=saved,
                                    hz=hz, id=active["id"])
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
            elif path == "/api/pick-folder":
                result = {"folder": choose_nexus_session_folder(data.get("current", ""))}
            elif path == "/api/start":
                result = self.server.session.start(data)
            elif path == "/api/stop":
                result = self.server.session.stop()
            else:
                return self.send_error(HTTPStatus.NOT_FOUND)
            self.write_json(HTTPStatus.OK, result)
        except (ValueError, TypeError, KeyError, OSError) as exc:
            self.write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Local browser port, independent of Nexus UDP.")
    parser.add_argument("--no-browser", action="store_true", help="Leave browser launch to the operator.")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), RequestHandler) as server:
        server.session = NexusSession()
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Dynamic Task App is running at {url}", flush=True)
        if not args.no_browser:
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
                subprocess.Popen([edge, url], close_fds=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            if server.session.active:
                print("Check the active capture in Nexus and stop it there before closing Nexus.")
        finally:
            server.session.close()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--force-stream":
        stream_forces(sys.argv[2])
    else:
        main()
