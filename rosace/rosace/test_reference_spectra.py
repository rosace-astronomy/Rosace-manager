"""
Tests for reference_spectra.py (the reference stars' comparison spectra).
Run: pytest rosace/test_reference_spectra.py -v
"""

import numpy as np
import pytest

from rosace.reference_spectra import degrade, is_calspec, reference_flux, template_for

WAVE = np.arange(3800.0, 7400.0, 3.5)


class TestIndex:

    @pytest.mark.parametrize("name", ["*  10 Lac", "* 10 Lac", "* alf Lyr", "HD 172728", "* ksi02 Cet"])
    def test_calspec_stars_whatever_the_spacing(self, name):
        assert is_calspec(name)

    @pytest.mark.parametrize("name", ["* c And", "HD  29526", "", None])
    def test_other_stars(self, name):
        assert not is_calspec(name)


class TestTemplateChoice:

    @pytest.mark.parametrize("sptype, template", [
        ("A0V", "A0V"), ("A0Vn", "A0V"), ("A0IV-Vnn", "A0V"), ("B9.5V", "A0V"), ("B9III", "B9V"),
        ("A1Van", "A0V"), ("A2V", "A2V"), ("B8V", "B8V"), (None, "A0V"), ("", "A0V"), ("unknown", "A0V"),
    ])
    def test_nearest_dwarf(self, sptype, template):
        assert template_for(sptype) == template


class TestReferenceFlux:

    def test_calspec_reference_on_the_grid(self):
        ref = reference_flux("*  10 Lac", "O9V", WAVE, 600.0)
        assert ref.kind == "calspec" and "10lac" in ref.label
        assert ref.flux.shape == WAVE.shape and np.all(np.isfinite(ref.flux)) and np.all(ref.flux > 0)

    def test_template_for_a_star_without_calspec(self):
        ref = reference_flux("* c And", "A0V", WAVE, 600.0)
        assert ref.kind == "template" and ref.label == "Pickles A0V"
        assert np.all(ref.flux > 0)

    def test_outside_the_reference_is_nan(self):
        ref = reference_flux("* c And", "A0V", np.array([3000.0, 5000.0, 9000.0]), 600.0)
        assert np.isnan(ref.flux[0]) and np.isfinite(ref.flux[1]) and np.isnan(ref.flux[2])


class TestDegrade:

    def test_a_narrow_line_is_widened_to_the_resolving_power(self):
        wave = np.arange(5000.0, 6000.0, 0.2)
        sigma = 2.0 / 2.3548                                   # a resolved line, FWHM 2 A
        flux = 1.0 - 0.5 * np.exp(-0.5 * ((wave - 5500.0) / sigma) ** 2)
        grid, smoothed = degrade(wave, flux, np.full_like(wave, 2.0), 500.0)
        depth = 1.0 - smoothed
        fine = np.arange(5400.0, 5600.0, 0.05)
        fwhm = (np.interp(fine, grid, depth) > depth.max() / 2).sum() * 0.05
        assert fwhm == pytest.approx(5500.0 / 500.0, rel=0.1)  # FWHM lambda / R, its own 2 A taken away
        width = 0.5 * sigma * np.sqrt(2 * np.pi)
        assert np.trapezoid(depth, grid) == pytest.approx(width, rel=0.05)   # equivalent width kept

    def test_a_coarser_spectrum_is_left_alone(self):
        wave = np.arange(5000.0, 6000.0, 1.0)
        flux = 1.0 + 0.1 * np.sin(wave / 3.0)
        grid, smoothed = degrade(wave, flux, np.full_like(wave, 50.0), 500.0)
        assert np.allclose(smoothed, np.interp(grid, wave, flux))
