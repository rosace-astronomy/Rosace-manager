"""
REDUCTION sub-plugin — Aerosol depth
Measures the night's aerosol optical depth tau on a reference star's spectrum and records it with the CAMS forecast of the moment.

The atmosphere step removes the extinction with a tau it is given
(subplugin_params.atmosphere: the configuration's, or the night's last
measurement). On a reference star, whatever slope remains between its
corrected spectrum and its reference spectrum, in the shape the aerosols
give (a(lambda) = 1.0857 (lambda / 5500 A)^-alpha per air mass), is the
difference between the tau applied and the real one:
1. y(lambda) = -2.5 log10(F / reference), set to 0 over ZONE (6600-6700 A);
2. Balmer and He I lines and the telluric bands masked;
3. medians in BIN_A (50 A) bins between WAVE_MIN_A and WAVE_MAX_A
   (3800-7400 A);
4. least-squares fit of y = dtau X (a(lambda) - <a>_ZONE), X the air mass
   the atmosphere step used;
5. tau = tau applied + dtau, with its formal error (from the bins' scatter)
   and the residuals' rms.
The reference (reference_spectra.py) is the star's CALSPEC spectrum (absolute
flux) when it has one, otherwise the Pickles dwarf template nearest to its
spectral type: a typical spectrum, which does not know the star's own colour
(interstellar reddening, metallicity) -- near the zenith that colour looks
like a change of tau, so a "template" measurement is less reliable. Both are
brought to the instrument's resolving power (the dispersion law's measured
R, else observatory.resolving_power).

CAMS: when subplugin_params.aerosol_depth.cams is true, the CAMS forecast of
the aerosol optical depth at 550 nm at the hour nearest the middle of the
observation is read from Open-Meteo's air-quality API (site position rounded
to 0.1 deg), for comparison only. Timeout TIMEOUT_SECONDS; a failure is a
warning and the measurement is recorded without it.

Input: atmosphere_target_spectrum, the atmosphere casier (air mass, tau,
alpha). Output: one INFO line, one row in rosace.db's aerosol_depth table,
casier reduction_data["aerosol_depth"] = {tau, error, rms_mag, reference,
reference_label, airmass, tau_applied, cams_aod, cams_time, spectral_type,
alpha} (the last two let the summary draw the fit again, refit()). Never blocking:
a missing input or a failed fit is a warning, nothing recorded.
Declared by A0V.yaml right after atmosphere.
"""

from __future__ import annotations

DISPLAY_NAME = "Tau"

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import numpy as np
from astropy.io import fits
from astropy.time import Time

from ....config import OBSERVATORY, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, SUBPLUGIN_PARAMS
from ....database import db_insert_aerosol_depth
from ....models import Observation
from ....reference_spectra import reference_flux
from ....targets import star_get_by_name
from ...sub_plugin_base import SubPlugin
from ..reduction_helpers import find_shared_input, wavelength_axis

log = logging.getLogger("spectro.subplugin.aerosol_depth")

# Bump only when a change alters a measured value.
METHOD_VERSION = 1
ZONE = (6600.0, 6700.0)
WAVE_MIN_A, WAVE_MAX_A, BIN_A = 3800.0, 7400.0, 50.0
MIN_POINTS_PER_BIN = 5
MIN_BINS = 10
DEFAULT_ALPHA = 1.3
DEFAULT_RESOLVING_POWER = 600.0
LINE_MASKS = [
    (6563, 60), (4861, 60), (4340, 55), (4102, 50), (3970, 40), (3889, 30), (3835, 25), (3798, 20),
    (5876, 15), (4471, 15), (4026, 12), (4922, 12), (5016, 12), (6678, 12), (4388, 12), (4144, 12),
]
TELLURIC_MASKS = [(6270, 6320), (6860, 6960), (7160, 7350), (7590, 7700)]
CAMS_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
ROUND_DECIMALS = 1  # site position sent to CAMS rounded to 0.1 deg
TIMEOUT_SECONDS = 5.0


class AerosolFitError(RuntimeError):
    """The spectrum gives no usable measurement (reason in the message)."""


def aerosol_shape(wavelengths: np.ndarray, alpha: float) -> np.ndarray:
    """Aerosol extinction per air mass and per unit tau, in magnitudes."""
    return 1.0857 * (wavelengths / 5500.0) ** -alpha


