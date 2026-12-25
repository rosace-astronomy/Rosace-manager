from unittest.mock import MagicMock

import pytest

from rosace.hardware.environment import EnvironmentReading
from rosace.hardware.errors import DeviceCommandError
from rosace.hardware_indi.adapters.environment import EnvironmentAdapter
from rosace.hardware_indi.devices.weather_sensor import IndiWeatherSensor


class TestEnvironmentAdapter:
    async def test_connect_and_disconnect_call_the_device(self):
        device = MagicMock()
        adapter = EnvironmentAdapter(device)
        await adapter.connect()
        await adapter.disconnect()
        device.connect.assert_called_once()
        device.disconnect.assert_called_once()

    async def test_read_returns_a_reading(self):
        device = MagicMock()
        device.read_values.return_value = {"temperature_c": 13.02, "humidity_percent": 42.9, "dewpoint_c": 0.69}
        assert await EnvironmentAdapter(device).read() == EnvironmentReading(13.02, 42.9, 0.69)

    async def test_read_error_becomes_device_error(self):
        device = MagicMock()
        device.read_values.side_effect = RuntimeError("no such property")
        with pytest.raises(DeviceCommandError, match="read"):
            await EnvironmentAdapter(device).read()


class TestIndiWeatherSensorValues:
    """read_values() alone, the INDI layer replaced (no server involved)."""

    def _sensor(self, values, **params):
        sensor = IndiWeatherSensor.__new__(IndiWeatherSensor)
        sensor.logger = MagicMock()
        sensor.weather_property = params.get("weather_property", "WEATHER_PARAMETERS")
        sensor.elements = {"temperature_element": "WEATHER_TEMPERATURE", "humidity_element": "WEATHER_HUMIDITY",
                           "dewpoint_element": "WEATHER_DEWPOINT", **params.get("elements", {})}
        sensor.get_number = MagicMock(return_value=values)
        return sensor

    def test_reads_the_three_standard_elements(self):
        sensor = self._sensor({"WEATHER_TEMPERATURE": 13.0235, "WEATHER_HUMIDITY": 42.87, "WEATHER_DEWPOINT": 0.69})
        assert sensor.read_values() == {"temperature_c": 13.0235, "humidity_percent": 42.87, "dewpoint_c": 0.69}
        sensor.get_number.assert_called_once_with("WEATHER_PARAMETERS")

    def test_missing_or_disabled_element_reads_none(self):
        sensor = self._sensor({"WEATHER_TEMPERATURE": 5.0}, elements={"humidity_element": None})
        assert sensor.read_values() == {"temperature_c": 5.0, "humidity_percent": None, "dewpoint_c": None}
