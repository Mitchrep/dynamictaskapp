"""Feedback calculations for one force-plate trial. Times are in seconds."""

from itertools import groupby
from math import atan2, ceil, cos, degrees, isfinite, radians, sin, sqrt
from statistics import mean, median
from typing import NamedTuple

G = 9.80665
MIN_CONTACT = 0.050
MIN_FLIGHT = 0.120
STATIC_MASS_WINDOW = 1.0
COD_TASKS = {"anticipatedCODR", "unanticipatedCODR"}
CUT_TASKS = {"jumpcut90"} | COD_TASKS


class FeedbackError(ValueError):
    pass


class Phase(NamedTuple):
    contact: bool
    start: float
    end: float


def project(vectors, heading):
    angle = radians(heading)
    x, y = cos(angle), sin(angle)
    return [fx * x + fy * y for fx, fy, _ in vectors]


def phases(vertical, hz, threshold):
    """Bridge brief threshold excursions and interpolate genuine crossings."""
    minimum = ceil(0.020 * hz)
    runs = []
    start = 0
    for loaded, group in groupby(vertical, key=lambda value: value >= threshold):
        end = start + sum(1 for _ in group)
        if runs and runs[-1][0] == loaded:
            runs[-1] = (loaded, runs[-1][1])
        elif end - start >= minimum:
            runs.append((loaded, start))
        start = end

    def crossing(index):
        if index == 0:
            return 0.0
        a, b = vertical[index - 1:index + 1]
        portion = (threshold - a) / (b - a) if a != b else 1.0
        return (index - 1 + max(0, min(1, portion))) / hz

    times = [crossing(index) for _, index in runs] + [(len(vertical) - 1) / hz]
    return [Phase(loaded, times[i], times[i + 1]) for i, (loaded, _) in enumerate(runs)]


def integrate(values, hz, start, end):
    """Trapezoidal integration with linearly interpolated window endpoints."""
    first, last = start * hz, end * hz
    total = 0.0
    for i in range(int(first), min(ceil(last), len(values) - 1)):
        left, right = max(first, i) - i, min(last, i + 1) - i
        delta = values[i + 1] - values[i]
        total += (values[i] + delta * (left + right) / 2) * (right - left) / hz
    return total


def impulse_vector(vectors, hz, start, end):
    """Integrate the three global GRF axes over one shared contact window."""
    return tuple(integrate([sample[axis] for sample in vectors], hz, start, end)
                 for axis in range(3))


def impulse_magnitude(components):
    """Magnitude of the integrated impulse vector (not integrated force magnitude)."""
    return sqrt(sum(component * component for component in components))


def is_quiet_standing(vectors, baseline):
    tolerance = max(15.0, 0.03 * baseline[2])
    return all(max(abs(sample - average) for sample, average in zip(vector, baseline)) <= tolerance
               for vector in vectors)


