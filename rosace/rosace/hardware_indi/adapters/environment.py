"""
EnvironmentAdapter — wraps an IndiWeatherSensor instance for its whole
lifecycle (connect, reads, disconnect), exposing
hardware.environment.EnvironmentSensor's async contract.
"""

from __future__ import annotations

import asyncio

from ...hardware.environment import EnvironmentReading
from ...hardware.errors import DeviceCommandError
from ..devices.weather_sensor import IndiWeatherSensor


class EnvironmentAdapter:
    def __init__(self, indi_sensor: IndiWeatherSensor) -> None:
        self._indi_sensor = indi_sensor

    async def connect(self) -> None:
        await asyncio.to_thread(self._indi_sensor.connect)

    async def disconnect(self) -> None:
        await asyncio.to_thread(self._indi_sensor.disconnect)

    async def read(self) -> EnvironmentReading:
        try:
            values = await asyncio.to_thread(self._indi_sensor.read_values)
        except Exception as e:
            raise DeviceCommandError(f"read() failed: {e}") from e
        return EnvironmentReading(**values)
