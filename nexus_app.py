"""Run the Dynamic Task App locally on the Nexus workstation."""

import argparse
import ipaddress
import json
import math
import socket
import subprocess
import sys
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import urlsplit
from uuid import uuid4
from xml.etree import ElementTree as ET

from metrics import FeedbackError, feedback

ROOT = Path(__file__).resolve().parent
TASKS = {"sldj", "fwdhop", "jumpcut90", "anticipatedCODR", "unanticipatedCODR"}
FORCE_TASKS = {"sldj", "fwdhop", "jumpcut90"}
TRIAL_EXTENSIONS = {".x2d", ".xcp", ".enf", ".c3d", ".trial"}
MAX_FORCE_SECONDS = 120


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


def stream_forces(host, plates):
    """Run the vendor's native client behind a process boundary."""
    client = None
    try:
        from vicon_dssdk import ViconDataStream

        client = ViconDataStream.Client()
        client.Connect(host)
        client.EnableDeviceData()
        client.SetStreamMode(client.StreamMode.EServerPush)
        checked_plates = False
        last_sample = time.monotonic()
        while True:
            if not client.GetFrame():
                if time.monotonic() - last_sample > 2:
                    raise FeedbackError("Live frames stopped arriving from Nexus.")
                time.sleep(0.01)
                continue
            last_sample = time.monotonic()
            if not checked_plates:
                available = set(client.GetForcePlates())
                if not plates <= available:
                    reported = ", ".join(map(str, sorted(available))) or "none"
                    raise FeedbackError(f"Check plate IDs. DataStream reports {reported}.")
                checked_plates = True
            payload = dict(frame=client.GetFrameNumber(), rate=client.GetFrameRate(),
                           vectors={plate: client.GetGlobalForceVector(plate) for plate in plates})
            print(json.dumps(payload), flush=True)
    except ImportError:
        print(json.dumps({"error": "Install Vicon DataStream SDK 1.13 for the Python running this app."}), flush=True)
    except Exception as exc:
        print(json.dumps({"error": str(exc) or type(exc).__name__}), flush=True)
    finally:
        if client is not None and client.IsConnected():
            client.Disconnect()


class ForceCapture:
    def __init__(self, host, plates):
        self.samples = {plate: [] for plate in plates}
        self.ready = Event()
        self.collect = Event()
        self.finished = Event()
        self.error = None
        self.hz = None
        self.process = subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--force-stream", host,
             ",".join(map(str, sorted(plates)))],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.thread = Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        try:
            previous = None
            for line in self.process.stdout:
                if self.finished.is_set():
                    break
                payload = json.loads(line)
                if "error" in payload:
                    raise FeedbackError(payload["error"])
                frame = payload["frame"]
                if frame == previous:
                    continue
                recording = self.collect.is_set()
                if recording and previous is not None and frame != previous + 1:
                    raise FeedbackError("DataStream dropped frames during the rep.")
                previous = frame
                vectors = payload["vectors"]
                lengths = {len(values) for values in vectors.values()}
                if len(lengths) != 1 or 0 in lengths:
                    raise FeedbackError("Selected plates must stream synchronised force samples at the same rate.")
                hz = payload["rate"] * next(iter(lengths))
                if not math.isfinite(hz) or hz < 200:
                    raise FeedbackError(f"Force feed is {hz:g} Hz. Check Nexus device streaming and subsamples.")
                if recording and self.hz is not None and not math.isclose(hz, self.hz):
                    raise FeedbackError("The force sampling rate changed during the rep.")
                self.hz = hz
                self.ready.set()
                if not recording:
                    continue
                if len(next(iter(self.samples.values()))) >= MAX_FORCE_SECONDS * hz:
                    raise FeedbackError("Force feedback has a 120 s limit per rep.")
                if any(not math.isfinite(n) for values in vectors.values() for v in values for n in v):
                    raise FeedbackError("DataStream returned invalid force samples.")
                for plate, values in vectors.items():
                    # Vicon supplies force on the plate. Feedback uses force on the athlete.
                    self.samples[int(plate)].extend((-x, -y, -z) for x, y, z in values)
            if not self.finished.is_set():
                raise FeedbackError("The Vicon SDK process exited. Check the SDK install and Nexus live connection.")
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
        finally:
            self.ready.set()
            self.process.stdout.close()
            self.cancel()
            self.process.wait()

    def cancel(self):
        self.finished.set()
        if self.process.poll() is None:
            self.process.terminate()

    def stop(self):
        self.cancel()
        self.thread.join(timeout=2)
        if self.thread.is_alive():
            raise FeedbackError("DataStream stopped responding during the rep.")
        if self.error:
            raise FeedbackError(self.error)
        if not self.hz:
            raise FeedbackError("No live force feed.")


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

    def status(self):
        with self.lock:
            active = self.active
            return {"active": active["trial"] if active else None, "last": self.last_result}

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
            force = None
            if options:
                force = ForceCapture(config.get("host") or "localhost:801", {options["plate"], options["landing"]})
                if not force.ready.wait(5) or force.error:
                    force.cancel()
                    raise ValueError(force.error or "No force frames from DataStream. Check Nexus is live.")
            try:
                send_trigger("Start", trial, address, port, rep)
            except OSError:
                if force:
                    force.cancel()
                raise
            if force:
                force.collect.set()
            self.active = dict(trial=trial, task=task, rep=rep, folder=folder, force=force,
                               options=options, address=address, port=port, id=uuid4().hex)
            return {"trial": trial, "hz": force.hz if force else None}

    def stop(self):
        with self.lock:
            active = self.active
            if not active:
                return self.last_result
            trial, task = active["trial"], active["task"]
            send_trigger("Stop", trial, active["address"], active["port"], active["rep"])
            force = active["force"]
            values, warning = {}, ""
            if force:
                try:
                    force.stop()
                    values = feedback(task, force.samples, force.hz, active["options"])
                except FeedbackError as exc:
                    warning = str(exc)
            try:
                saved = find_capture(active["folder"], trial)
            except OSError as exc:
                saved = False
                warning = f"{warning} Session folder check failed ({exc}).".strip()
            self.last_result = dict(trial=trial, values=values, warning=warning, saved=saved,
                                    hz=force.hz if force else None, id=active["id"])
            self.active = None
            return self.last_result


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
            if path == "/api/start":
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
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            if server.session.active:
                print("Check the active capture in Nexus and stop it there before closing Nexus.")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--force-stream":
        stream_forces(sys.argv[2], set(map(int, sys.argv[3].split(","))))
    else:
        main()
