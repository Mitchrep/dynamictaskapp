"""Feedback calculations for one force-plate trial. Times are in seconds."""

from itertools import groupby
from math import ceil, cos, radians, sin
from statistics import mean
from typing import NamedTuple

G = 9.80665
MIN_CONTACT = 0.050
MIN_FLIGHT = 0.120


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


def feedback(task, samples, hz, settings):
    if not samples:
        raise FeedbackError("No force samples were recorded.")
    plate = settings["plate"]
    landing = settings.get("landing") or plate
    threshold = settings["threshold"]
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

    if task == "jumpcut90":
        for plant, air in zip(contacts, contacts[1:]):
            if (plant.contact and plant.start > 0 and plant.end - plant.start >= MIN_CONTACT
                    and not air.contact):
                shear = project(takeoff_vectors, settings["heading"])
                return {"impulse": integrate(shear, hz, plant.start, plant.end),
                        "gct": 1000 * (plant.end - plant.start)}
        raise FeedbackError("Need a complete plant and push-off on the cut plate.")

    return forward_hop(takeoff_vectors, samples[landing], vertical, contacts, hz, settings)


def forward_hop(launch, landing, vertical, contacts, hz, settings):
    quiet = ceil(0.40 * hz)
    if len(launch) <= quiet or not contacts or not contacts[0].contact or contacts[0].start > 0:
        raise FeedbackError("Start the capture with the athlete standing still on the takeoff plate.")
    bx, by, weight = map(mean, zip(*launch[:quiet]))
    if min(vertical[:quiet]) < settings["threshold"] or weight < 100:
        raise FeedbackError("The first 0.4 s must contain full bodyweight on the takeoff plate.")
    tolerance = max(15.0, 0.03 * weight)
    if any(max(abs(x - bx), abs(y - by), abs(z - weight)) > tolerance
           for x, y, z in launch[:quiet]):
        raise FeedbackError("The athlete moved during the 0.4 s standing baseline.")
    air = next((phase for phase in contacts[1:]
                if not phase.contact and phase.end - phase.start >= MIN_FLIGHT), None)
    if air is None or air.start <= quiet / hz:
        raise FeedbackError("A takeoff after the standing baseline could not be detected.")
    if landing is launch:
        touchdown = air.end if air is not contacts[-1] else None
    else:
        land_vertical = [fz for _, _, fz in landing]
        land_phases = phases(land_vertical, hz, settings["threshold"])
        if any(phase.contact and phase.start < air.start + MIN_FLIGHT for phase in land_phases):
            raise FeedbackError("The landing plate was loaded before the hop landing.")
        candidates = [phase.start for phase in land_phases if phase.contact]
        touchdown = candidates[0] if candidates else None
        if touchdown is not None and air.end < touchdown:
            raise FeedbackError("The takeoff plate was contacted again before landing.")
    if touchdown is None:
        raise FeedbackError("Keep recording until the athlete lands on the selected landing plate.")
    flight = touchdown - air.start
    net_forces = project([(x - bx, y - by, z) for x, y, z in launch], settings["heading"])
    mass = settings.get("mass") or weight / G
    velocity = integrate(net_forces, hz, (quiet - 1) / hz, air.start) / mass
    if velocity <= 0:
        raise FeedbackError("Forward takeoff velocity is zero or negative. Check the hop heading.")
    return {"distance": 100 * velocity * flight, "flight": 1000 * flight}
