"""Fixed diagnostic cell. Imports are provided by the Flex notebook environment."""

import asyncio
import json
import time

from opentrons_hardware.drivers.can_bus import DriverSettings, build
from opentrons_hardware.firmware_bindings.constants import NodeId, SensorId
from opentrons_hardware.sensors.sensor_driver import SensorDriver
from opentrons_hardware.sensors.sensor_types import PressureSensor


async def observe_still(seconds=12):
    if seconds not in (12, 60):
        raise ValueError("Expected 12 or 60 seconds")
    sensor = PressureSensor.build(sensor_id=SensorId.S0, node_id=NodeId.pipette_left)
    reader = SensorDriver()
    readings = []
    async with build.can_messenger(DriverSettings()) as stream:
        start = time.monotonic()
        for i in range(30 * seconds):
            tick = time.monotonic()
            if tick - start >= seconds:
                break
            before = time.time_ns()
            sample = await reader.read(
                can_messenger=stream, sensor=sensor, offset=False, timeout=1
            )
            after = time.time_ns()
            if sample is None:
                raise RuntimeError("Missing sensor response")
            readings.append([before, after, float(sample.to_float())])
            if len(readings) >= 6:
                print("PRESSURE_ONLY " + json.dumps(readings), flush=True)
                readings = []
            await asyncio.sleep(max(0.004, 1 / 30 - (time.monotonic() - tick)))
    if readings:
        print("PRESSURE_ONLY " + json.dumps(readings), flush=True)
