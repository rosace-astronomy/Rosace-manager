"""
REDUCTION sub-plugin — Atmosphere
Removes the atmospheric extinction from the target spectrum (Rayleigh, ozone, aerosols) at the observation's air mass.

The instrumental response the response step divides by is measured out of
the atmosphere, so the light the atmosphere absorbed is given back here: the
spectrum is multiplied by 10^(0.4 X k(lambda)), with X the air mass at
mid-observation and k the extinction in magnitudes per air mass:
- Rayleigh scattering at the site's standard pressure (from its elevation,
  scale height 8434 m);
- ozone, ozone_du Dobson units (300 by default), from data/ozone_k_300DU.csv;
- aerosols, 1.0857 tau (lambda / 5500 A)^-alpha, tau
  (subplugin_params.atmosphere.tau, required) and alpha (1.3 by default).
Not a telluric correction: the O2 and H2O bands are left alone, as BeSS
requires. X follows Kasten & Young (1989), at the middle of DATE-OBS and
DATE-END, for the catalogue position.

Input: response_target_spectrum. Output: "<name>_atmo.fits" in the
intermediate directory, with COMMENT lines giving the values used, under the
shared key atmosphere_target_spectrum. Casier: reduction_data["atmosphere"] =
{airmass, altitude_deg, pressure_hpa, tau, alpha, ozone_du}.
"""

from __future__ import annotations

DISPLAY_NAME = "Atmo."

import logging
import math
from datetime import timezone
from pathlib import Path

import numpy as np
from astropy.io import fits
from astropy.time import Time

from ....astro_math import altitude_deg
from ....config import SITE_ELEVATION_M, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, SUBPLUGIN_PARAMS
from ....models import Observation
from ...sub_plugin_base import SubPlugin
from ..reduction_helpers import transform_spectrum, wavelength_axis

log = logging.getLogger("spectro.subplugin.atmosphere")

OZONE_TABLE = Path(__file__).resolve().parents[3] / "data" / "ozone_k_300DU.csv"
SCALE_HEIGHT_M = 8434.0
DEFAULT_ALPHA = 1.3
DEFAULT_OZONE_DU = 300.0


def pressure_hpa(elevation_m: float) -> float:
    """Standard pressure at a site's elevation."""
    return 1013.25 * math.exp(-elevation_m / SCALE_HEIGHT_M)


def airmass(altitude: float) -> float:
    """Kasten & Young (1989) relative air mass."""
    z = 90.0 - altitude
    return 1.0 / (math.cos(math.radians(z)) + 0.50572 * (96.07995 - z) ** -1.6364)


def extinction(wavelengths_a: np.ndarray, pressure: float, tau: float, alpha: float, ozone_du: float) -> np.ndarray:
    """Extinction in magnitudes per air mass at each wavelength (angstroms, air)."""
    microns = wavelengths_a / 1e4
    rayleigh = 1.0857 * 0.008569 * microns ** -4 * (1 + 0.0113 * microns ** -2 + 0.00013 * microns ** -4) * pressure / 1013.25
    table = np.loadtxt(OZONE_TABLE, delimiter=",", comments="#", skiprows=4)
    ozone = np.interp(wavelengths_a, table[:, 0], table[:, 1]) * ozone_du / 300.0
    aerosols = 1.0857 * tau * (wavelengths_a / 5500.0) ** -alpha
    return rayleigh + ozone + aerosols


def _target_field(target, name: str):
    return target.get(name) if isinstance(target, dict) else getattr(target, name, None)


class AtmospherePlugin(SubPlugin):
    """Removes the atmospheric extinction from the target spectrum (Rayleigh, ozone, aerosols) at the observation's air mass."""

    async def execute(self, obs: Observation) -> Observation:
        params = SUBPLUGIN_PARAMS.get("atmosphere", {})
        if params.get("tau") is None:
            raise RuntimeError("ATMOSPHERE: subplugin_params.atmosphere.tau is not set")
        tau = float(params["tau"])
        alpha = float(params.get("alpha", DEFAULT_ALPHA))
        ozone_du = float(params.get("ozone_du", DEFAULT_OZONE_DU))
        target = obs.scheduler_data.get("target")
        if target is None:
            raise RuntimeError("ATMOSPHERE: no target in scheduler_data")
        pressure = pressure_hpa(float(SITE_ELEVATION_M))
        values: dict = {}

        def correct(data: np.ndarray, header: fits.Header):
            if "DATE-OBS" not in header or "DATE-END" not in header:
                raise RuntimeError("ATMOSPHERE: DATE-OBS / DATE-END missing from the spectrum header")
            start = Time(header["DATE-OBS"], format="isot", scale="utc")
            end = Time(header["DATE-END"], format="isot", scale="utc")
            middle = (start + (end - start) / 2).to_datetime(timezone=timezone.utc)
            altitude = altitude_deg(float(_target_field(target, "ra")), float(_target_field(target, "dec")),
                                    float(SITE_LATITUDE_DEG), float(SITE_LONGITUDE_DEG), middle)
            if altitude <= 0:
                raise RuntimeError(f"ATMOSPHERE: target at altitude {altitude:.1f} deg at mid-observation")
            x = airmass(altitude)
            k = extinction(wavelength_axis(header), pressure, tau, alpha, ozone_du)
            values.update(airmass=round(x, 4), altitude_deg=round(altitude, 2), pressure_hpa=round(pressure, 1),
                          tau=tau, alpha=alpha, ozone_du=ozone_du)
            header["COMMENT"] = f"Atmospheric extinction removed: air mass {x:.3f} at mid-observation (altitude {altitude:.1f} deg)"
            header["COMMENT"] = f"Rayleigh at {pressure:.0f} hPa, ozone {ozone_du:g} DU, aerosols tau550 {tau:g} alpha {alpha:g}"
            return data * 10 ** (0.4 * x * k), header

        obs.reduction_data["atmosphere_target_spectrum"] = transform_spectrum(
            obs, "response_target_spectrum", "atmo", correct
        )
        obs.reduction_data["atmosphere"] = values
        log.info(
            f"[ATMOSPHERE] Extinction removed: air mass {values['airmass']:.3f} (altitude {values['altitude_deg']:.1f} deg), "
            f"Rayleigh {pressure:.0f} hPa, ozone {ozone_du:g} DU, aerosols tau {tau:g} alpha {alpha:g}"
        )
        return obs
