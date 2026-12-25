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
tau_source (subplugin_params.atmosphere, "config" by default): "config"
applies tau; "measured" applies the night's last plausible measurement made
on a reference star before this observation (rosace.db's aerosol_depth
table, written by the aerosol_depth step) -- the most recent CALSPEC one,
otherwise the most recent template one, otherwise tau. Plausible:
MEASURED_TAU_MIN <= tau <= MEASURED_TAU_MAX and error <= MEASURED_MAX_ERROR.
"Before" compares the middles of the observations; the night is the
astronomical day of this observation's middle.
Not a telluric correction: the O2 and H2O bands are left alone, as BeSS
requires. X follows Kasten & Young (1989), at the middle of DATE-OBS and
DATE-END, for the catalogue position.

Input: response_target_spectrum. Output: "<name>_atmo.fits" in the
intermediate directory, with COMMENT lines giving the values used, under the
shared key atmosphere_target_spectrum. Casier: reduction_data["atmosphere"] =
{airmass, altitude_deg, pressure_hpa, tau, alpha, ozone_du, tau_source,
tau_from_observation} -- tau is the one applied, tau_from_observation the
observation it was measured on (None when it comes from the configuration).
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
from ....database import db_get_aerosol_depths
from ....models import Observation
from ....time_helpers import astronomical_day_start_utc
from ...sub_plugin_base import SubPlugin
from ..reduction_helpers import find_shared_input, transform_spectrum, wavelength_axis

log = logging.getLogger("spectro.subplugin.atmosphere")

OZONE_TABLE = Path(__file__).resolve().parents[3] / "data" / "ozone_k_300DU.csv"
SCALE_HEIGHT_M = 8434.0
DEFAULT_ALPHA = 1.3
DEFAULT_OZONE_DU = 300.0
TAU_SOURCES = ("config", "measured")
MEASURED_TAU_MIN, MEASURED_TAU_MAX = -0.05, 0.5
MEASURED_MAX_ERROR = 0.05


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


def mid_observation(header: fits.Header) -> datetime:
    """Middle of DATE-OBS and DATE-END, aware UTC."""
    if "DATE-OBS" not in header or "DATE-END" not in header:
        raise RuntimeError("ATMOSPHERE: DATE-OBS / DATE-END missing from the spectrum header")
    start = Time(header["DATE-OBS"], format="isot", scale="utc")
    end = Time(header["DATE-END"], format="isot", scale="utc")
    return (start + (end - start) / 2).to_datetime(timezone=timezone.utc)


def choose_measured(measurements: list[dict]) -> dict | None:
    """The measurement to apply among the night's ones (oldest first): the
    most recent plausible CALSPEC one, otherwise the most recent plausible
    template one, otherwise None."""
    plausible = [m for m in measurements
                 if MEASURED_TAU_MIN <= m["tau"] <= MEASURED_TAU_MAX and m["error"] <= MEASURED_MAX_ERROR]
    for kind in ("calspec", "template"):
        chosen = [m for m in plausible if m["reference"] == kind]
        if chosen:
            return chosen[-1]
    return None


def _target_field(target, name: str):
    return target.get(name) if isinstance(target, dict) else getattr(target, name, None)


class AtmospherePlugin(SubPlugin):
    """Removes the atmospheric extinction from the target spectrum (Rayleigh, ozone, aerosols) at the observation's air mass."""

    async def execute(self, obs: Observation) -> Observation:
        params = SUBPLUGIN_PARAMS.get("atmosphere", {})
        if params.get("tau") is None:
            raise RuntimeError("ATMOSPHERE: subplugin_params.atmosphere.tau is not set")
        tau = float(params["tau"])
        tau_source = params.get("tau_source", "config")
        if tau_source not in TAU_SOURCES:
            raise RuntimeError(f"ATMOSPHERE: tau_source must be one of {TAU_SOURCES}, not {tau_source!r}")
        alpha = float(params.get("alpha", DEFAULT_ALPHA))
        ozone_du = float(params.get("ozone_du", DEFAULT_OZONE_DU))
        target = obs.scheduler_data.get("target")
        if target is None:
            raise RuntimeError("ATMOSPHERE: no target in scheduler_data")
        pressure = pressure_hpa(float(SITE_ELEVATION_M))
        middle = mid_observation(fits.getheader(Path(obs.obs_dir or "") / find_shared_input(obs, "response_target_spectrum")))
        applied, measured = tau, None
        if tau_source == "measured":
            measured = choose_measured(await db_get_aerosol_depths(astronomical_day_start_utc(middle), middle.isoformat()))
            if measured is not None:
                applied = float(measured["tau"])
        if measured is not None:
            origin = f"measured on {measured['star'].lstrip('* ').strip()} ({measured['reference']}), {measured['measured_at'][11:16]} UT"
        elif tau_source == "measured":
            origin = "configuration, no measurement tonight"
        else:
            origin = "configuration"
        values: dict = {}

        def correct(data: np.ndarray, header: fits.Header):
            altitude = altitude_deg(float(_target_field(target, "ra")), float(_target_field(target, "dec")),
                                    float(SITE_LATITUDE_DEG), float(SITE_LONGITUDE_DEG), middle)
            if altitude <= 0:
                raise RuntimeError(f"ATMOSPHERE: target at altitude {altitude:.1f} deg at mid-observation")
            x = airmass(altitude)
            k = extinction(wavelength_axis(header), pressure, applied, alpha, ozone_du)
            values.update(airmass=round(x, 4), altitude_deg=round(altitude, 2), pressure_hpa=round(pressure, 1),
                          tau=applied, alpha=alpha, ozone_du=ozone_du, tau_source=tau_source,
                          tau_from_observation=measured["observation_id"] if measured else None)
            header["COMMENT"] = f"Atmospheric extinction removed: air mass {x:.3f} at mid-observation (altitude {altitude:.1f} deg)"
            header["COMMENT"] = f"Rayleigh at {pressure:.0f} hPa, ozone {ozone_du:g} DU, aerosols tau550 {applied:.3g} alpha {alpha:g}"
            header["COMMENT"] = f"tau550 from the {origin}"
            return data * 10 ** (0.4 * x * k), header

        obs.reduction_data["atmosphere_target_spectrum"] = transform_spectrum(
            obs, "response_target_spectrum", "atmo", correct
        )
        obs.reduction_data["atmosphere"] = values
        log.info(
            f"[ATMOSPHERE] Extinction removed: air mass {values['airmass']:.3f} (altitude {values['altitude_deg']:.1f} deg), "
            f"Rayleigh {pressure:.0f} hPa, ozone {ozone_du:g} DU, aerosols tau {applied:.3g} alpha {alpha:g} ({origin})"
        )
        return obs
