"""Tests for the sky_background reduction step, on synthetic guide images."""

import logging
from datetime import datetime, timezone

import numpy as np
import pytest
from astropy.io import fits

from rosace.models import Observation, Target
from rosace.plugins.reduction_plugins.sky_background import sky_background as module
from rosace.plugins.reduction_plugins.sky_background.sky_background import (
    SkyBackgroundPlugin, indicator, measure_background, setup_matches,
)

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


def _setup(tmp_path, monkeypatch, params=None, images=("stop_phd2_guiding", "focus")):
    raw, dark = _frames(28.0)
    fits.writeto(tmp_path / "GUIDINGDARK_7x10s_median.fits", dark, _header(FOCUSTEM=12.0))
    obs = Observation(id="obs1", created_at=datetime(2026, 12, 24, 20, 50, tzinfo=timezone.utc),
                      session_id="s1", obs_dir=str(tmp_path))
    obs.scheduler_data = {"target": Target(name="* 10 Lac", ra=339.815, dec=39.05), "queried_name": "10 Lac"}
    obs.sequencer_data["guiding_dark_acquisition"] = {"median_dark_file": "GUIDINGDARK_7x10s_median.fits"}
    for i, casier in enumerate(images):
        name = f"GUIDING_10_Lac_10s_2026122{i}.fits"
        fits.writeto(tmp_path / ("GUIDING_RAW_" + name[len("GUIDING_"):]), raw, _header(FOCUSTEM=11.0))
        obs.sequencer_data[casier] = {"guide_image": name}
    rows = []

    async def insert(row):
        rows.append(row)
    monkeypatch.setattr(module, "db_insert_sky_background", insert)
    monkeypatch.setattr(module, "SUBPLUGIN_PARAMS", {
        "guiding": {"sampling_arcsec": SAMPLING},
        "sky_background": params if params is not None else {
            "reference_adu_s_arcsec2": 0.38, "temperature_coefficient_adu_s_c": 0.14, "reference_setup": SETUP},
    })
    return obs, rows


class TestPlugin:
    async def test_measures_both_images_and_fills_the_casier(self, tmp_path, monkeypatch, caplog):
        obs, rows = _setup(tmp_path, monkeypatch)
        with caplog.at_level(logging.INFO):
            await SkyBackgroundPlugin().execute(obs)
        assert [r["role"] for r in rows] == ["end", "after_settle"]
        row = rows[0]
        assert row["temp_source"] == "focuser" and row["correction_adu"] == pytest.approx(1.4)
        assert row["reference_rate"] == 0.38 and row["dmag"] is not None and row["method_version"] == 1
        assert -90 <= row["sun_alt_deg"] <= 90 and 0 <= row["moon_illumination"] <= 1
        casier = obs.reduction_data["sky_background"]
        assert casier["dmag"] == row["dmag"] and casier["reference"] == 0.38 and len(casier["images"]) == 2
        assert "Sky background for 10 Lac: end +" in caplog.text and "perfect sky 0.38" in caplog.text

    async def test_rows_have_every_column(self, tmp_path, monkeypatch):
        from rosace.database import SKY_BACKGROUND_COLUMNS
        obs, rows = _setup(tmp_path, monkeypatch)
        await SkyBackgroundPlugin().execute(obs)
        assert set(rows[0]) == set(SKY_BACKGROUND_COLUMNS)

    async def test_other_setup_level_without_indicator(self, tmp_path, monkeypatch, caplog):
        obs, rows = _setup(tmp_path, monkeypatch, params={
            "reference_adu_s_arcsec2": 0.38, "reference_setup": {**SETUP, "gain": 20}})
        with caplog.at_level(logging.WARNING):
            await SkyBackgroundPlugin().execute(obs)
        assert rows and rows[0]["dmag"] is None and rows[0]["reference_rate"] is None
        assert "is not the one the perfect-sky reference was measured for" in caplog.text

    async def test_no_reference_level_only(self, tmp_path, monkeypatch, caplog):
        obs, rows = _setup(tmp_path, monkeypatch, params={})
        with caplog.at_level(logging.INFO):
            await SkyBackgroundPlugin().execute(obs)
        assert rows[0]["dmag"] is None and rows[0]["correction_adu"] is None
        assert "no perfect-sky reference in the configuration" in caplog.text

    async def test_missing_image_or_dark_never_blocks(self, tmp_path, monkeypatch, caplog):
        obs, rows = _setup(tmp_path, monkeypatch, images=("stop_phd2_guiding",))
        obs.sequencer_data["focus"] = {"guide_image": "GUIDING_missing.fits"}
        await SkyBackgroundPlugin().execute(obs)
        assert [r["role"] for r in rows] == ["end"]
        assert "GUIDING_missing.fits not measured" in caplog.text
        obs.sequencer_data.pop("guiding_dark_acquisition")
        rows.clear()
        await SkyBackgroundPlugin().execute(obs)
        assert rows == [] and "No sky background measured" in caplog.text
