"""
Tests for slit_placement_helpers.py (star and slit fitted together on a
guide image), on synthetic images: a Gaussian star crossed by a dark slit at
known positions, plus noise.
Run: pytest plugins/sequencer_plugins/test_slit_placement_helpers.py -v
"""

import numpy as np
import pytest

from rosace.plugins.sequencer_plugins.slit_placement_helpers import (
    SlitPlacementError,
    measure_star_in_slit,
    model_values,
    percent_of_half_width,
)

SLIT_X, SLIT_Y = 100.0, 80.0


def star_in_slit_image(star_x: float = 101.3, star_y: float = 80.6, slit_y: float = SLIT_Y,
                       slit_width: float = 4.1, angle_deg: float = 0.0, amplitude: float = 20000.0,
                       depth: float = 0.95, background: float = 300.0, noise: float = 10.0,
                       seed: int = 1) -> np.ndarray:
    """A 200 x 160 guide image: background, a Gaussian star (sigma 2.5 px)
    dimmed by depth inside the slit (each pixel by the share of its height
    the slit covers), Gaussian noise."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:160, 0:200].astype(float)
    centre = slit_y + (x - SLIT_X) * np.tan(np.radians(angle_deg))
    covered = (np.minimum(y + 0.5, centre + slit_width / 2) - np.maximum(y - 0.5, centre - slit_width / 2)).clip(0, 1)
    star = amplitude * np.exp(-0.5 * (((x - star_x) / 2.5) ** 2 + ((y - star_y) / 2.5) ** 2))
    image = background + star * (1 - depth * covered)
    return (image + rng.normal(0, noise, image.shape)).clip(0, 65535)


class TestMeasureStarInSlit:

    @pytest.mark.parametrize("offset", [-1.7, -0.4, 0.0, 0.6, 1.5])
    def test_offset_recovered(self, offset):
        placement = measure_star_in_slit(star_in_slit_image(star_y=SLIT_Y + offset), SLIT_X, SLIT_Y)

        assert placement.dy_px == pytest.approx(offset, abs=0.05)
        assert placement.slit_y == pytest.approx(SLIT_Y, abs=0.1)
        assert placement.star_x == pytest.approx(101.3, abs=0.05)

    def test_slit_away_from_its_position_in_force(self):
        # The slit is measured on the image, not taken from the position in force
        image = star_in_slit_image(star_y=82.0, slit_y=81.5)

        placement = measure_star_in_slit(image, SLIT_X, SLIT_Y)

        assert placement.slit_y == pytest.approx(81.5, abs=0.1)
        assert placement.dy_px == pytest.approx(0.5, abs=0.05)

    def test_tilted_slit(self):
        image = star_in_slit_image(star_x=106.0, star_y=81.0, angle_deg=2.0)

        placement = measure_star_in_slit(image, SLIT_X, SLIT_Y, angle_deg=2.0)

        # At the star's column (6 px from slit_x) the slit sits 6 * tan(2 deg) higher
        slit_at_star = SLIT_Y + 6.0 * np.tan(np.radians(2.0))
        assert placement.slit_y == pytest.approx(slit_at_star, abs=0.1)
        assert placement.slit_y_ref == pytest.approx(SLIT_Y, abs=0.1)
        assert placement.dy_px == pytest.approx(81.0 - slit_at_star, abs=0.05)

    def test_saturated_pixels_left_out(self):
        image = star_in_slit_image(star_y=SLIT_Y + 0.8, amplitude=200000.0, noise=30.0).clip(0, 65535)

        placement = measure_star_in_slit(image, SLIT_X, SLIT_Y)

        assert placement.saturated > 0
        assert placement.dy_px == pytest.approx(0.8, abs=0.1)

    def test_no_star_raises(self):
        image = star_in_slit_image(amplitude=0.0)

        with pytest.raises(SlitPlacementError):
            measure_star_in_slit(image, SLIT_X, SLIT_Y)

    def test_slit_too_close_to_the_edge_raises(self):
        with pytest.raises(SlitPlacementError, match="edge"):
            measure_star_in_slit(star_in_slit_image(), 5.0, SLIT_Y)

    def test_model_values_follow_the_image(self):
        image = star_in_slit_image(noise=0.0)
        placement = measure_star_in_slit(image, SLIT_X, SLIT_Y)
        y, x = np.mgrid[70:91, 90:111].astype(float)

        residual = model_values(placement, x, y) - image[70:91, 90:111]

        assert np.abs(residual).max() < 0.05 * placement.amplitude_adu


class TestPercentOfHalfWidth:

    def test_middle_and_edges(self):
        assert percent_of_half_width(0.0, 4.0) == 0.0
        assert percent_of_half_width(2.0, 4.0) == pytest.approx(100.0)
        assert percent_of_half_width(-1.0, 4.0) == pytest.approx(-50.0)

    def test_width_not_configured(self):
        assert percent_of_half_width(1.0, None) is None