def continuum_mask(wavelengths: np.ndarray) -> np.ndarray:
    """True where the continuum can be compared (no line, no telluric band)."""
    keep = np.ones(wavelengths.size, bool)
    for centre, half in LINE_MASKS:
        keep &= np.abs(wavelengths - centre) > half
    for lo, hi in TELLURIC_MASKS:
        keep &= (wavelengths < lo) | (wavelengths > hi)
    return keep


def _zone_mean(wavelengths: np.ndarray, values: np.ndarray) -> float:
    sel = (wavelengths >= ZONE[0]) & (wavelengths <= ZONE[1]) & np.isfinite(values)
    if not sel.any():
        raise AerosolFitError(f"no point in the zone {ZONE[0]:g}-{ZONE[1]:g} A")
    return float(np.mean(values[sel]))


@dataclass(frozen=True)
class AerosolFit:
    """The fit of one spectrum: dtau, its formal error, the residuals' rms
    (mag), and the bins (centre wavelength, median y, fitted dtau x)."""
    dtau: float
    error: float
    rms: float
    centres: np.ndarray
    medians: np.ndarray
    model: np.ndarray

    @property
    def bins(self) -> int:
        return int(self.centres.size)


def fit_aerosols(wavelengths: np.ndarray, flux: np.ndarray, reference: np.ndarray,
                 airmass: float, alpha: float) -> AerosolFit:
    """The aerosol depth left between a corrected spectrum and its reference
    (steps 1-5 of the module docstring)."""
    with np.errstate(divide="ignore", invalid="ignore"):
        y = -2.5 * np.log10(flux / reference)
    valid = np.isfinite(y) & (flux > 0) & (reference > 0)
    y = np.where(valid, y, np.nan)
    y -= _zone_mean(wavelengths, y)
    usable = valid & continuum_mask(wavelengths)
    centres, medians = [], []
    for lo in np.arange(WAVE_MIN_A, WAVE_MAX_A, BIN_A):
        sel = usable & (wavelengths >= lo) & (wavelengths < lo + BIN_A)
        if sel.sum() >= MIN_POINTS_PER_BIN:
            centres.append(float(wavelengths[sel].mean()))
            medians.append(float(np.median(y[sel])))
    if len(centres) < MIN_BINS:
        raise AerosolFitError(f"only {len(centres)} usable {BIN_A:g} A bins (at least {MIN_BINS})")
    centres, medians = np.array(centres), np.array(medians)
    x = airmass * (aerosol_shape(centres, alpha) - _zone_mean(wavelengths, aerosol_shape(wavelengths, alpha)))
    norm = float(np.sum(x * x))
    if norm <= 0:
        raise AerosolFitError("no aerosol slope to fit")
    dtau = float(np.sum(x * medians) / norm)
    rms = float((medians - dtau * x).std())
    return AerosolFit(dtau, rms / np.sqrt(norm), rms, centres, medians, dtau * x)


def _spectrum(obs: Observation) -> tuple[np.ndarray, np.ndarray, fits.Header]:
    """Wavelengths (A), flux and header of atmosphere_target_spectrum."""
    path = Path(obs.obs_dir or "") / find_shared_input(obs, "atmosphere_target_spectrum")
    flux, header = fits.getdata(path, header=True)
    wavelengths = wavelength_axis(header).astype(float)
    if str(header.get("CUNIT1", "Angstrom")).lower().startswith("nm"):
        wavelengths = wavelengths * 10.0
    return wavelengths, flux.astype(float), header


def _star(obs: Observation) -> str:
    target = obs.scheduler_data.get("target")
    star = target.get("name") if isinstance(target, dict) else getattr(target, "name", None)
    if not star:
        raise RuntimeError("no target in scheduler_data")
    return star


def refit(obs: Observation) -> AerosolFit:
    """The fit of an observation already measured (its casier gives the
    spectral type and the air mass used), for the observation summary."""
    measured = obs.reduction_data["aerosol_depth"]
    wavelengths, flux, _ = _spectrum(obs)
    reference = reference_flux(_star(obs), measured.get("spectral_type"), wavelengths, _resolving_power(obs))
    return fit_aerosols(wavelengths, flux, reference.flux, float(measured["airmass"]),
                        float(measured.get("alpha", DEFAULT_ALPHA)))


