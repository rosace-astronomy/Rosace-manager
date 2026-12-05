"""
Star placement across the spectrograph slit, measured on a guide image --
plain functions, not a sub-plugin (same status as plate_solve_helper.py).

The slit is a dark band in the guiding camera's field: the light that goes
through it is lost to the guide image. A box around the slit is fitted with
one model -- a constant background plus a 2D Gaussian star, multiplied by
(1 - depth * band), the band being the slit (width W, centre slit_y, soft
edges, tilted by the slit's angle). The fit gives, in the same image, the
star's centre and the slit's centre: their difference across the slit (Y)
is how far the star sat from the middle of the slit, measured on its light,
not on the astrometry. Saturated pixels are left out of the fit.

The slit width fitted on one image varies a lot (2.8 to 5.8 px on
2026-12-04, the star filling the slit): the percentage of the half-width is
computed with the configured width (subplugin_params.guiding.slit_width_px),
the fitted one is only reported as a check.

Pixel convention: Rosace's (0-indexed, Y up, FITS row 0 at the bottom).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.optimize import least_squares
from scipy.special import erf

# Half size (px) of the square box fitted around the slit position
BOX_HALF_PX = 22
# How far (px) the star's centre may lie from the slit position in force
MAX_STAR_OFFSET_PX = 15.0
# How far (px) the fitted slit may lie from the slit position in force
MAX_SLIT_OFFSET_PX = 4.0
# Pixels at or above this value are left out of the fit
SATURATION_ADU = 60000
# Below this star amplitude (ADU above the background), no star is measured
MIN_AMPLITUDE_ADU = 200.0
# Fit residual rms, relative to the star's amplitude, above which the fit is refused
MAX_RELATIVE_RMS = 0.05
# Below this depth the slit is not seen on the star: its centre is not measured
MIN_DEPTH = 0.2
# A "star" narrower than this in both directions (px, Gaussian sigma) is a hot pixel or noise
MIN_STAR_SIGMA_PX = 1.0


class SlitPlacementError(Exception):
    """The star's placement in the slit could not be measured (the reason)."""


@dataclass
class SlitPlacement:
    star_x: float
    star_y: float
    slit_y: float            # slit centre at the star's column (star_y - slit_y = dy_px)
    slit_y_ref: float        # slit centre at slit_x (the model's parameter)
    dy_px: float
    fitted_width_px: float
    depth: float
    sigma_x_px: float
    sigma_y_px: float
    amplitude_adu: float
    background_adu: float
    edge_px: float
    slit_x: float
    angle_deg: float
    saturated: int
    relative_rms: float

    def as_record(self) -> dict:
        """The values kept in the observation (rounded)."""
        return {
            "star_x": round(self.star_x, 2), "star_y": round(self.star_y, 2),
            "slit_y": round(self.slit_y, 2), "dy_px": round(self.dy_px, 2),
            "fitted_width_px": round(self.fitted_width_px, 2), "depth": round(self.depth, 2),
            "saturated": self.saturated,
        }


def _model(params, x, y, slit_x: float, tilt: float) -> np.ndarray:
    amplitude, x0, y0, sx, sy, background, slit_y, width, depth, edge = params
    across = y - (x - slit_x) * tilt
    band = 0.5 * (erf((across - (slit_y - width / 2)) / edge) - erf((across - (slit_y + width / 2)) / edge))
    star = amplitude * np.exp(-0.5 * (((x - x0) / sx) ** 2 + ((y - y0) / sy) ** 2))
    return background + star * (1 - depth * band)


def model_values(placement: SlitPlacement, x, y) -> np.ndarray:
    """The fitted model at pixels (x, y), to draw it against the data."""
    params = (placement.amplitude_adu, placement.star_x, placement.star_y, placement.sigma_x_px,
              placement.sigma_y_px, placement.background_adu, placement.slit_y_ref, placement.fitted_width_px,
              placement.depth, placement.edge_px)
    return _model(params, np.asarray(x, float), np.asarray(y, float), placement.slit_x,
                  np.tan(np.radians(placement.angle_deg)))


