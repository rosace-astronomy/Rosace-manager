"""
Tests for the AEROSOL_DEPTH sub-plugin (AerosolDepthPlugin), on synthetic spectra.
Run: pytest plugins/reduction_plugins/aerosol_depth/test_aerosol_depth.py -v
"""

from datetime import datetime, timezone

import httpx
import numpy as np
import pytest
from astropy.io import fits

from rosace.models import Observation
from rosace.plugins.reduction_plugins.aerosol_depth import aerosol_depth as module
from rosace.plugins.reduction_plugins.aerosol_depth.aerosol_depth import (
    AerosolDepthPlugin,
    AerosolFitError,
    aerosol_shape,
    cams_aod,
    fit_aerosols,
)
from rosace.reference_spectra import reference_flux
from rosace.targets import Star

SUB = "lac10_0e37017f"
WAVE = 3750.0 + 3.5 * np.arange(1072)          # 3750 to 7499 A
DATE_OBS, DATE_END = "2026-12-24T17:30:00.000", "2026-12-24T17:34:00.000"
LAC10 = {"name": "*  10 Lac", "ra": 338.96, "dec": 39.05}
CAND = {"name": "* c And", "ra": 352.3, "dec": 47.4}


def corrected_spectrum(star, sptype, airmass, tau_true, tau_applied, scale=3.2e7):
    """What the atmosphere step leaves: the reference with the aerosols
    tau_true - tau_applied still in it."""
    ref = reference_flux(star, sptype, WAVE, 600.0).flux
    return scale * ref * 10 ** (-0.4 * airmass * (tau_true - tau_applied) * aerosol_shape(WAVE, 1.3))


def _setup(tmp_path, monkeypatch, target=LAC10, sptype="O9V", tau_true=0.03, cams=False, flux=None):
    (tmp_path / SUB).mkdir()
    header = fits.Header()
    header["CRVAL1"], header["CDELT1"], header["CRPIX1"] = WAVE[0], 3.5, 1
    header["DATE-OBS"], header["DATE-END"] = DATE_OBS, DATE_END
    data = corrected_spectrum(target["name"], sptype, 1.4, tau_true, 0.08) if flux is None else flux
    fits.writeto(tmp_path / SUB / "lac10_atmo.fits", data.astype(np.float32), header)
    obs = Observation(id="0e37017f", created_at=datetime.now(timezone.utc), session_id="sess1234", obs_dir=str(tmp_path))
    obs.scheduler_data["queried_name"] = "10 Lac"
    obs.scheduler_data["target"] = target
    obs.reduction_data["atmosphere_target_spectrum"] = f"{SUB}/lac10_atmo.fits"
    obs.reduction_data["atmosphere"] = {"airmass": 1.4, "tau": 0.08, "alpha": 1.3, "tau_source": "config"}
    obs.reduction_data["dispersion_law"] = {"resolving_power": 600.0}
    monkeypatch.setattr(module, "SUBPLUGIN_PARAMS", {"aerosol_depth": {"cams": cams}})
    rows = []

    async def insert(measurement):
        rows.append(measurement)

    async def star(name):
        return Star(id=1, name=name, ra=0.0, dec=0.0, spectral_type=sptype)
    monkeypatch.setattr(module, "db_insert_aerosol_depth", insert)
    monkeypatch.setattr(module, "star_get_by_name", star)
    return obs, rows


class TestFit:

    @pytest.mark.parametrize("star, sptype", [("*  10 Lac", "O9V"), ("* c And", "A0V")])
    def test_finds_the_aerosols_left(self, star, sptype):
        ref = reference_flux(star, sptype, WAVE, 600.0).flux
        flux = corrected_spectrum(star, sptype, 1.4, 0.03, 0.08)
        fit = fit_aerosols(WAVE, flux, ref, 1.4, 1.3)
        assert fit.dtau == pytest.approx(-0.05, abs=0.005)
        assert fit.rms < 0.005 and fit.bins >= 50
        assert np.allclose(fit.model, fit.medians, atol=0.01)

    def test_too_few_bins_is_an_error(self):
        ref = reference_flux("*  10 Lac", "O9V", WAVE, 600.0).flux
        flux = np.zeros_like(ref)
        flux[:100] = ref[:100]
        with pytest.raises(AerosolFitError):
            fit_aerosols(WAVE, flux, ref, 1.4, 1.3)