def static_measurement(fp3, fp4, hz):
    """Return kg and the start time of a quiet, fully supported one-second window."""
    if not 0 < hz < float("inf"):
        raise FeedbackError("Check the sample rate of the static trial.")
    quiet = ceil(STATIC_MASS_WINDOW * hz)
    if len(fp3) != len(fp4) or len(fp3) < quiet:
        raise FeedbackError("Record at least 1.0 s of quiet standing on FP3 and FP4 to estimate body mass.")
    # Check every 100 ms and include the final window. Participants can shift
    # weight while the operator reaches for Stop.
    last = len(fp3) - quiet
    step = max(1, quiet // 10)
    best = None
    for offset in range(0, last + step, step):
        start = min(offset, last)
        end = start + quiet
        left, right = fp3[start:end], fp4[start:end]
        loads = [[sample[2] for sample in plate] for plate in (left, right)]
        if any(min(axis) < 20 for axis in loads):
            continue
        # Check each foot to reject weight transfers that cancel in the sum.
        spread = max(max(axis) - min(axis) for axis in loads)
        if best is not None and spread >= best[0]:
            continue
        total = [tuple(a + b for a, b in zip(l, r)) for l, r in zip(left, right)]
        baseline = tuple(sum(axis) / quiet for axis in zip(*total))
        mass = baseline[2] / G
        if (15 <= mass <= 300 and spread <= max(30.0, 0.06 * baseline[2])
                and is_quiet_standing(total, baseline)):
            best = spread, mass, start / hz
    if best is None:
        raise FeedbackError("Record 1 second of quiet standing with one foot on each of FP3 and FP4.")
    return best[1], best[2]


def static_body_mass(fp3, fp4, hz):
    return static_measurement(fp3, fp4, hz)[0]


def feedback(task, samples, hz, settings):
    if not samples:
        raise FeedbackError("No force samples were recorded.")
    threshold = settings["threshold"]
    if task in COD_TASKS:
        return cutting_feedback(samples, hz, settings)

    plate = settings["plate"]
    if task in {"fwdhop", "jumpcut90"}:
        plate = quiet_standing_plate(samples, hz, threshold)
        settings = {**settings, "plate": plate}
    landing = settings.get("landing") or plate

    takeoff_vectors = samples[plate]
    vertical = [fz for _, _, fz in takeoff_vectors]
    contacts = phases(vertical, hz, threshold)

    if task == "sldj":
        for plant, air, land in zip(contacts, contacts[1:], contacts[2:]):
            if (plant.contact and plant.start > 0 and plant.end - plant.start >= MIN_CONTACT
                    and air.end - air.start >= MIN_FLIGHT and land.contact):
                flight = air.end - air.start
                return {"height": 100 * G * flight ** 2 / 8, "flight": 1000 * flight}
        raise FeedbackError("Need the drop contact, rebound takeoff and landing on the selected plate.")

    if task in CUT_TASKS:
        for plant, air in zip(contacts, contacts[1:]):
            if (plant.contact and plant.start > 0 and plant.end - plant.start >= MIN_CONTACT
                    and not air.contact):
                components = impulse_vector(takeoff_vectors, hz, plant.start, plant.end)
                return {"impulse": impulse_magnitude(components),
                        "impulseComponents": components, "impulseMethod": "global-3d-resultant-v1",
                        "gct": 1000 * (plant.end - plant.start), "plate": plate}
        raise FeedbackError("Need a complete plant and push-off on the cut plate.")

    return forward_hop(plate, samples, hz, settings)


def quiet_standing_plate(samples, hz, threshold):
    """Select the most heavily loaded plate with a stable opening standing baseline."""
    quiet = ceil(0.40 * hz)
    candidates = []
    for plate, vectors in samples.items():
        if len(vectors) < quiet:
            continue
        baseline_vectors = vectors[:quiet]
        baseline = tuple(map(mean, zip(*baseline_vectors)))
        if (baseline[2] >= max(100.0, threshold * 2)
                and min(vector[2] for vector in baseline_vectors) >= threshold
                and is_quiet_standing(baseline_vectors, baseline)):
            candidates.append((baseline[2], int(plate)))
    if not candidates:
        raise FeedbackError(
            "Could not identify a quiet-standing start plate from the first 0.4 s on FP1–FP4. "
            "Begin the capture while the athlete is still on one plate."
        )
    return max(candidates)[1]


def final_cut_contact(vertical, hz, threshold):
    """Search backwards, keeping both threshold crossings in one continuous recording."""
    end = len(vertical)
    for missing, indices in groupby(reversed(range(end)), key=lambda i: vertical[i] is None):
        start = end - sum(1 for _ in indices)
        if missing:
            # A short gap between two unloaded runs cannot hide a 50 ms plant.
            if end - start >= ceil(0.020 * hz):
                raise FeedbackError("DataStream gap could hide the final FP3/FP4 contact.")
        else:
            events = phases(vertical[start:end], hz, threshold)
            if not events or events[-1].contact:
                raise FeedbackError("Missing toe-off or incomplete data at the end of the FP3/FP4 cut.")
            for event in reversed(events):
                if not event.contact:
                    continue
                if event.start == 0:
                    raise FeedbackError("Missing touchdown or a DataStream gap during the FP3/FP4 cut.")
                if event.end - event.start >= MIN_CONTACT:
                    return Phase(True, start / hz + event.start, start / hz + event.end)
        end = start
    raise FeedbackError("Need a complete final plant and push-off on FP3, FP4 or both.")


def cutting_feedback(samples, hz, settings):
    """Treat the two adjacent plates as one support surface for the final cut."""
    fp3, fp4 = samples.get(3), samples.get(4)
    if not fp3 or not fp4 or len(fp3) != len(fp4) or not isfinite(hz) or hz <= 0:
        raise FeedbackError("Need synchronised FP3 and FP4 force samples.")
    threshold = settings["threshold"]
    vertical = []
    missing = 0
    for a, b in zip(fp3, fp4):
        if a is None and b is None:
            vertical.append(None)
            missing += 1
            continue
        if any(v is None or len(v) != 3 or not all(map(isfinite, v)) for v in (a, b)):
            raise FeedbackError("Invalid or unsynchronised FP3/FP4 force sample.")
        # An unloaded platform can read negative vertical force and nonzero shear.
        vertical.append(max(0, a[2]) + max(0, b[2]))

    plant = final_cut_contact(vertical, hz, threshold)
    first, last = int(plant.start * hz), ceil(plant.end * hz) + 1
    start, end = plant.start - first / hz, plant.end - first / hz
    loads = {}
    combined = [[0.0, 0.0, 0.0] for _ in range(last - first)]
    for plate in (3, 4):
        trace = samples[plate][first:last]
        support = [max(0, v[2]) for v in trace]
        if max(support) <= 0:
            continue
        loads[plate] = integrate(support, hz, start, end)
        for i, vector in enumerate(trace):
            if support[i] > 0:
                combined[i][0] += vector[0]
                combined[i][1] += vector[1]
                combined[i][2] += support[i]
    # Sum the same-time global components across FP3/FP4 before integrating.
    components = impulse_vector(combined, hz, start, end)
    impulse = impulse_magnitude(components)
    return {"impulse": impulse, "impulseComponents": components,
            "impulseMethod": "global-3d-resultant-v1", "gct": 1000 * (plant.end - plant.start),
            "plates": list(loads), "plate": max(loads, key=loads.get),
            "horizontalImpulse": sqrt(components[0] ** 2 + components[1] ** 2),
            "contactStart": plant.start, "contactEnd": plant.end,
            "peakVertical": max(vertical[first:last]), "missingSamples": missing,
            "threshold": threshold}


def forward_hop(takeoff_plate, samples, hz, settings):
    launch = samples[takeoff_plate]
    vertical = [fz for _, _, fz in launch]
    contacts = phases(vertical, hz, settings["threshold"])
    quiet = ceil(0.40 * hz)
    if len(launch) <= quiet or not contacts or not contacts[0].contact or contacts[0].start > 0:
        raise FeedbackError("Start the capture with the athlete standing still on the takeoff plate.")
    bx, by, weight = map(mean, zip(*launch[:quiet]))
    if min(vertical[:quiet]) < settings["threshold"] or weight < 100:
        raise FeedbackError("The first 0.4 s must contain full bodyweight on the takeoff plate.")
    if not is_quiet_standing(launch[:quiet], (bx, by, weight)):
        raise FeedbackError("The athlete moved during the 0.4 s standing baseline.")
    air = next((phase for phase in contacts[1:]
                if not phase.contact and phase.end - phase.start >= MIN_FLIGHT), None)
    if air is None or air.start <= quiet / hz:
        raise FeedbackError("A takeoff after the standing baseline could not be detected.")

    # Detect touchdown on any streamed plate, then choose the plate with the
    # largest positive vertical impulse in its first 200 ms of contact.
    candidates = []
    for plate, vectors in samples.items():
        plate_vertical = [fz for _, _, fz in vectors]
        for contact in phases(plate_vertical, hz, settings["threshold"]):
            if not contact.contact or contact.start < air.start + MIN_FLIGHT:
                continue
            end = min(contact.end, contact.start + 0.20)
            if end - contact.start < MIN_CONTACT:
                continue
            impulse = integrate([max(0.0, fz) for fz in plate_vertical], hz,
                                contact.start, end)
            candidates.append((impulse, -contact.start, int(plate), contact.start, plate_vertical))
    if not candidates:
        raise FeedbackError("Keep recording until the athlete lands on one of FP1–FP4.")
    landing_impulse, _, landing_plate, touchdown, land_vertical = max(candidates)
    if landing_impulse <= 0:
        raise FeedbackError("A positive landing impulse could not be identified on FP1–FP4.")

    flight = touchdown - air.start
    heading = settings.get("heading", -90)
    positions = settings.get("platePositions", {})
    takeoff_position = positions.get(takeoff_plate, positions.get(str(takeoff_plate)))
    landing_position = positions.get(landing_plate, positions.get(str(landing_plate)))
    if takeoff_position and landing_position:
        dx = float(landing_position[0]) - float(takeoff_position[0])
        dy = float(landing_position[1]) - float(takeoff_position[1])
        if (dx * dx + dy * dy) > 1e-12:
            heading = degrees(atan2(dy, dx))
    net_forces = project([(x - bx, y - by, z) for x, y, z in launch], heading)
    mass = settings.get("mass") or weight / G
    start = (quiet - 1) / hz
    velocity = integrate(net_forces, hz, start, air.start) / mass
    if velocity <= 0:
        raise FeedbackError("Forward takeoff velocity is zero or negative. Check Nexus plate positions and hop direction.")
    return {
        "distance": 100 * velocity * flight, "flight": 1000 * flight,
        "takeoffPlate": takeoff_plate, "landingPlate": landing_plate,
        "landingImpulse": landing_impulse, "heading": heading,
        "uncertainty": hop_uncertainty(
            net_forces, vertical, land_vertical, hz, start, air.start, touchdown,
            mass, weight, settings,
        ),
    }


def event_window(vertical, hz, threshold, allowance, nominal, rising, left, right, padding):
    """Vary the force threshold around the nominal event, preserving its flight interval."""
    if threshold <= allowance:
        return None
    times = [nominal]
    if allowance:
        for level in (threshold - allowance, threshold + allowance):
            events = [phase.start for phase in phases(vertical, hz, level)
                      if phase.contact == rising and left < phase.start < right]
            if not events:
                return None
            times.append(min(events, key=lambda event: abs(event - nominal)))
    return max(left, min(times) - padding), min(right, max(times) + padding)


def hop_uncertainty(forward, vertical, land_vertical, hz, start, toe_off, touchdown,
                    mass, weight, settings):
    """Propagate per-rep timing and force allowances as a sensitivity range in cm."""
    inputs = settings.get("uncertainty", {})
    scale = inputs.get("scale") or 0
    cross = inputs.get("cross") or 0
    hardware_rate = inputs.get("native_hz")
    timing_rate = min(hz, hardware_rate or hz)
    padding = 0.5 / timing_rate
    threshold = settings["threshold"]
    mid = (toe_off + touchdown) / 2
    end = (len(vertical) - 1) / hz
    crop = (touchdown - toe_off) / 4
    unloaded = slice(ceil((toe_off + crop) * hz), int((touchdown - crop) * hz))
    forward_flight = forward[unloaded]
    # A constant forward offset cancels in the standing baseline subtraction.
    forward_noise = 0
    if forward_flight:
        centre = median(forward_flight)
        forward_noise = max(abs(value - centre) for value in forward_flight)
    adc_x = inputs.get("adc_x")
    adc_z = inputs.get("adc_z")
    # The flight traces already contain acquisition noise. Keep the larger allowance.
    force_margin = max(forward_noise, adc_x or 0)
    toe_noise = max(max(map(abs, vertical[unloaded]), default=0), adc_z or 0)
    land_noise = max(max(map(abs, land_vertical[unloaded]), default=0), adc_z or 0)
    toe_margin = toe_noise + threshold * scale
    # Apply the takeoff plate's scale allowance to touchdown only on the same plate.
    land_margin = land_noise + (threshold * scale if land_vertical is vertical else 0)
    toe_window = event_window(vertical, hz, threshold, toe_margin, toe_off, False, start, mid, padding)
    land_window = event_window(land_vertical, hz, threshold, land_margin, touchdown, True, mid, end, padding)
    if toe_window is None or land_window is None:
        return {"status": "timing_unclear"}

    mass_margin = mass * scale + toe_noise / G if settings.get("mass") is None else 0
    if mass_margin >= mass:
        return {"status": "timing_unclear"}
    # Baseline subtraction also removes the static vertical-to-forward leakage.
    force_error = [scale * abs(fwd) + cross * abs(up - weight) + force_margin
                   for fwd, up in zip(forward, vertical)]
    # Use the same shifted toe-off for the impulse and the time in the air.
    lower, upper = [], []
    for takeoff in (*toe_window, toe_off):
        impulse = integrate(forward, hz, start, takeoff)
        allowance = integrate(force_error, hz, start, takeoff)
        lower.append(100 * max(0, impulse - allowance) * (land_window[0] - takeoff) / (mass + mass_margin))
        upper.append(100 * max(0, impulse + allowance) * (land_window[1] - takeoff) / (mass - mass_margin))
    force_configured = inputs.get("scale") is not None and inputs.get("cross") is not None
    acquisition_known = (inputs.get("source") == "digital" or
                         (adc_x is not None and adc_z is not None))
    status = "configured" if force_configured and acquisition_known and hardware_rate else "partial"
    return {"lower": min(lower), "upper": max(upper), "status": status}
