"""
Tests for the POINTING_72ED sub-plugin (Pointing72edPlugin), indi backend.
capture_guide_image()/solve_wcs()/world_to_pixel() are all monkeypatched
here -- their own behavior is covered by acquisition_helpers' and
plate_solve_helper's own test files; these tests only cover this
sub-plugin's own orchestration: which arguments it passes to each of them,
in which order, and the pixel-correction math in between (the plate-solve
window included: capture_guide_image() returns a real, small FITS file).
slit_position()
is not patched: the real helper reads the default slit from
acquisition_helpers.SUBPLUGIN_PARAMS, patched below.
Launch: pytest plugins/sequencer_plugins/pointing_72ed/test_pointing_72ed.py -v
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from astropy.coordinates import SkyCoord
from astropy.io import fits

from rosace.hardware.errors import DeviceCommandError
from rosace.models import Observation, Target
from rosace.plugins.sequencer_plugins import acquisition_helpers
from rosace.plugins.sequencer_plugins.pointing_72ed import pointing_72ed
from rosace.plugins.sequencer_plugins.plate_solve_helper import PlateSolveError
from rosace.plugins.sequencer_plugins.pointing_72ed.pointing_72ed import (
    Pointing72edPlugin, _count_stars, _guide_zones, _to_phd2_roi, _window_bounds,
)

TARGET_NAME = "* alf Lyr"
QUERIED_NAME = "Vega"
TARGET_RA, TARGET_DEC = 279.23, 38.78
EXPOSURE_SECONDS = 0.3
SAMPLING_ARCSEC = 1.75
SLIT_X, SLIT_Y = 10.0, 12.0

TARGET_COORD = SkyCoord(ra=TARGET_RA, dec=TARGET_DEC, unit="deg", frame="icrs")
# The position slew_72ed aimed the mount at -- deliberately distinct from the target.
CORRECTED_RA, CORRECTED_DEC = TARGET_RA - 0.01, TARGET_DEC - 0.006

LOCK_X, LOCK_Y = 300.0, 250.0
TARGET_PIXEL_X, TARGET_PIXEL_Y = 15.0, 20.0  # distinct from SLIT_X/SLIT_Y, to exercise the residual

IMAGE_NAME = "GUIDING_Vega_0_30s_20260813_120010.fits"
# Guide image size: with the default window fraction (0.5) the window is a
# 30 px square, which the default slit (10, 12) puts at the image's corner --
# so window and full-image pixel positions coincide in the tests that don't
# look at the window itself.
IMAGE_WIDTH, IMAGE_HEIGHT = 80, 60


def _make_obs() -> Observation:
    obs = Observation(
        id="obs12345", created_at=datetime.now(timezone.utc), session_id="sess1234",
        obs_dir="/tmp/obsdir",
    )
    obs.scheduler_data["target"] = Target(name=TARGET_NAME, ra=TARGET_RA, dec=TARGET_DEC)
    obs.scheduler_data["queried_name"] = QUERIED_NAME
    obs.sequencer_data["slew_72ed"] = {
        "guide_image": "GUIDING_Vega_0_30s_20260813_120000.fits",
        "corrected_ra_deg": CORRECTED_RA, "corrected_dec_deg": CORRECTED_DEC,
    }
    obs.hardware["guiding_camera"] = AsyncMock()
    obs.hardware["spectroscope"] = AsyncMock()
    obs.hardware["phd2"] = AsyncMock()
    obs.hardware["phd2"].get_lock_position.return_value = (LOCK_X, LOCK_Y)
    return obs


@pytest.fixture(autouse=True)
def mock_dependencies(monkeypatch, tmp_path):
    image = tmp_path / IMAGE_NAME
    header = fits.Header()
    header["RA"], header["DEC"], header["OBJECT"] = CORRECTED_RA, CORRECTED_DEC, QUERIED_NAME
    data = np.arange(IMAGE_WIDTH * IMAGE_HEIGHT, dtype=np.uint16).reshape(IMAGE_HEIGHT, IMAGE_WIDTH)
    fits.writeto(image, data, header)
    capture_mock = AsyncMock(return_value=image)
    solve_wcs_mock = AsyncMock()
    world_to_pixel_mock = MagicMock(return_value=(TARGET_PIXEL_X, TARGET_PIXEL_Y))
    monkeypatch.setattr(pointing_72ed, "capture_guide_image", capture_mock)
    monkeypatch.setattr(pointing_72ed, "solve_wcs", solve_wcs_mock)
    monkeypatch.setattr(pointing_72ed, "world_to_pixel", world_to_pixel_mock)
    guiding = {
        "exposure_seconds": EXPOSURE_SECONDS, "sampling_arcsec": SAMPLING_ARCSEC,
        "slit_x": SLIT_X, "slit_y": SLIT_Y,
    }
    monkeypatch.setattr(pointing_72ed, "SUBPLUGIN_PARAMS", {"guiding": guiding})
    monkeypatch.setattr(pointing_72ed, "SOLVE_WINDOW_FRACTION", 0.5)
    # Guide-star zones off by default here (the small test image has no room for
    # them); TestGuideStarZones turns them on.
    monkeypatch.setattr(pointing_72ed, "PHD2_EXCLUSION_BAND_PX", 0)
    publish_mock = AsyncMock()
    monkeypatch.setattr(pointing_72ed, "publish_guide_preview", publish_mock)
    monkeypatch.setattr(acquisition_helpers, "SUBPLUGIN_PARAMS", {"guiding": guiding})
    return {
        "capture_guide_image": capture_mock, "solve_wcs": solve_wcs_mock, "world_to_pixel": world_to_pixel_mock,
        "image": image, "publish_guide_preview": publish_mock,
    }


class TestPointing72edPlugin:

    async def test_raises_on_missing_target(self):
        obs = _make_obs()
        obs.scheduler_data.pop("target")

        with pytest.raises(RuntimeError, match="target"):
            await Pointing72edPlugin().execute(obs)

    async def test_raises_if_obs_dir_missing(self):
        obs = _make_obs()
        obs.obs_dir = None

        with pytest.raises(RuntimeError, match="obs_dir"):
            await Pointing72edPlugin().execute(obs)

    async def test_raises_if_slew_72ed_did_not_run(self):
        obs = _make_obs()
        obs.sequencer_data.pop("slew_72ed")

        with pytest.raises(RuntimeError, match="slew_72ed"):
            await Pointing72edPlugin().execute(obs)

    async def test_second_start_guiding_is_not_guarded(self):
        """A recovery between set_lock_position() and the second start_guiding()
        would lose PHD2's lock offset, and replaying would guide on the wrong
        position -- so that call keeps the ordinary-error behavior."""
        obs = _make_obs()
        obs.hardware["phd2"].start_guiding.side_effect = [None, DeviceCommandError("boom")]
        obs.hardware["guiding_camera"].expose.side_effect = DeviceCommandError("CAMERA_REMOVED")

        with pytest.raises(DeviceCommandError, match="boom"):
            await Pointing72edPlugin().execute(obs)

        obs.hardware["guiding_camera"].expose.assert_not_awaited()

    async def test_captures_guide_image_at_corrected_position(self, mock_dependencies):
        obs = _make_obs()

        await Pointing72edPlugin().execute(obs)

        calls = mock_dependencies["capture_guide_image"].await_args_list
        assert len(calls) == 1
        passed_obs, exposure = calls[0].args
        assert passed_obs is obs
        assert exposure == EXPOSURE_SECONDS
        assert calls[0].kwargs["ra_deg"] == pytest.approx(CORRECTED_RA)
        assert calls[0].kwargs["dec_deg"] == pytest.approx(CORRECTED_DEC)
        assert calls[0].kwargs["target_name"] == QUERIED_NAME
        assert calls[0].kwargs["image_to_gui"] is False  # published by the step itself, with its overlay

    async def test_does_not_move_the_mount(self):
        obs = _make_obs()
        obs.hardware["mount"] = AsyncMock()

        await Pointing72edPlugin().execute(obs)

        obs.hardware["mount"].slew_to.assert_not_awaited()

    async def test_solve_does_not_record_pointing_error_and_uses_tight_radius(self, mock_dependencies):
        obs = _make_obs()

        await Pointing72edPlugin().execute(obs)

        call = mock_dependencies["solve_wcs"].await_args_list[0]
        assert call.kwargs["sampling_arcsec"] == SAMPLING_ARCSEC
        assert call.kwargs.get("record_error", False) is False
        assert call.kwargs["radius_deg"] == pointing_72ed.PHASE2_SEARCH_RADIUS_DEG

    async def test_starts_phd2_guiding_twice(self):
        obs = _make_obs()

        await Pointing72edPlugin().execute(obs)

        assert obs.hardware["phd2"].start_guiding.await_count == 2

    async def test_corrects_phd2_lock_position_against_the_default_slit(self):
        obs = _make_obs()

        await Pointing72edPlugin().execute(obs)

        expected_dx = TARGET_PIXEL_X - SLIT_X
        expected_dy = TARGET_PIXEL_Y - SLIT_Y
        obs.hardware["phd2"].set_lock_position.assert_awaited_once_with(
            LOCK_X - expected_dx, LOCK_Y - expected_dy, exact=True
        )

    async def test_corrects_phd2_lock_position_against_the_calculated_slit(self):
        obs = _make_obs()
        obs.sequencer_data["slit_xy"] = {"status": "calculated", "slit_x": SLIT_X, "slit_y": 15.23, "image": "a.fits"}

        await Pointing72edPlugin().execute(obs)

        expected_dx = TARGET_PIXEL_X - SLIT_X
        expected_dy = TARGET_PIXEL_Y - 15.23
        obs.hardware["phd2"].set_lock_position.assert_awaited_once_with(
            LOCK_X - expected_dx, pytest.approx(LOCK_Y - expected_dy), exact=True
        )

    async def test_failed_slit_calculation_falls_back_to_the_default_slit(self):
        obs = _make_obs()
        obs.sequencer_data["slit_xy"] = {"status": "default", "image": None}

        await Pointing72edPlugin().execute(obs)

        obs.hardware["phd2"].set_lock_position.assert_awaited_once_with(
            LOCK_X - (TARGET_PIXEL_X - SLIT_X), LOCK_Y - (TARGET_PIXEL_Y - SLIT_Y), exact=True
        )

    async def test_world_to_pixel_uses_the_real_target_not_the_aim_point(self, mock_dependencies):
        """Regression test for a real bug found 2026-08-12 against a live observation:
        this call must locate the real star (target_coord) in the image to compute the
        residual vs. the slit -- not the corrected position, which is only the artificial
        point the mount was aimed at by slew_72ed's correction slew, and differs from the
        real star by roughly the size of that same correction (a huge, spurious residual
        fed to PHD2 -- empirically ~120px on the real observation that caught this)."""
        obs = _make_obs()

        await Pointing72edPlugin().execute(obs)

        used_coord = mock_dependencies["world_to_pixel"].call_args.args[1]
        assert used_coord.ra.deg == pytest.approx(TARGET_COORD.ra.deg)
        assert used_coord.dec.deg == pytest.approx(TARGET_COORD.dec.deg)
        assert used_coord.ra.deg != pytest.approx(CORRECTED_RA)

    async def test_sets_sequencer_data(self):
        obs = _make_obs()

        result = await Pointing72edPlugin().execute(obs)

        assert result is obs
        dx, dy = TARGET_PIXEL_X - SLIT_X, TARGET_PIXEL_Y - SLIT_Y
        assert obs.sequencer_data["pointing_72ed"] == {
            "guide_image": IMAGE_NAME, "solve_method": "window_order2",
            "phd2_zone": None, "phd2_zone_side": None, "star_counts": None,
            "phd2_lock_start": [LOCK_X, LOCK_Y], "phd2_lock_final": [LOCK_X - dx, LOCK_Y - dy],
        }

    async def test_without_zones_phd2_chooses_on_the_whole_image(self, mock_dependencies):
        obs = _make_obs()

        await Pointing72edPlugin().execute(obs)

        first_call = obs.hardware["phd2"].start_guiding.await_args_list[0]
        assert first_call.kwargs == {"roi": None}
        overlay = mock_dependencies["publish_guide_preview"].await_args_list[-1].kwargs["overlay"]
        assert overlay == {"star": [LOCK_X, LOCK_Y]}

    async def test_records_the_phd2_settling_time(self):
        """guiding_settle_s, for the night's time budget: both settles."""
        import asyncio

        obs = _make_obs()

        async def slow_settle(*args, **kwargs):
            await asyncio.sleep(0.05)

        obs.hardware["phd2"].start_guiding.side_effect = slow_settle

        await Pointing72edPlugin().execute(obs)

        assert 0.09 <= obs.measurements["guiding_settle_s"] < 0.5