async def cams_aod(at: datetime) -> tuple[float | None, str | None]:
    """(CAMS aerosol optical depth at 550 nm, its UTC hour) at the site, at
    the hour nearest `at`; (None, None) when not available (warning)."""
    params = {
        "latitude": round(float(SITE_LATITUDE_DEG), ROUND_DECIMALS),
        "longitude": round(float(SITE_LONGITUDE_DEG), ROUND_DECIMALS),
        "hourly": "aerosol_optical_depth",
        "start_date": (at - timedelta(hours=1)).strftime("%Y-%m-%d"),
        "end_date": (at + timedelta(hours=1)).strftime("%Y-%m-%d"),
        "timezone": "GMT",
    }
    url = SUBPLUGIN_PARAMS.get("aerosol_depth", {}).get("cams_url", CAMS_URL)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            hourly = response.json()["hourly"]
        best = None
        for time, value in zip(hourly["time"], hourly["aerosol_optical_depth"]):
            if value is None:
                continue
            hour = datetime.fromisoformat(time).replace(tzinfo=timezone.utc)
            gap = abs((hour - at).total_seconds())
            if best is None or gap < best[0]:
                best = (gap, float(value), hour)
        if best is None or best[0] > 3600:
            raise ValueError("no value within an hour of the observation")
        return best[1], best[2].isoformat()
    except Exception as error:  # noqa: BLE001 -- comparison only, never blocking
        log.warning(f"[AEROSOL_DEPTH] CAMS aerosol optical depth not available: {type(error).__name__}: {error}")
        return None, None


def _resolving_power(obs: Observation) -> float:
    law = obs.reduction_data.get("dispersion_law") or {}
    for value in (law.get("resolving_power"), OBSERVATORY.get("resolving_power")):
        if value:
            return float(value)
    return DEFAULT_RESOLVING_POWER


class AerosolDepthPlugin(SubPlugin):
    """Measures the night's aerosol optical depth tau on a reference star's spectrum and records it with the CAMS forecast of the moment."""

    async def execute(self, obs: Observation) -> Observation:
        try:
            await self._measure(obs)
        except Exception as error:  # noqa: BLE001 -- never blocking
            log.warning(f"[AEROSOL_DEPTH] No aerosol depth measured: {type(error).__name__}: {error}")
        return obs

    async def _measure(self, obs: Observation) -> None:
        atmosphere = obs.reduction_data.get("atmosphere") or {}
        if "airmass" not in atmosphere or "tau" not in atmosphere:
            raise RuntimeError("the atmosphere casier (air mass, tau applied) is missing")
        star = _star(obs)
        name = obs.scheduler_data.get("queried_name") or star
        wavelengths, flux, header = _spectrum(obs)
        record = await star_get_by_name(star)
        spectral_type = record.spectral_type if record else None
        reference = reference_flux(star, spectral_type, wavelengths, _resolving_power(obs))
        airmass = float(atmosphere["airmass"])
        tau_applied = float(atmosphere["tau"])
        alpha = float(atmosphere.get("alpha", DEFAULT_ALPHA))
        fit = fit_aerosols(wavelengths, flux, reference.flux, airmass, alpha)
        tau = tau_applied + fit.dtau
        start = Time(header["DATE-OBS"], format="isot", scale="utc")
        end = Time(header["DATE-END"], format="isot", scale="utc")
        middle = (start + (end - start) / 2).to_datetime(timezone=timezone.utc)
        cams, cams_time = (None, None)
        if SUBPLUGIN_PARAMS.get("aerosol_depth", {}).get("cams", False):
            cams, cams_time = await cams_aod(middle)
        values = {
            "tau": round(tau, 4), "error": round(fit.error, 4), "rms_mag": round(fit.rms, 4),
            "reference": reference.kind, "reference_label": reference.label, "airmass": round(airmass, 4),
            "tau_applied": tau_applied, "cams_aod": cams, "cams_time": cams_time,
        }
        obs.reduction_data["aerosol_depth"] = {**values, "spectral_type": spectral_type, "alpha": alpha}
        await db_insert_aerosol_depth({
            **values, "observation_id": obs.id, "session_id": obs.session_id,
            "measured_at": middle.isoformat(), "star": star, "method_version": METHOD_VERSION,
        })
        kind = "CALSPEC" if reference.kind == "calspec" else f"template {reference.label}"
        source = atmosphere.get("tau_source", "config")
        cams_text = f"; CAMS AOD {cams:.2f}" if cams is not None else ""
        log.info(
            f"[AEROSOL_DEPTH] Aerosol depth for {name}: tau {tau:.3f} ± {fit.error:.3f} ({kind}, X {airmass:.2f}, "
            f"{fit.bins} bins, rms {fit.rms:.3f} mag); applied {tau_applied:g} ({source}){cams_text}"
        )
