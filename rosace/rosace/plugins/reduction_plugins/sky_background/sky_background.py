"""
REDUCTION sub-plugin — Sky background
Measures the sky background level on the observation's guide images (right after PHD2's settle, end of the science) and records it.
The guide images written during the observation are measured again here,
after the observation (no telescope time): the one focus takes right after
PHD2's final settle (role after_settle) and stop_phd2_guiding's at the end of
the science exposures (role end). For each:
1. its raw twin (GUIDING_RAW_...) minus the session's guiding dark median,
   in floating point, negative values kept -- the dark-corrected file is
   clipped at 0 and the sensor counts in steps of 16 ADU, while a dark sky is
   only ~2 steps, so that file cannot give the level;
2. EDGE_PX left out on every side, one pixel in STEP;
3. mean after iterative rejection at CLIP_SIGMA (stars, hot pixels);
4. the dark corrected for the temperature: + k x EXPTIME x (T_dark - T_image),
   k = subplugin_params.sky_background.temperature_coefficient_adu_s_c (the
   uncooled guiding camera's dark grows with the temperature), T from the
   environment sensor's ENV-TEMP when the image and the dark both carry it,
   else from the focuser's FOCUSTEM (written by the camera driver); no common
   source, no correction;
5. divided by EXPTIME and by the pixel's area (guiding.sampling_arcsec
   squared): ADU per second per square arcsecond.
The indicator compares it with the perfect (dark) sky of the configuration,
reference_adu_s_arcsec2: dmag = +2.5 log10(level / reference), 0 = perfect sky,
positive = brighter, always given with the level and the reference. Only for
the camera setup the reference was measured with (reference_setup: camera
INSTRUME, gain, offset, binning) -- another setup records the level without
indicator (WARNING); no reference, no indicator.
Conditions at mid-exposure: target altitude and azimuth, the Moon
(illuminated fraction, distance, altitude), the Sun's altitude.
Output: one INFO line, one row per image in rosace.db's sky_background table,
casier reduction_data["sky_background"] = {images: [{role, file, rate, ratio,
dmag}], rate, ratio, dmag, reference} (the end image's values, else the
after-settle one's), read by the summary and the BeSS validation page. Never
blocking: a missing image or dark is a warning, that image not recorded.
"""

from __future__ import annotations

DISPLAY_NAME = "Sky-level"

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from astropy.io import fits
from astropy.stats import sigma_clipped_stats

from ....astro_math import altitude_deg, azimuth_deg, moon_state, sun_equatorial_deg
from ....config import SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, SUBPLUGIN_PARAMS
from ....database import db_insert_sky_background
from ....models import Observation
from ...sub_plugin_base import SubPlugin

log = logging.getLogger("spectro.subplugin.sky_background")

# Bump only when a change alters a measured value.
METHOD_VERSION = 1

EDGE_PX = 60
STEP = 2
CLIP_SIGMA = 3.0
CLIP_ITERATIONS = 5

# The guide images measured: (casier, role), the end image first (the summary's value).
IMAGES = (("stop_phd2_guiding", "end"), ("focus", "after_settle"))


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


def _setup(header: fits.Header) -> dict:
    return {"camera": header.get("INSTRUME"), "gain": header.get("GAIN"), "offset": header.get("OFFSET"),
            "binning": header.get("XBINNING")}


def setup_matches(header: fits.Header, reference_setup: dict | None) -> bool:
    """Whether the image was taken with the camera setup the reference was
    measured for (each key declared in reference_setup must match)."""
    if not reference_setup:
        return True
    actual = _setup(header)
    for key, expected in reference_setup.items():
        value = actual.get(key)
        if key == "camera":
            if str(value or "").strip() != str(expected).strip():
                return False
        elif value is None or float(value) != float(expected):
            return False
    return True


def _raw_name(name: str) -> str:
    return "GUIDING_RAW_" + name[len("GUIDING_"):] if name.startswith("GUIDING_") else "RAW_" + name


def _conditions(target, at: datetime) -> dict:
    sun_ra, sun_dec = sun_equatorial_deg(at)
    moon = moon_state(target.ra, target.dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at)
    return {
        "target_alt_deg": round(altitude_deg(target.ra, target.dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at), 2),
        "target_az_deg": round(azimuth_deg(target.ra, target.dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at), 2),
        "moon_illumination": round(moon.illumination, 3), "moon_distance_deg": round(moon.distance_deg, 2),
        "moon_alt_deg": round(moon.altitude_deg, 2),
        "sun_alt_deg": round(altitude_deg(sun_ra, sun_dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at), 2),
    }


