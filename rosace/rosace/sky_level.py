# SPDX-FileCopyrightText: 2026 The ROSACE project
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Sky background level of a guide image: the measurement itself (raw frame minus
guiding dark, clipped mean, temperature correction, ADU per second per square
arcsecond), the indicator against the perfect sky, and the conditions (Moon,
Sun, target). Shared by the sky_background reduction step, which records it for
every observation, and by the night report, which measures the failed
acquisitions (measure_attempt()): those never reach the reduction.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from astropy.io import fits
from astropy.stats import sigma_clipped_stats

from .astro_math import altitude_deg, azimuth_deg, moon_state, sun_equatorial_deg
from .config import SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, SUBPLUGIN_PARAMS

log = logging.getLogger("spectro.sky_level")

# Bump only when a change alters a measured value.
METHOD_VERSION = 1

EDGE_PX = 60
STEP = 2
CLIP_SIGMA = 3.0
CLIP_ITERATIONS = 5


@dataclass
class Background:
    mean_adu: float              # raw - dark, before the temperature correction
    noise_adu: float
    correction_adu: float | None
    temp_image_c: float | None
    temp_dark_c: float | None
    temp_source: str | None      # "env", "focuser" or None
    rate: float                  # ADU / s / arcsec^2, corrected


def _temperatures(image_header: fits.Header, dark_header: fits.Header) -> tuple[float | None, float | None, str | None]:
    for card, source in (("ENV-TEMP", "env"), ("FOCUSTEM", "focuser")):
        if image_header.get(card) is not None and dark_header.get(card) is not None:
            return float(image_header[card]), float(dark_header[card]), source
    return None, None, None


def measure_background(raw: np.ndarray, dark: np.ndarray, image_header: fits.Header, dark_header: fits.Header,
                       coefficient: float | None, sampling_arcsec: float) -> Background:
    """The sky background of one guide image (raw frame and the dark median
    with their headers). coefficient: ADU per second per degree C (None: no
    temperature correction)."""
    exposure = float(image_header["EXPTIME"])
    if exposure <= 0:
        raise ValueError(f"EXPTIME {exposure}")
    if raw.shape != dark.shape:
        raise ValueError(f"image {raw.shape} and dark {dark.shape} differ in size")
    difference = (raw.astype(np.float64) - dark.astype(np.float64))[EDGE_PX:-EDGE_PX:STEP, EDGE_PX:-EDGE_PX:STEP]
    mean, _median, noise = sigma_clipped_stats(difference, sigma=CLIP_SIGMA, maxiters=CLIP_ITERATIONS)
    temp_image, temp_dark, source = _temperatures(image_header, dark_header)
    correction = None
    if source is not None and coefficient is not None:
        correction = float(coefficient) * exposure * (temp_dark - temp_image)
    rate = (float(mean) + (correction or 0.0)) / exposure / sampling_arcsec ** 2
    return Background(float(mean), float(noise), correction, temp_image, temp_dark, source, rate)


def indicator(rate: float, reference: float | None) -> tuple[float | None, float | None]:
    """(ratio, dmag) of a level against the perfect-sky reference; (None,
    None) without a reference or for a level <= 0 (no magnitude)."""
    if not reference or rate <= 0:
        return None, None
    ratio = rate / reference
    return ratio, 2.5 * math.log10(ratio)


def camera_setup(header: fits.Header) -> dict:
    return {"camera": header.get("INSTRUME"), "gain": header.get("GAIN"), "offset": header.get("OFFSET"),
            "binning": header.get("XBINNING")}


def setup_matches(header: fits.Header, reference_setup: dict | None) -> bool:
    """Whether the image was taken with the camera setup the reference was
    measured for (each key declared in reference_setup must match)."""
    if not reference_setup:
        return True
    actual = camera_setup(header)
    for key, expected in reference_setup.items():
        value = actual.get(key)
        if key == "camera":
            if str(value or "").strip() != str(expected).strip():
                return False
        elif value is None or float(value) != float(expected):
            return False
    return True


def raw_name(name: str) -> str:
    return "GUIDING_RAW_" + name[len("GUIDING_"):] if name.startswith("GUIDING_") else "RAW_" + name


def sky_conditions(target, at: datetime) -> dict:
    """Altitudes, Moon and Sun for a target (ra, dec in degrees) at a UTC instant."""
    sun_ra, sun_dec = sun_equatorial_deg(at)
    moon = moon_state(target.ra, target.dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at)
    return {
        "target_alt_deg": round(altitude_deg(target.ra, target.dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at), 2),
        "target_az_deg": round(azimuth_deg(target.ra, target.dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at), 2),
        "moon_illumination": round(moon.illumination, 3), "moon_distance_deg": round(moon.distance_deg, 2),
        "moon_alt_deg": round(moon.altitude_deg, 2),
        "sun_alt_deg": round(altitude_deg(sun_ra, sun_dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at), 2),
    }


_FILE_TIME_RE = re.compile(r"_(\d{8}_\d{6})(?:_median)?\.fits$")


def _file_time(path: Path) -> datetime | None:
    """The UTC capture time written in a frame's file name."""
    match = _FILE_TIME_RE.search(path.name)
    return datetime.strptime(match[1], "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc) if match else None


def measure_attempt(directory: Path, start: datetime, end: datetime) -> tuple[datetime, float] | None:
    """(mid-exposure UTC time, ADU / s / arcsec^2) of the last normal guide
    image taken between start and end in a session directory, or None. Meant
    for a failed acquisition, whose observation file may not name its images:
    they are found by the time in their names. Normal = exposed
    guiding.exposure_seconds, which leaves out the lamp-lit slit image. The
    dark is the last guiding dark median taken before the image."""
    guiding = SUBPLUGIN_PARAMS.get("guiding", {})
    exposure, sampling = guiding.get("exposure_seconds"), guiding.get("sampling_arcsec")
    if not exposure or not sampling:
        return None
    coefficient = SUBPLUGIN_PARAMS.get("sky_background", {}).get("temperature_coefficient_adu_s_c")
    start = start.replace(microsecond=0)
    timed = [(t, p) for p in directory.glob("GUIDING_RAW_*.fits") if (t := _file_time(p)) and start <= t <= end]
    darks = [(t, p) for p in directory.glob("GUIDINGDARK_*_median.fits") if (t := _file_time(p))]
    for taken, path in sorted(timed, reverse=True):
        before = [d for d in darks if d[0] <= taken]
        if not before:
            return None
        try:
            with fits.open(path) as hdul:
                header = hdul[0].header.copy()
                if abs(float(header["EXPTIME"]) - float(exposure)) > 0.01 * float(exposure):
                    continue
                raw = hdul[0].data
            with fits.open(max(before)[1]) as hdul:
                result = measure_background(raw, hdul[0].data, header, hdul[0].header, coefficient, float(sampling))
            begin = datetime.fromisoformat(header["DATE-OBS"]).replace(tzinfo=timezone.utc)
        except (OSError, KeyError, ValueError, TypeError) as error:
            log.debug(f"[SKY_LEVEL] {path.name} not measured: {type(error).__name__}: {error}")
            continue
        return begin + timedelta(seconds=float(header["EXPTIME"]) / 2), result.rate
    return None