class TestWindowBounds:

    def test_square_of_the_fraction_of_the_smaller_dimension_centred_on_the_slit(self):
        assert _window_bounds(958.0, 527.0, 0.5, 1920, 1200) == (658, 227, 1258, 827)

    def test_shifted_to_stay_inside_the_image(self):
        assert _window_bounds(5.0, 1190.0, 0.5, 1920, 1200) == (0, 600, 600, 1200)

    def test_fraction_of_one_takes_the_whole_smaller_dimension(self):
        assert _window_bounds(958.0, 527.0, 1.0, 1920, 1200) == (358, 0, 1558, 1200)

    def test_side_larger_than_the_image_is_cut_to_it(self):
        assert _window_bounds(958.0, 527.0, 2.0, 1920, 1200) == (0, 0, 1920, 1200)


class TestPlateSolveMethod:

    async def test_window_solved_in_order_2_around_the_slit(self, mock_dependencies, caplog):
        obs = _make_obs()
        obs.sequencer_data["slit_xy"] = {"status": "calculated", "slit_x": 40.0, "slit_y": 30.0, "image": "a.fits"}
        caplog.set_level("INFO", logger="spectro.subplugin.pointing_72ed")

        await Pointing72edPlugin().execute(obs)

        calls = mock_dependencies["solve_wcs"].await_args_list
        assert len(calls) == 1
        window = calls[0].args[0]
        assert window.endswith("GUIDING_Vega_0_30s_20260813_120010_window.fits")
        assert calls[0].kwargs.get("tweak_order") is None
        assert calls[0].kwargs["ra_hint"] == pytest.approx(CORRECTED_RA)
        assert calls[0].kwargs["dec_hint"] == pytest.approx(CORRECTED_DEC)
        # 30 px window centred on (40, 30): corner (25, 15)
        with fits.open(window) as hdul:
            assert hdul[0].data.shape == (30, 30)
            assert hdul[0].data[0, 0] == 15 * IMAGE_WIDTH + 25
            assert hdul[0].header["RA"] == pytest.approx(CORRECTED_RA)
            assert "NAXIS1" in hdul[0].header and hdul[0].header["NAXIS1"] == 30
        x, y = TARGET_PIXEL_X + 25, TARGET_PIXEL_Y + 15
        obs.hardware["phd2"].set_lock_position.assert_awaited_once_with(
            LOCK_X - (x - 40.0), LOCK_Y - (y - 30.0), exact=True
        )
        assert obs.sequencer_data["pointing_72ed"]["solve_method"] == "window_order2"
        assert "Plate solve method for Vega: window_order2 (30x30 px around the slit" in caplog.text
        assert "method=window_order2" in caplog.text

    async def test_window_failure_falls_back_to_the_full_image_in_order_3(self, mock_dependencies, caplog):
        obs = _make_obs()
        mock_dependencies["solve_wcs"].side_effect = [PlateSolveError("no WCS solution"), None]
        caplog.set_level("INFO", logger="spectro.subplugin.pointing_72ed")

        await Pointing72edPlugin().execute(obs)

        calls = mock_dependencies["solve_wcs"].await_args_list
        assert len(calls) == 2
        assert calls[1].args[0] == str(mock_dependencies["image"])
        assert calls[1].kwargs["tweak_order"] == 3
        assert mock_dependencies["world_to_pixel"].call_args.args[0] == str(mock_dependencies["image"])
        obs.hardware["phd2"].set_lock_position.assert_awaited_once_with(
            LOCK_X - (TARGET_PIXEL_X - SLIT_X), LOCK_Y - (TARGET_PIXEL_Y - SLIT_Y), exact=True
        )
        assert obs.sequencer_data["pointing_72ed"]["solve_method"] == "full_order3"
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1 and "Window plate solve failed" in warnings[0].getMessage()
        assert "Plate solve method for Vega: full_order3 (window solve failed" in caplog.text
        assert "method=full_order3" in caplog.text

    async def test_both_solves_failing_raises_without_touching_phd2_lock(self, mock_dependencies):
        obs = _make_obs()
        mock_dependencies["solve_wcs"].side_effect = PlateSolveError("no WCS solution")

        with pytest.raises(PlateSolveError):
            await Pointing72edPlugin().execute(obs)

        obs.hardware["phd2"].set_lock_position.assert_not_awaited()

    async def test_no_window_configured_solves_the_full_image_in_order_3(self, mock_dependencies, monkeypatch, caplog):
        monkeypatch.setattr(pointing_72ed, "SOLVE_WINDOW_FRACTION", None)
        obs = _make_obs()
        caplog.set_level("INFO", logger="spectro.subplugin.pointing_72ed")

        await Pointing72edPlugin().execute(obs)

        calls = mock_dependencies["solve_wcs"].await_args_list
        assert len(calls) == 1
        assert calls[0].args[0] == str(mock_dependencies["image"])
        assert calls[0].kwargs["tweak_order"] == 3
        assert not (mock_dependencies["image"].parent / "GUIDING_Vega_0_30s_20260813_120010_window.fits").exists()
        assert "full_order3 (no window configured" in caplog.text


