"""
Builds rosace/rosace/data/reference_spectra/, the reference spectra the
aerosol_depth reduction step compares a reference star's spectrum with:
- the CALSPEC spectra (HST/STIS, absolute flux, STScI) of the reference
  stars of the A0V program that have one;
- the Pickles (1998) dwarf templates B8V to A3V, for the other A0V stars
  (a typical spectrum: the star's own colour is not known).

Reference data that never changes, committed with the code. Run by hand,
once, from the downloaded files (CALSPEC: https://www.stsci.edu/hst/instrumentation/reference-data-for-calibration-and-tools/astronomical-catalogs/calspec ;
Pickles: the "pickles_uk" library of the same site):

    python scripts/build_reference_spectra.py --calspec DIR --pickles DIR [--output DIR]

Each spectrum is kept between 3500 and 8000 A, at its own sampling, as a CSV
(wavelength in A, F_lambda, FWHM of its own resolution in A); index.csv
gives the star (Simbad main identifier) or the spectral type of each file.
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

import numpy as np
from astropy.io import fits

DEFAULT_OUTPUT = Path(__file__).resolve().parent.parent / "rosace" / "rosace" / "data" / "reference_spectra"
WAVE_MIN, WAVE_MAX = 3500.0, 8000.0
PICKLES_FWHM_A = 10.0

# Simbad main identifier -> CALSPEC file (without .fits)
CALSPEC = {
    "* alf Lyr": "alpha_lyr_stis_012",
    "*  10 Lac": "10lac_stis_008",
    "* del UMi": "delumi_stis_005",
    "* ksi02 Cet": "ksi2ceti_stis_008",
    "HD 172728": "hd172728_stis_004",
    "* eta UMa": "etauma_stis_008",
    "* lam Lep": "lamlep_stis_008",
    "HD 128998": "hd128998_stis_004",
    "* 109 Vir": "109vir_stis_005",
}
# Spectral type -> Pickles file (without .fits)
PICKLES = {
    "B8V": "pickles_uk_7",
    "B9V": "pickles_uk_8",
    "A0V": "pickles_uk_9",
    "A2V": "pickles_uk_10",
    "A3V": "pickles_uk_11",
}


def _write(path: Path, source: str, wave, flux, fwhm) -> None:
    sel = (wave >= WAVE_MIN) & (wave <= WAVE_MAX) & np.isfinite(flux)
    with open(path, "w", newline="") as f:
        f.write(f"# Source: {source}\n# wavelength_a, flux (F_lambda, arbitrary for templates), fwhm_a\n")
        writer = csv.writer(f)
        writer.writerow(["wavelength_a", "flux", "fwhm_a"])
        for w, fl, fw in zip(wave[sel], flux[sel], np.broadcast_to(fwhm, wave.shape)[sel]):
            writer.writerow([f"{w:.3f}", f"{fl:.6e}", f"{fw:.2f}"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--calspec", type=Path, required=True)
    parser.add_argument("--pickles", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    index = []
    for star, name in CALSPEC.items():
        d = fits.getdata(args.calspec / f"{name}.fits", 1)
        _write(args.output / f"{name}.csv", f"CALSPEC {name}.fits",
               d["WAVELENGTH"].astype(float), d["FLUX"].astype(float), d["FWHM"].astype(float))
        index.append(("calspec", star, f"{name}.csv", f"CALSPEC {name}"))
    for sptype, name in PICKLES.items():
        d = fits.getdata(args.pickles / f"{name}.fits", 1)
        _write(args.output / f"{name}.csv", f"Pickles {name}.fits ({sptype})",
               d["WAVELENGTH"].astype(float), d["FLUX"].astype(float), PICKLES_FWHM_A)
        index.append(("template", sptype, f"{name}.csv", f"Pickles {sptype}"))
    with open(args.output / "index.csv", "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["kind", "key", "file", "label"])
        writer.writerows(index)
    print(f"{len(index)} spectra written to {args.output}")


if __name__ == "__main__":
    main()