class TestPlugin:

    async def test_calspec_measurement_recorded(self, tmp_path, monkeypatch):
        obs, rows = _setup(tmp_path, monkeypatch)
        await AerosolDepthPlugin().execute(obs)
        casier = obs.reduction_data["aerosol_depth"]
        assert casier["tau"] == pytest.approx(0.03, abs=0.005)
        assert casier["reference"] == "calspec" and casier["cams_aod"] is None
        assert len(rows) == 1
        row = rows[0]
        assert row["observation_id"] == "0e37017f" and row["session_id"] == "sess1234"
        assert row["star"] == "*  10 Lac" and row["measured_at"].startswith("2026-12-24T17:32:00")
        assert row["method_version"] == module.METHOD_VERSION and row["tau_applied"] == 0.08
        assert casier["spectral_type"] == "O9V" and casier["alpha"] == 1.3

    async def test_refit_draws_the_same_fit_again(self, tmp_path, monkeypatch):
        obs, rows = _setup(tmp_path, monkeypatch)
        await AerosolDepthPlugin().execute(obs)
        fit = module.refit(obs)
        assert obs.reduction_data["aerosol_depth"]["tau"] == pytest.approx(0.08 + fit.dtau, abs=1e-4)
        assert fit.centres.size == fit.medians.size == fit.model.size

    async def test_template_measurement_for_a_plain_a0v(self, tmp_path, monkeypatch):
        obs, rows = _setup(tmp_path, monkeypatch, target=CAND, sptype="A0V", tau_true=0.10)
        await AerosolDepthPlugin().execute(obs)
        assert rows[0]["reference"] == "template" and rows[0]["reference_label"] == "Pickles A0V"
        assert rows[0]["tau"] == pytest.approx(0.10, abs=0.005)

    async def test_cams_value_recorded_when_enabled(self, tmp_path, monkeypatch):
        obs, rows = _setup(tmp_path, monkeypatch, cams=True)

        async def fake(at):
            return 0.04, "2026-12-24T18:00:00+00:00"
        monkeypatch.setattr(module, "cams_aod", fake)
        await AerosolDepthPlugin().execute(obs)
        assert rows[0]["cams_aod"] == 0.04 and rows[0]["cams_time"].startswith("2026-12-24T18")

    async def test_missing_input_is_never_blocking(self, tmp_path, monkeypatch, caplog):
        obs, rows = _setup(tmp_path, monkeypatch)
        del obs.reduction_data["atmosphere"]
        await AerosolDepthPlugin().execute(obs)
        assert not rows and "aerosol_depth" not in obs.reduction_data
        assert "No aerosol depth measured" in caplog.text

    async def test_unusable_spectrum_is_never_blocking(self, tmp_path, monkeypatch, caplog):
        obs, rows = _setup(tmp_path, monkeypatch, flux=np.zeros(WAVE.size))
        await AerosolDepthPlugin().execute(obs)
        assert not rows and "No aerosol depth measured" in caplog.text


class TestCams:

    def _patch(self, monkeypatch, handler):
        real = httpx.AsyncClient
        monkeypatch.setattr(module.httpx, "AsyncClient",
                            lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
        monkeypatch.setattr(module, "SITE_LATITUDE_DEG", 45.2345)
        monkeypatch.setattr(module, "SITE_LONGITUDE_DEG", 5.8765)

    async def test_nearest_hour_and_rounded_position(self, monkeypatch):
        seen = {}

        def handler(request):
            seen.update(request.url.params)
            return httpx.Response(200, json={"hourly": {
                "time": ["2026-12-24T17:00", "2026-12-24T18:00", "2026-12-24T19:00"],
                "aerosol_optical_depth": [0.03, 0.05, None]}})
        self._patch(monkeypatch, handler)
        value, hour = await cams_aod(datetime(2026, 12, 24, 17, 40, tzinfo=timezone.utc))
        assert value == 0.05 and hour.startswith("2026-12-24T18:00")
        assert seen["latitude"] == "45.2" and seen["longitude"] == "5.9"

    async def test_failure_gives_nothing(self, monkeypatch, caplog):
        self._patch(monkeypatch, lambda request: httpx.Response(500))
        assert await cams_aod(datetime(2026, 12, 24, 17, 40, tzinfo=timezone.utc)) == (None, None)
        assert "CAMS aerosol optical depth not available" in caplog.text

    async def test_no_value_near_the_observation(self, monkeypatch):
        self._patch(monkeypatch, lambda request: httpx.Response(200, json={"hourly": {
            "time": ["2026-12-24T10:00"], "aerosol_optical_depth": [0.03]}}))
        assert await cams_aod(datetime(2026, 12, 24, 17, 40, tzinfo=timezone.utc)) == (None, None)