class TestProperMotion:

    async def test_target_position_of_the_day_is_located(self, mock_dependencies, caplog):
        obs = _make_obs()
        obs.scheduler_data["target"] = Target(name=TARGET_NAME, ra=TARGET_RA, dec=TARGET_DEC, pmra=200.94, pmdec=286.23)
        caplog.set_level("INFO", logger="spectro.subplugin.pointing_72ed")

        await Pointing72edPlugin().execute(obs)

        used = mock_dependencies["world_to_pixel"].call_args.args[1]
        assert 9.0 < TARGET_COORD.separation(used).arcsec < 10.0
        assert used.dec.deg > TARGET_DEC
        assert "Proper motion for Vega: +5." in caplog.text and "pmRA* +200.9, pmDec +286.2 mas/yr" in caplog.text

    async def test_no_proper_motion_logged_as_such(self, mock_dependencies, caplog):
        obs = _make_obs()
        caplog.set_level("INFO", logger="spectro.subplugin.pointing_72ed")

        await Pointing72edPlugin().execute(obs)

        assert "No proper motion in the catalogue for Vega: J2000 position used" in caplog.text


def _star_field(width: int, height: int, stars: list[tuple[int, int]], saturated: tuple[int, int] | None = None):
    """A noisy background with small Gaussian stars at the given (x, y)."""
    rng = np.random.default_rng(1)
    data = rng.normal(1000.0, 10.0, (height, width))
    yy, xx = np.mgrid[0:height, 0:width]
    for x, y in stars:
        data += 3000.0 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.7 ** 2))
    if saturated is not None:
        x, y = saturated
        data += 80000.0 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.7 ** 2))
    return data


