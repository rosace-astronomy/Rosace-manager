"""
Tests for the ATMOSPHERE sub-plugin (AtmospherePlugin), on synthetic spectra.
Run: pytest plugins/reduction_plugins/atmosphere/test_atmosphere.py -v
"""

from datetime import datetime, timezone

import numpy as np
import pytest
from astropy.io import fits

from rosace.astro_math import altitude_deg
from rosace.models import Observation
from rosace.plugins.reduction_plugins.atmosphere import atmosphere as module
from rosace.plugins.reduction_plugins.atmosphere.atmosphere import (
    AtmospherePlugin,
    airmass,
    extinction,
    pressure_hpa,
)

SUB = "Vega_0e37017f"
WAVELENGTHS = 3750.0 + 5.0 * np.arange(751)          # 3750 to 7500 A
DATE_OBS, DATE_END = "2026-12-14T21:00:00.000", "2026-12-14T21:10:00.000"
VEGA = {"name": "* alf Lyr", "ra": 279.2347, "dec": 38.7837}


def _setup(tmp_path, monkeypatch, params, target=VEGA):
    (tmp_path / SUB).mkdir()
    header = fits.Header()
    header["CRVAL1"], header["CDELT1"], header["CRPIX1"] = 3750.0, 5.0, 1
    header["DATE-OBS"], header["DATE-END"] = DATE_OBS, DATE_END
    fits.writeto(tmp_path / SUB / "Vega_response.fits", np.ones(WAVELENGTHS.size, dtype=np.float32), header)
    obs = Observation(id="0e37017f", created_at=datetime.now(timezone.utc), session_id="sess1234", obs_dir=str(tmp_path))
    obs.scheduler_data["queried_name"] = "Vega"
    obs.scheduler_data["target"] = target
    obs.reduction_data["response_target_spectrum"] = f"{SUB}/Vega_response.fits"
    monkeypatch.setattr(module, "SUBPLUGIN_PARAMS", {"atmosphere": params} if params is not None else {})
    monkeypatch.setattr(module, "SITE_LATITUDE_DEG", 45.0)
    monkeypatch.setattr(module, "SITE_LONGITUDE_DEG", 6.0)
    monkeypatch.setattr(module, "SITE_ELEVATION_M", 900.0)
    return obs


class TestFormulas:

    def test_pressure_and_airmass(self):
        assert pressure_hpa(0.0) == pytest.approx(1013.25)
        assert pressure_hpa(900.0) == pytest.approx(910.7, abs=0.5)
        assert airmass(90.0) == pytest.approx(1.0, abs=1e-3)
        assert airmass(30.0) == pytest.approx(1.995, abs=0.01)

    def test_extinction_decreases_to_the_red(self):
        k = extinction(np.array([4000.0, 5500.0, 7200.0]), 910.0, 0.08, 1.3, 300.0)
        assert k[0] > k[1] > k[2] > 0
        # Rayleigh + ozone + aerosols, relative to 6650 A, as in the 2026-12-15 analysis
        ref = extinction(np.array([6650.0]), 910.0, 0.0, 1.3, 300.0)[0]
        assert extinction(np.array([4000.0]), 910.0, 0.0, 1.3, 300.0)[0] - ref == pytest.approx(0.299, abs=0.01)


class TestAtmospherePlugin:

    async def test_flat_spectrum_multiplied_by_extinction(self, tmp_path, monkeypatch):
        obs = _setup(tmp_path, monkeypatch, {"tau": 0.08})

        result = await AtmospherePlugin().execute(obs)

        data, header = fits.getdata(tmp_path / result.reduction_data["atmosphere_target_spectrum"], header=True)
        middle = datetime(2026, 12, 14, 21, 5, tzinfo=timezone.utc)
        x = airmass(altitude_deg(VEGA["ra"], VEGA["dec"], 45.0, 6.0, middle))
        expected = 10 ** (0.4 * x * extinction(WAVELENGTHS, pressure_hpa(900.0), 0.08, 1.3, 300.0))
        assert data == pytest.approx(expected, rel=1e-5)
        assert result.reduction_data["atmosphere"]["airmass"] == pytest.approx(x, abs=1e-3)
        assert result.reduction_data["atmosphere"]["tau"] == 0.08
        assert any("Atmospheric extinction removed" in str(c) for c in header["COMMENT"])
        assert result.reduction_data["atmosphere_target_spectrum"] == f"{SUB}/Vega_response_atmo.fits"

    async def test_missing_tau_is_an_error(self, tmp_path, monkeypatch):
        obs = _setup(tmp_path, monkeypatch, None)
        with pytest.raises(RuntimeError, match="tau"):
            await AtmospherePlugin().execute(obs)

    async def test_target_below_horizon_is_an_error(self, tmp_path, monkeypatch):
        # Dec -80 never rises at latitude 45
        obs = _setup(tmp_path, monkeypatch, {"tau": 0.08}, target={"name": "x", "ra": 0.0, "dec": -80.0})
        with pytest.raises(RuntimeError, match="altitude"):
            await AtmospherePlugin().execute(obs)


