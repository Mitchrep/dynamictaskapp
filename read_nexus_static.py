"""Read the already open static trial through the Python bundled with Vicon Nexus."""

import json
import math
from pathlib import Path
import sys

from metrics import static_measurement


def read_mass(nexus, folder, trial, positions):
    def matches():
        current, name = nexus.GetTrialName()
        return bool(current and Path(current).resolve() == folder.resolve()
                    and name.casefold() == trial.casefold())

    if not matches():
        return None
    samples = {}
    hz = None
    for device in nexus.GetDeviceIDs():
        _, kind, rate, outputs, plate, _ = nexus.GetDeviceDetails(device)
        if kind != "ForcePlate":
            continue
        # Recorded device numbers are local to the open trial. Match its global
        # coordinates (millimetres) to the serial-verified system geometry (metres).
        labels = [int(label) for label, xy in positions.items()
                  if all(math.isclose(a, b * 1000, abs_tol=0.001) for a, b in zip(plate.WorldT[:2], xy))]
        if len(labels) != 1 or labels[0] in samples:
            return None
        label = labels[0]
        samples[label] = []
        if label not in (3, 4):
            continue
        if not 200 <= rate <= 10000 or (hz is not None and hz != rate):
            return None
        hz = rate
        for output in outputs:
            _, category, units, ready, names, channels = nexus.GetDeviceOutputDetails(device, output)
            if category != "Force" or not ready or units.lower() not in ("n", "newton", "newtons"):
                continue
            axes = dict(zip(names, channels))
            data = []
            for axis in ("Fx", "Fy", "Fz"):
                values, valid, sample_rate = nexus.GetDeviceChannelGlobal(device, output, axes[axis])
                if not valid or sample_rate != hz or not values or len(values) > hz * 120:
                    return None
                data.append(values)
            if len(set(map(len, data))) != 1:
                return None
            samples[label] = [(-x, -y, -z) for x, y, z in zip(*data)]
            break
    if set(samples) != {1, 2, 3, 4} or not hz or not matches():
        return None
    mass, start = static_measurement(samples[3], samples[4], hz)
    return dict(mass=mass, massWindowStart=start, hz=hz)


if __name__ == "__main__":
    from viconnexusapi import ViconNexus

    result = read_mass(ViconNexus.ViconNexus(), Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3]))
    print(json.dumps(result, allow_nan=False))