class TestGuideZoneGeometry:

    def test_two_zones_around_the_nominal_slit_on_the_whole_width(self):
        zones = _guide_zones(529.3, 60, 1920, 1200)

        assert zones == {"below": [0, 0, 1920, 499], "above": [0, 560, 1920, 1200]}

    def test_a_zone_too_low_for_phd2_is_left_out(self):
        assert _guide_zones(40.0, 60, 1920, 1200) == {"above": [0, 70, 1920, 1200]}

    def test_roi_is_x_y_width_height(self):
        assert _to_phd2_roi([0, 560, 1920, 1200]) == [0, 560, 1920, 640]


class TestCountStars:

    def test_counts_each_zone_and_skips_saturated_and_edge_stars(self):
        width, height = 200, 160
        zones = _guide_zones(80.0, 20, width, height)  # below rows 0-69, above 90-159
        stars = [(50, 30), (120, 40), (60, 120), (100, 110), (150, 130), (5, 130)]  # (5, 130): at the edge
        data = _star_field(width, height, stars, saturated=(160, 30))

        assert _count_stars(data, zones) == {"below": 2, "above": 3}


class TestGuideStarZones:

    WIDTH, HEIGHT = 200, 160
    NOMINAL_SLIT_Y = 80.0

    @pytest.fixture(autouse=True)
    def zones_on(self, monkeypatch, mock_dependencies):
        image = mock_dependencies["image"]
        stars = [(50, 30), (60, 120), (100, 110), (150, 130)]  # 1 below, 3 above
        header = fits.getheader(image)
        fits.writeto(image, _star_field(self.WIDTH, self.HEIGHT, stars).astype(np.uint16), header, overwrite=True)
        monkeypatch.setattr(pointing_72ed, "PHD2_EXCLUSION_BAND_PX", 20)
        guiding = {
            "exposure_seconds": EXPOSURE_SECONDS, "sampling_arcsec": SAMPLING_ARCSEC,
            "slit_x": SLIT_X, "slit_y": self.NOMINAL_SLIT_Y,
        }
        monkeypatch.setattr(pointing_72ed, "SUBPLUGIN_PARAMS", {"guiding": guiding})
        monkeypatch.setattr(acquisition_helpers, "SUBPLUGIN_PARAMS", {"guiding": guiding})

    def _obs(self, lock=(60.0, 120.0)) -> Observation:
        obs = _make_obs()
        obs.hardware["phd2"].get_lock_position.return_value = lock
        return obs

    async def test_richer_zone_is_given_to_phd2(self, mock_dependencies, caplog):
        obs = self._obs()

        with caplog.at_level("INFO"):
            await Pointing72edPlugin().execute(obs)

        calls = obs.hardware["phd2"].start_guiding.await_args_list
        assert calls[0].kwargs == {"roi": [0, 90, self.WIDTH, self.HEIGHT - 90]}
        assert calls[1].kwargs == {}  # the refine settle selects nothing
        assert "below 1 stars, above 3 stars" in caplog.text
        data = obs.sequencer_data["pointing_72ed"]
        assert data["phd2_zone"] == [0, 90, self.WIDTH, self.HEIGHT]
        assert data["phd2_zone_side"] == "above"
        assert data["star_counts"] == {"below": 1, "above": 3}

    async def test_gui_shows_both_zones_then_the_zone_used_and_the_star(self, mock_dependencies):
        obs = self._obs()

        await Pointing72edPlugin().execute(obs)

        overlays = [c.kwargs["overlay"] for c in mock_dependencies["publish_guide_preview"].await_args_list]
        assert overlays[0] == {"zones": [[-0.5, -0.5, 199.5, 69.5], [-0.5, 89.5, 199.5, 159.5]]}
        assert overlays[1] == {"star": [60.0, 120.0], "zone": [-0.5, 89.5, 199.5, 159.5]}

    async def test_no_star_in_the_first_zone_tries_the_other(self, caplog):
        obs = self._obs(lock=(50.0, 30.0))
        phd2 = obs.hardware["phd2"]
        phd2.start_guiding.side_effect = [
            DeviceCommandError("PHD2: guiding failed to settle: failed to find a suitable guide star"), None, None,
        ]

        await Pointing72edPlugin().execute(obs)

        calls = phd2.start_guiding.await_args_list
        assert calls[0].kwargs["roi"] == [0, 90, self.WIDTH, self.HEIGHT - 90]
        assert calls[1].kwargs["roi"] == [0, 0, self.WIDTH, 70]
        phd2.stop_capture.assert_awaited_once()
        assert obs.sequencer_data["pointing_72ed"]["phd2_zone_side"] == "below"
        assert "found no guide star above the slit" in caplog.text

    async def test_other_phd2_failures_are_not_retried_in_the_other_zone(self):
        obs = self._obs()
        obs.hardware["phd2"].start_guiding.side_effect = DeviceCommandError(
            "PHD2: guiding failed to settle: star lost"
        )

        with pytest.raises(DeviceCommandError, match="star lost"):
            await Pointing72edPlugin().execute(obs)

        assert obs.hardware["phd2"].start_guiding.await_count == 1

    async def test_no_star_in_either_zone_fails_the_step(self):
        obs = self._obs()
        obs.hardware["phd2"].start_guiding.side_effect = DeviceCommandError(
            "PHD2: guiding failed to settle: failed to find a suitable guide star"
        )

        with pytest.raises(DeviceCommandError, match="suitable guide star"):
            await Pointing72edPlugin().execute(obs)

        assert obs.hardware["phd2"].start_guiding.await_count == 2

    async def test_guide_star_outside_the_zone_is_a_warning(self, caplog):
        obs = self._obs(lock=(100.0, 80.0))  # in the slit band

        with caplog.at_level("WARNING"):
            await Pointing72edPlugin().execute(obs)

        assert "is outside the zone given to PHD2" in caplog.text