class TestTauSource:
    """tau_source: the configuration's tau, or the night's last plausible measurement."""

    MIDDLE_BEFORE = "2026-12-14T20:00:00+00:00"   # before this observation's middle (21:05)

    def _measurement(self, tau, reference="calspec", at=MIDDLE_BEFORE, error=0.01, obs_id="ref00001"):
        return {"observation_id": obs_id, "star": "*  10 Lac", "reference": reference,
                "measured_at": at, "tau": tau, "error": error}

    def _patch_db(self, monkeypatch, rows):
        seen = {}

        async def fake(since, until):
            seen["since"], seen["until"] = since, until
            return [r for r in rows if since <= r["measured_at"] < until]
        monkeypatch.setattr(module, "db_get_aerosol_depths", fake)
        return seen

    async def test_config_never_reads_the_database(self, tmp_path, monkeypatch):
        obs = _setup(tmp_path, monkeypatch, {"tau": 0.08})

        async def fail(*_):
            raise AssertionError("database read with tau_source config")
        monkeypatch.setattr(module, "db_get_aerosol_depths", fail)
        await AtmospherePlugin().execute(obs)
        casier = obs.reduction_data["atmosphere"]
        assert casier["tau"] == 0.08 and casier["tau_source"] == "config" and casier["tau_from_observation"] is None

    async def test_measured_takes_the_latest_calspec_before_the_observation(self, tmp_path, monkeypatch):
        obs = _setup(tmp_path, monkeypatch, {"tau": 0.08, "tau_source": "measured"})
        seen = self._patch_db(monkeypatch, [
            self._measurement(0.02, at="2026-12-14T18:00:00+00:00", obs_id="early"),
            self._measurement(0.11, reference="template", at="2026-12-14T20:30:00+00:00", obs_id="tmpl"),
            self._measurement(0.04, at="2026-12-14T20:00:00+00:00", obs_id="last"),
            self._measurement(0.30, at="2026-12-14T22:00:00+00:00", obs_id="later"),
        ])
        await AtmospherePlugin().execute(obs)
        casier = obs.reduction_data["atmosphere"]
        assert casier["tau"] == 0.04 and casier["tau_from_observation"] == "last"
        assert seen["until"].startswith("2026-12-14T21:05")
        header = fits.getheader(tmp_path / obs.reduction_data["atmosphere_target_spectrum"])
        assert any("measured on 10 Lac (calspec), 20:00 UT" in str(c) for c in header["COMMENT"])

    async def test_template_when_no_calspec_then_config(self, tmp_path, monkeypatch):
        obs = _setup(tmp_path, monkeypatch, {"tau": 0.08, "tau_source": "measured"})
        self._patch_db(monkeypatch, [self._measurement(0.03, reference="template", obs_id="tmpl")])
        await AtmospherePlugin().execute(obs)
        assert obs.reduction_data["atmosphere"]["tau"] == 0.03
        (tmp_path / "second").mkdir()
        obs = _setup(tmp_path / "second", monkeypatch, {"tau": 0.08, "tau_source": "measured"})
        self._patch_db(monkeypatch, [])
        await AtmospherePlugin().execute(obs)
        assert obs.reduction_data["atmosphere"]["tau"] == 0.08
        assert obs.reduction_data["atmosphere"]["tau_from_observation"] is None

    async def test_implausible_measurements_are_ignored(self, tmp_path, monkeypatch):
        obs = _setup(tmp_path, monkeypatch, {"tau": 0.08, "tau_source": "measured"})
        self._patch_db(monkeypatch, [
            self._measurement(0.05, obs_id="good", at="2026-12-14T19:00:00+00:00"),
            self._measurement(-0.13, obs_id="negative", at="2026-12-14T19:30:00+00:00"),
            self._measurement(0.06, error=0.2, obs_id="noisy", at="2026-12-14T19:45:00+00:00"),
        ])
        await AtmospherePlugin().execute(obs)
        assert obs.reduction_data["atmosphere"]["tau_from_observation"] == "good"

    async def test_unknown_source_is_an_error(self, tmp_path, monkeypatch):
        obs = _setup(tmp_path, monkeypatch, {"tau": 0.08, "tau_source": "online"})
        with pytest.raises(RuntimeError, match="tau_source"):
            await AtmospherePlugin().execute(obs)