def measure_star_in_slit(data: np.ndarray, slit_x: float, slit_y: float, angle_deg: float = 0.0) -> SlitPlacement:
    """Fits the star and the slit in a box around (slit_x, slit_y) of a guide
    image and returns their positions. Raises SlitPlacementError (with the
    reason) when no star, or no slit on the star, can be measured."""
    image = np.asarray(data, dtype=float)
    height, width = image.shape
    cx, cy = int(round(slit_x)), int(round(slit_y))
    x0, x1 = cx - BOX_HALF_PX, cx + BOX_HALF_PX + 1
    y0, y1 = cy - BOX_HALF_PX, cy + BOX_HALF_PX + 1
    if x0 < 0 or y0 < 0 or x1 > width or y1 > height:
        raise SlitPlacementError("slit too close to the image edge")
    box = image[y0:y1, x0:x1]
    y, x = np.mgrid[y0:y1, x0:x1].astype(float)
    usable = box < SATURATION_ADU
    background = float(np.median(image[max(0, cy - 4 * BOX_HALF_PX):cy + 4 * BOX_HALF_PX,
                                       max(0, cx - 4 * BOX_HALF_PX):cx + 4 * BOX_HALF_PX]))
    light = np.where(usable, box - background, 0.0).clip(min=0)
    if light.sum() <= 0:
        raise SlitPlacementError("no light above the background around the slit")
    # First guess: the centroid of the unsaturated light
    xc, yc = float((light * x).sum() / light.sum()), float((light * y).sum() / light.sum())
    peak = max(float(box.max()) - background, 100.0)
    start = [peak * 1.5, xc, yc, 2.0, 2.0, background, slit_y, 4.0, 0.9, 0.7]
    low = [0, cx - MAX_STAR_OFFSET_PX, cy - MAX_STAR_OFFSET_PX, 0.6, 0.6, 0, slit_y - MAX_SLIT_OFFSET_PX, 1.5, 0.0, 0.2]
    high = [1e7, cx + MAX_STAR_OFFSET_PX, cy + MAX_STAR_OFFSET_PX, 8, 8, 65535, slit_y + MAX_SLIT_OFFSET_PX, 9, 1.0, 3]
    start = [min(max(s, lo + 1e-6), hi - 1e-6) for s, lo, hi in zip(start, low, high)]
    tilt = np.tan(np.radians(angle_deg))
    try:
        result = least_squares(lambda p: (_model(p, x, y, slit_x, tilt) - box)[usable], start, bounds=(low, high))
    except Exception as error:
        raise SlitPlacementError(f"fit failed: {error}") from error
    amplitude, sx0, sy0, sx, sy, bg, fitted_slit_y, fitted_width, depth, edge = (float(v) for v in result.x)
    relative_rms = float(np.sqrt(np.mean(result.fun ** 2))) / max(amplitude, 1.0)
    if amplitude < MIN_AMPLITUDE_ADU:
        raise SlitPlacementError(f"no star near the slit (amplitude {amplitude:.0f} ADU)")
    if relative_rms > MAX_RELATIVE_RMS:
        raise SlitPlacementError(f"the model does not fit the image (relative rms {relative_rms:.3f})")
    if max(sx, sy) < MIN_STAR_SIGMA_PX:
        raise SlitPlacementError(f"no star near the slit (width {max(sx, sy):.1f} px: a hot pixel or noise)")
    if max(abs(sx0 - cx), abs(sy0 - cy)) >= MAX_STAR_OFFSET_PX - 0.01:
        raise SlitPlacementError("star at the edge of the measuring box")
    if depth < MIN_DEPTH:
        raise SlitPlacementError(f"slit not seen on the star (depth {depth:.2f})")
    # Across the slit, at the star's own column (the slit may be tilted)
    slit_at_star = fitted_slit_y + (sx0 - slit_x) * tilt
    return SlitPlacement(
        star_x=sx0, star_y=sy0, slit_y=slit_at_star, slit_y_ref=fitted_slit_y, dy_px=sy0 - slit_at_star,
        fitted_width_px=fitted_width, depth=depth, sigma_x_px=sx, sigma_y_px=sy,
        amplitude_adu=amplitude, background_adu=bg, edge_px=edge, slit_x=float(slit_x),
        angle_deg=float(angle_deg), saturated=int((~usable).sum()), relative_rms=relative_rms,
    )


def percent_of_half_width(dy_px: float, slit_width_px: float | None) -> float | None:
    """The star's offset as a percentage of the slit's half-width (0 = middle,
    +-100 = edge, signed like dy); None when the width is not configured."""
    if not slit_width_px:
        return None
    return 100.0 * dy_px / (slit_width_px / 2.0)