class SkyBackgroundPlugin(SubPlugin):
    """Measures the sky background on the observation's guide images."""

    async def execute(self, obs: Observation) -> Observation:
        try:
            await self._measure(obs)
        except Exception as error:  # noqa: BLE001 -- never blocking
            log.warning(f"[SKY_BACKGROUND] No sky background measured: {type(error).__name__}: {error}")
        return obs

    async def _measure(self, obs: Observation) -> None:
        params = SUBPLUGIN_PARAMS.get("sky_background", {})
        reference = params.get("reference_adu_s_arcsec2")
        coefficient = params.get("temperature_coefficient_adu_s_c")
        reference_setup = params.get("reference_setup")
        sampling = float(SUBPLUGIN_PARAMS["guiding"]["sampling_arcsec"])
        session_dir = Path(obs.obs_dir)
        dark_name = (obs.sequencer_data.get("guiding_dark_acquisition") or {}).get("median_dark_file")
        if not dark_name:
            raise RuntimeError("no guiding dark median in the observation")
        with fits.open(session_dir / dark_name) as hdul:
            dark, dark_header = hdul[0].data, hdul[0].header.copy()
        target = obs.scheduler_data["target"]
        name = obs.scheduler_data.get("queried_name") or target.name
        measured: list[dict] = []
        notes: list[str] = []
        for casier, role in IMAGES:
            image = (obs.sequencer_data.get(casier) or {}).get("guide_image")
            if not image:
                continue
            try:
                with fits.open(session_dir / _raw_name(image)) as hdul:
                    raw, header = hdul[0].data, hdul[0].header.copy()
                result = measure_background(raw, dark, header, dark_header, coefficient, sampling)
            except Exception as error:  # noqa: BLE001
                log.warning(f"[SKY_BACKGROUND] {image} not measured: {type(error).__name__}: {error}")
                continue
            ratio = dmag = None
            if reference and not setup_matches(header, reference_setup):
                log.warning(f"[SKY_BACKGROUND] {image}: camera setup {_setup(header)} is not the one the "
                            f"perfect-sky reference was measured for ({reference_setup}) -- level recorded, no indicator")
            else:
                ratio, dmag = indicator(result.rate, reference)
            exposure = float(header["EXPTIME"])
            start = datetime.fromisoformat(header["DATE-OBS"]).replace(tzinfo=timezone.utc)
            middle = start + timedelta(seconds=exposure / 2)
            row = {
                "observation_id": obs.id, "image": image, "role": role, "measured_at": middle.isoformat(),
                "rate_adu_s_arcsec2": round(result.rate, 5), "noise_adu": round(result.noise_adu, 3),
                "mean_adu": round(result.mean_adu, 3), "temp_image_c": result.temp_image_c,
                "temp_dark_c": result.temp_dark_c, "temp_source": result.temp_source,
                "focuser_temp_c": header.get("FOCUSTEM"), "env_temp_c": header.get("ENV-TEMP"),
                "env_humidity_percent": header.get("ENV-HUM"),
                "temperature_coefficient": coefficient if result.correction_adu is not None else None,
                "correction_adu": None if result.correction_adu is None else round(result.correction_adu, 3),
                "camera": header.get("INSTRUME"), "exposure_s": exposure, "gain": header.get("GAIN"),
                "offset": header.get("OFFSET"), "binning": header.get("XBINNING"),
                "naxis1": raw.shape[1], "naxis2": raw.shape[0], "sampling_arcsec": sampling,
                "reference_rate": reference if ratio is not None else None,
                "ratio": None if ratio is None else round(ratio, 4), "dmag": None if dmag is None else round(dmag, 3),
                **_conditions(target, middle), "method_version": METHOD_VERSION,
            }
            await db_insert_sky_background(row)
            measured.append(row)
            if result.temp_source is None:
                notes.append(f"{role}: no temperature correction (no common temperature)")
            elif result.correction_adu is not None:
                notes.append(f"{role}: dark corrected for {result.temp_image_c - result.temp_dark_c:+.1f} C "
                             f"({'environment sensor' if result.temp_source == 'env' else 'focuser'})")
        if not measured:
            log.warning(f"[SKY_BACKGROUND] No guide image measured for {name}")
            return
        main = measured[0]
        obs.reduction_data["sky_background"] = {
            "images": [{k: r[k] for k in ("role", "image", "rate_adu_s_arcsec2", "ratio", "dmag")} for r in measured],
            "rate": main["rate_adu_s_arcsec2"], "ratio": main["ratio"], "dmag": main["dmag"],
            "reference": main["reference_rate"],
        }
        parts = []
        for r in measured:
            label = r["role"].replace("_", " ")
            if r["dmag"] is not None:
                parts.append(f"{label} {r['dmag']:+.2f} mag ({r['rate_adu_s_arcsec2']:.3f} ADU/s/arcsec2, "
                             f"perfect sky {reference:g})")
            else:
                parts.append(f"{label} {r['rate_adu_s_arcsec2']:.3f} ADU/s/arcsec2")
        if not reference:
            notes.append("no perfect-sky reference in the configuration")
        log.info(f"[SKY_BACKGROUND] Sky background for {name}: {', '.join(parts)}"
                 + (f"; {'; '.join(notes)}" if notes else ""))
