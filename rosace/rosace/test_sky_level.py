"""Tests for sky_level.py: the sky level of a guide image, on synthetic frames."""

from datetime import datetime, timezone

import numpy as np
import pytest
from astropy.io import fits

from rosace import sky_level as module
from rosace.sky_level import indicator, measure_attempt, measure_background, setup_matches

SAMPLING = 2.69
SETUP = {"camera": "QHY CCD QHY5III174M-4c7", "gain": 10, "offset": 10, "binning": 1}
SHAPE = (400, 600)


def _header(**cards):
    h = fits.Header({"EXPTIME": 10.0, "DATE-OBS": "2026-12-24T21:00:00.000", "INSTRUME": SETUP["camera"],
                     "GAIN": 10.0, "OFFSET": 10.0, "XBINNING": 1})
    h.update(cards)
    return h


def _frames(sky_adu, dark_level=190, seed=1, quantum=16, stars=True):
    """A dark median (constant + its own noise, ~10 ADU for 7 frames) and a raw
    frame = dark level + sky + noise, both quantized to `quantum` ADU like the
    12-bit sensor, with a few stars."""
    rng = np.random.default_rng(seed)
    dark = np.round((dark_level + rng.normal(0, 10, SHAPE)) / quantum) * quantum
    raw = dark_level + sky_adu + rng.normal(0, 23, SHAPE)
    if stars:
        for y, x in rng.integers(80, 320, size=(30, 2)):
            raw[y - 2:y + 3, x - 2:x + 3] += 3000
    raw = np.round(raw / quantum) * quantum
    return raw.astype(np.uint16), dark.astype(np.uint16)


class TestMeasure:
    def test_finds_a_faint_sky_despite_the_16_adu_steps(self):
        raw, dark = _frames(28.0)
        result = measure_background(raw, dark, _header(), _header(), None, SAMPLING)
        assert result.mean_adu == pytest.approx(28.0, rel=0.05)
        assert result.rate == pytest.approx(28.0 / 10 / SAMPLING ** 2, rel=0.05)
        assert result.temp_source is None and result.correction_adu is None

    def test_temperature_correction_prefers_the_environment_sensor(self):
        raw, dark = _frames(28.0)
        image = _header(**{"ENV-TEMP": 10.0, "FOCUSTEM": 11.0})
        dark_h = _header(**{"ENV-TEMP": 13.0, "FOCUSTEM": 15.0})
        result = measure_background(raw, dark, image, dark_h, 0.14, SAMPLING)
        assert result.temp_source == "env"
        assert result.correction_adu == pytest.approx(0.14 * 10 * 3.0)
        assert result.rate == pytest.approx((result.mean_adu + 4.2) / 10 / SAMPLING ** 2)

    def test_focuser_temperature_when_the_dark_has_no_environment_card(self):
        raw, dark = _frames(28.0)
        result = measure_background(raw, dark, _header(**{"ENV-TEMP": 10.0, "FOCUSTEM": 11.0}),
                                    _header(FOCUSTEM=12.0), 0.14, SAMPLING)
        assert result.temp_source == "focuser" and result.correction_adu == pytest.approx(1.4)

    def test_no_common_temperature_no_correction(self):
        raw, dark = _frames(28.0)
        result = measure_background(raw, dark, _header(**{"ENV-TEMP": 10.0}), _header(FOCUSTEM=12.0), 0.14, SAMPLING)
        assert result.temp_source is None and result.correction_adu is None


class TestIndicator:
    def test_magnitudes_against_the_perfect_sky(self):
        ratio, dmag = indicator(3.8, 0.38)
        assert ratio == pytest.approx(10.0) and dmag == pytest.approx(2.5)
        assert indicator(0.38, 0.38) == (pytest.approx(1.0), pytest.approx(0.0))

    def test_no_reference_or_non_positive_level(self):
        assert indicator(0.4, None) == (None, None)
        assert indicator(-0.01, 0.38) == (None, None)

    def test_setup_must_match(self):
        assert setup_matches(_header(), SETUP)
        assert not setup_matches(_header(GAIN=20.0), SETUP)
        assert not setup_matches(_header(INSTRUME="ZWO ASI120MM"), SETUP)
        assert setup_matches(_header(GAIN=20.0), None)


def _utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


class TestAttempt:
    """measure_attempt(): the image and dark of a failed acquisition."""

    @pytest.fixture
    def night(self, tmp_path, monkeypatch):
        monkeypatch.setattr(module, "SUBPLUGIN_PARAMS",
                            {"guiding": {"exposure_seconds": 10, "sampling_arcsec": SAMPLING}})

        def add(prefix, stamp, sky, **cards):
            raw, dark = _frames(sky)
            data = dark if prefix.startswith("GUIDINGDARK") else raw
            suffix = "_median" if prefix.startswith("GUIDINGDARK") else ""
            iso = datetime.strptime(stamp, "%Y%m%d_%H%M%S").isoformat()
            fits.writeto(tmp_path / f"{prefix}_{stamp}{suffix}.fits", data, _header(**{"DATE-OBS": iso, **cards}))
        add("GUIDINGDARK_7x10s", "20261224_200000", 0)
        return tmp_path, add

    def test_last_normal_image_of_the_attempt(self, night):
        directory, add = night
        add("GUIDING_RAW_Vega_10s", "20261224_210010", 100)
        add("GUIDING_RAW_Vega_10s", "20261224_210040", 200)
        add("GUIDING_RAW_Vega_0_01s", "20261224_210050", 900, EXPTIME=0.01)   # the lamp-lit slit
        add("GUIDING_RAW_Deneb_10s", "20261224_210500", 900)                  # the next attempt
        at, rate = measure_attempt(directory, _utc("2026-12-24T21:00:10.900"), _utc("2026-12-24T21:04:00"))
        assert at == _utc("2026-12-24T21:00:45")
        assert rate == pytest.approx(200 / 10 / SAMPLING ** 2, rel=0.05)

    def test_no_image_or_no_earlier_dark(self, night):
        directory, add = night
        window = _utc("2026-12-24T21:00:00"), _utc("2026-12-24T21:04:00")
        assert measure_attempt(directory, *window) is None
        add("GUIDING_RAW_Vega_10s", "20261224_190010", 100)   # before the dark
        assert measure_attempt(directory, _utc("2026-12-24T19:00:00"), _utc("2026-12-24T19:04:00")) is None
