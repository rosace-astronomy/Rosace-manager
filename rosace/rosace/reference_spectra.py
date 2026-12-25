"""
Reference spectra of the reference stars (data/reference_spectra/, built by
scripts/build_reference_spectra.py): the CALSPEC spectrum (absolute flux) of
a star that has one, otherwise the Pickles dwarf template nearest to its
spectral type (a typical spectrum, which does not know the star's own
colour).

Core module shared by the a0v_scheduler planner (CALSPEC stars first) and the
aerosol_depth reduction step (its comparison spectrum), so that neither plugin
family imports the other.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

DATA_DIR = Path(__file__).resolve().parent / "data" / "reference_spectra"
DEFAULT_TEMPLATE = "A0V"
_TYPE_RANK = {"O": 0, "B": 10, "A": 20, "F": 30}


@dataclass(frozen=True)
class Reference:
    """A reference spectrum, at the requested resolution, on the requested grid."""
    flux: np.ndarray
    kind: str    # "calspec" or "template"
    label: str   # e.g. "CALSPEC 10lac_stis_008", "Pickles A0V"


def _normalise(name: str) -> str:
    return " ".join(str(name).split())


@lru_cache(maxsize=1)
def _index() -> dict[tuple[str, str], tuple[str, str]]:
    """(kind, key) -> (file, label), keys with whitespace collapsed."""
    with open(DATA_DIR / "index.csv", newline="") as f:
        return {(row["kind"], _normalise(row["key"])): (row["file"], row["label"]) for row in csv.DictReader(f)}


def is_calspec(star_name: str | None) -> bool:
    """True when the star (Simbad main identifier) has a CALSPEC spectrum."""
    return star_name is not None and ("calspec", _normalise(star_name)) in _index()


def _type_rank(spectral_type: str | None) -> float | None:
    m = re.match(r"\s*([OBAF])(\d(?:\.\d)?)", spectral_type or "")
    return _TYPE_RANK[m.group(1)] + float(m.group(2)) if m else None


def template_for(spectral_type: str | None) -> str:
    """The Pickles template (its spectral type) nearest to a spectral type."""
    templates = [key for kind, key in _index() if kind == "template"]
    rank = _type_rank(spectral_type)
    if rank is None:
        return DEFAULT_TEMPLATE
    return min(templates, key=lambda key: (abs(_type_rank(key) - rank), key))


@lru_cache(maxsize=32)
def _read(file: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    data = np.loadtxt(DATA_DIR / file, delimiter=",", comments="#", skiprows=3)
    return data[:, 0], data[:, 1], data[:, 2]


def degrade(wave: np.ndarray, flux: np.ndarray, own_fwhm: np.ndarray, resolving_power: float) -> tuple[np.ndarray, np.ndarray]:
    """Convolves a spectrum to a resolving power (Gaussian, constant width in
    ln lambda, its own resolution taken away). Returns (grid, flux) on a
    regular ln-lambda grid, 8 points per resolution element."""
    step = 1.0 / (resolving_power * 8)
    grid = np.exp(np.arange(np.log(wave[0]), np.log(wave[-1]), step))
    f = np.interp(grid, wave, flux)
    own = np.median(np.interp(grid, wave, own_fwhm) / grid)
    extra = np.sqrt(max((1.0 / resolving_power) ** 2 - own ** 2, 0.0))
    sigma = extra / 2.3548 / step
    if sigma > 0.1:
        half = int(np.ceil(4 * sigma))
        kernel = np.exp(-0.5 * (np.arange(-half, half + 1) / sigma) ** 2)
        f = np.convolve(np.pad(f, half, mode="edge"), kernel / kernel.sum(), mode="valid")
    return grid, f


def reference_flux(star_name: str | None, spectral_type: str | None, wavelengths: np.ndarray,
                   resolving_power: float) -> Reference:
    """The star's reference spectrum at the given resolving power, on the
    given wavelengths (A, air; the references are in air too to within
    the ~1 A that matters at this resolution): its CALSPEC spectrum when it
    has one, otherwise the nearest Pickles template."""
    if is_calspec(star_name):
        file, label = _index()[("calspec", _normalise(star_name))]
        kind = "calspec"
    else:
        file, label = _index()[("template", template_for(spectral_type))]
        kind = "template"
    wave, flux, fwhm = _read(file)
    grid, smoothed = degrade(wave, flux, fwhm, resolving_power)
    return Reference(np.interp(wavelengths, grid, smoothed, left=np.nan, right=np.nan), kind, label)
