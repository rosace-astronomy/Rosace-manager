"""
Environment sensor read through INDI's standard weather interface: the number
vector WEATHER_PARAMETERS of any INDI device that offers it (a weather station,
or a powerbox like the Stellarmate SM Pro, whose elements are WEATHER_TEMPERATURE,
WEATHER_HUMIDITY and WEATHER_DEWPOINT -- checked with indi_getprop, 2026-12-25).

The vector's and elements' names are device params of the hardware YAML
(weather_property, temperature_element, humidity_element, dewpoint_element),
defaulting to those names; an element set to none, or absent from the vector,
reads as None. Only reads -- never sets anything on the device.
"""

from __future__ import annotations

import logging

from ..wrapper.indi_device import IndiDevice

DEFAULT_PROPERTY = "WEATHER_PARAMETERS"
DEFAULT_ELEMENTS = {
    "temperature_element": "WEATHER_TEMPERATURE",
    "humidity_element": "WEATHER_HUMIDITY",
    "dewpoint_element": "WEATHER_DEWPOINT",
}


class IndiWeatherSensor(IndiDevice):
    def __init__(self, config=None, logger=None, connect_on_create=False):
        self.logger = logger or logging.getLogger("spectro.indi.weather_sensor")
        if config is None:
            config = dict(module="weather_sensor", indi_name="SM Pro",
                          indi_client=dict(indi_host="localhost", indi_port="7624"))
        self.weather_property = config.get("weather_property", DEFAULT_PROPERTY)
        self.elements = {key: config.get(key, default) for key, default in DEFAULT_ELEMENTS.items()}
        IndiDevice.__init__(
            self,
            device_name=config["indi_name"],
            indi_driver_name=config.get("indi_driver_name", None),
            indi_client_config=config["indi_client"],
        )
        if connect_on_create:
            self.connect()

    def read_values(self) -> dict[str, float | None]:
        """{"temperature_c", "humidity_percent", "dewpoint_c"} from the weather
        vector; raises when the vector itself cannot be read."""
        values = self.get_number(self.weather_property)
        out = {}
        for key, name in (("temperature_c", "temperature_element"), ("humidity_percent", "humidity_element"),
                          ("dewpoint_c", "dewpoint_element")):
            element = self.elements[name]
            value = values.get(element) if element else None
            out[key] = float(value) if value is not None else None
        self.logger.debug(f"{self} : environment {out}")
        return out
