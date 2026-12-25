"""
Generic environment sensor interface: the air temperature, relative humidity
and dew point measured at the instrument (a powerbox's or a weather station's
probe).

Read only to record them with the observations and stamp them into the guide
images (see acquisition_helpers.read_environment()) -- never to decide whether
to observe: protecting the instrument belongs to a system outside Rosace (see
CLAUDE.md, Project overview).
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class EnvironmentReading:
    temperature_c: float | None
    humidity_percent: float | None
    dewpoint_c: float | None


class EnvironmentSensor(Protocol):
    async def read(self) -> EnvironmentReading:
        """The sensor's current values; a value the sensor does not give is None."""
        ...
