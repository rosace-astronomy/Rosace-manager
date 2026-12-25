"""
SEQUENCER sub-plugin -- 72ED PHD2-guiding-precision pointing onto the slit, "indi" backend only.

Last of the three pointing steps of a 72ED program (slew_72ed, slit_xy,
pointing_72ed): slew_72ed has already put the mount on the plate-solve
corrected position, slit_xy has (possibly) measured where the slit really
is. This step starts PHD2 guiding, measures by plate solving where the
target star falls relative to the slit in force (acquisition_helpers.py::
slit_position() -- slit_xy's calculated position, or the configured default),
and nudges PHD2's own lock position by that residual -- PHD2 then drags the
whole field onto the slit with sub-pixel guiding precision, which the
mount's own slew precision can't reach.

The plate solve uses a square window of the guide image centred on the slit
(side: solve_window_fraction of the image's smaller dimension), with
solve-field's default SIP order 2: over a small field the distortion model
fits well where the target is, whereas the whole image solved in order 2
leaves a bias of over half a pixel at the slit. If the window cannot be
solved (too few stars), the whole image is solved with SIP order 3. The
method used is logged (window_order2 / full_order3) and kept in the casier.

PHD2 chooses its own guide star. Left free, it can choose the target itself,
still a few pixels from the slit at that moment, then drag it into the slit,
where the star partly disappears and PHD2 hardly settles. So PHD2's automatic
selection is confined (its guide "roi" parameter) to one of the two zones
left once a horizontal band of phd2_exclusion_band_px rows, centred on the
nominal slit (subplugin_params.guiding.slit_y), is taken out of the whole
image: below the band and above it. The zone holding more stars on this
step's own guide image is tried first; only when PHD2 finds no usable star
in it is the other one tried. The zones, the zone used and the star PHD2
chose are shown on the GUI's "Guidage" panel and kept in the casier.
phd2_exclusion_band_px: 0 (or none) leaves PHD2 the whole image.
"""

from __future__ import annotations

DISPLAY_NAME = "Pointing"
TIME_CATEGORY = "pointing"

import asyncio
import logging
import math
import time
import warnings

from pathlib import Path

import numpy as np
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.stats import sigma_clipped_stats
from photutils.detection import DAOStarFinder
from photutils.utils.exceptions import NoDetectionsWarning

from ....config import SUBPLUGIN_PARAMS
from ....hardware.errors import DeviceCommandError
from ....models import Observation
from ...sub_plugin_base import SubPlugin
from ..acquisition_helpers import (
    capture_guide_image, publish_guide_preview, slit_position, target_coord as target_position,
)
from ..guiding_chain_recovery import run_with_guiding_recovery
from ..plate_solve_helper import PlateSolveError, solve_wcs, world_to_pixel

log = logging.getLogger("spectro.subplugin.pointing_72ed")

# This solve already has a precise position hint (corrected_coord, just
# slewed to by slew_72ed and stamped into the image header) -- unlike
# slew_72ed's own solve, which has only the raw target position to search
# around, so it keeps solve_wcs()'s own wider default (5 deg). A tighter cone
# here means less for solve-field to search, directly cutting the real
# wall-clock time of this synchronous plate-solve -- found 2026-08-30 to be
# the actual cause of a multi-second gap observed live between PHD2's guiding
# starting and its lock position actually being corrected (see HISTORY.md).
_params = SUBPLUGIN_PARAMS.get("pointing_72ed", {})
PHASE2_SEARCH_RADIUS_DEG = _params.get("phase2_search_radius_deg", 1.0)

# Side of the plate-solve window centred on the slit, as a fraction of the
# guide image's smaller dimension; None (`none` in the configuration) solves
# the whole image directly, with FALLBACK_TWEAK_ORDER.
SOLVE_WINDOW_FRACTION = _params.get("solve_window_fraction", 0.5)
# SIP order of the whole-image solve, used when the window cannot be solved.
FALLBACK_TWEAK_ORDER = 3
WINDOW_METHOD = "window_order2"
FULL_METHOD = f"full_order{FALLBACK_TWEAK_ORDER}"
# Header cards copied into the window file: the position hint and what
# identifies the image -- nothing describing the full frame.
_WINDOW_HEADER_KEYS = ("RA", "DEC", "EQUINOX", "OBJECT", "DATE-OBS")

# Height (pixels) of the band, centred on the nominal slit, where PHD2 may
# not choose its guide star; None or 0 leaves it the whole image.
PHD2_EXCLUSION_BAND_PX = _params.get("phd2_exclusion_band_px", 60)
# PHD2 never selects a star closer than its search region (15 px by default)
# to the image's edges; a zone lower than twice that could hold none.
PHD2_EDGE_PX = 15
MIN_ZONE_HEIGHT_PX = 2 * PHD2_EDGE_PX
# Error text of PHD2's SettleDone when its selection found no star in the
# rectangle given -- the one failure for which the other zone is tried.
PHD2_NO_STAR_ERROR = "failed to find a suitable guide star"
# Star count of a zone: detections above DETECTION_SIGMA background sigmas,
# not saturated, at least PHD2_EDGE_PX from the image's edges -- roughly the
# stars PHD2 itself could select.
DETECTION_SIGMA = 5.0
FWHM_KERNEL_PX = 4.0
SATURATION_ADU = 60000


def _window_bounds(
    slit_x: float, slit_y: float, fraction: float, width: int, height: int,
) -> tuple[int, int, int, int]:
    """Returns (x0, y0, x1, y1), the pixel bounds (x1/y1 excluded) of a
    square of side fraction * min(width, height), centred on the slit and
    shifted to stay inside the image (a side larger than a dimension is cut
    to it, so a large enough fraction gives the whole image)."""
    side = max(1, round(fraction * min(width, height)))
    side_x, side_y = min(side, width), min(side, height)
    x0 = min(max(0, round(slit_x) - side_x // 2), width - side_x)
    y0 = min(max(0, round(slit_y) - side_y // 2), height - side_y)
    return x0, y0, x0 + side_x, y0 + side_y


def _guide_zones(slit_y: float, band_px: float, width: int, height: int) -> dict[str, list[int]]:
    """Returns the zones PHD2 may choose its guide star in: {"below": [x0,
    y0, x1, y1], "above": [...]}, pixel bounds (x1/y1 excluded), the whole
    width of the image below and above a band of band_px rows centred on
    slit_y (rounded outwards). A zone lower than MIN_ZONE_HEIGHT_PX is left
    out."""
    band_low = max(0, math.floor(slit_y - band_px / 2))
    band_high = min(height, math.ceil(slit_y + band_px / 2))
    zones = {}
    if band_low >= MIN_ZONE_HEIGHT_PX:
        zones["below"] = [0, 0, width, band_low]
    if height - band_high >= MIN_ZONE_HEIGHT_PX:
        zones["above"] = [0, band_high, width, height]
    return zones


def _to_phd2_roi(zone: list[int]) -> list[int]:
    """[x0, y0, x1, y1] bounds -> PHD2's [x, y, width, height]."""
    x0, y0, x1, y1 = zone
    return [x0, y0, x1 - x0, y1 - y0]


def _overlay_rect(zone: list[int]) -> list[float]:
    """Pixel bounds -> the GUI overlay's outer pixel edges (pixel centres on
    integers)."""
    x0, y0, x1, y1 = zone
    return [x0 - 0.5, y0 - 0.5, x1 - 0.5, y1 - 0.5]


def _in_zone(x: float, y: float, zone: list[int]) -> bool:
    x0, y0, x1, y1 = zone
    return x0 - 0.5 <= x < x1 - 0.5 and y0 - 0.5 <= y < y1 - 0.5


def _count_stars(data: np.ndarray, zones: dict[str, list[int]]) -> dict[str, int]:
    """Counts, in each zone, the stars of data: DAOStarFinder detections
    above DETECTION_SIGMA background sigmas (whole-image statistics), not
    saturated, at least PHD2_EDGE_PX from the image's edges."""
    data = np.asarray(data, dtype=float)
    height, width = data.shape
    _, median, std = sigma_clipped_stats(data, sigma=3.0)
    counts = {side: 0 for side in zones}
    if std <= 0:
        return counts
    finder = DAOStarFinder(fwhm=FWHM_KERNEL_PX, threshold=DETECTION_SIGMA * std)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", NoDetectionsWarning)
        sources = finder(data - median)
    if sources is None:
        return counts
    for row in sources:
        x, y = float(row["x_centroid"]), float(row["y_centroid"])
        if not (PHD2_EDGE_PX <= x < width - PHD2_EDGE_PX and PHD2_EDGE_PX <= y < height - PHD2_EDGE_PX):
            continue
        xi, yi = int(round(x)), int(round(y))
        if data[max(0, yi - 2):yi + 3, max(0, xi - 2):xi + 3].max() >= SATURATION_ADU:
            continue
        for side, zone in zones.items():
            if _in_zone(x, y, zone):
                counts[side] += 1
    return counts


async def _start_guiding_in_zones(
    phd2, attempts: list[tuple[str | None, list[int] | None]], queried_name: str | None,
) -> tuple[str | None, list[int] | None]:
    """Starts PHD2 guiding with its star selection confined to each zone of
    attempts in turn, and returns the (side, zone) it settled in. Only PHD2
    finding no star in a zone moves on to the next one; any other failure,
    or the last zone failing, is raised as is."""
    for index, (side, zone) in enumerate(attempts):
        try:
            await phd2.start_guiding(roi=_to_phd2_roi(zone) if zone is not None else None)
            return side, zone
        except DeviceCommandError as error:
            if PHD2_NO_STAR_ERROR not in str(error) or index == len(attempts) - 1:
                raise
            next_side = attempts[index + 1][0]
            log.warning(
                f"[POINTING_72ED] PHD2 found no guide star {side} the slit for {queried_name} -- "
                f"trying {next_side} the slit"
            )
            await phd2.stop_capture()
    raise RuntimeError("POINTING_72ED: no guide-star zone to try")  # attempts is never empty


async def _publish(obs: Observation, image_path: Path, overlay: dict | None) -> None:
    """Shows the guide image on the GUI's Guidage panel; best effort."""
    try:
        await publish_guide_preview(image_path, source="pointing_72ed", overlay=overlay, obs=obs)
    except Exception as e:
        log.warning(f"[POINTING_72ED] Could not show the guide image on the GUI: {e}")


def _log_proper_motion(target, target_coord: SkyCoord, queried_name: str | None) -> None:
    """One INFO line saying which proper motion was applied to the target's
    catalogue position, and how far it moved the star since J2000."""
    if target.pmra is None and target.pmdec is None:
        log.info(f"[POINTING_72ED] No proper motion in the catalogue for {queried_name}: J2000 position used")
        return
    catalogue = SkyCoord(ra=target.ra, dec=target.dec, unit="deg", frame="icrs")
    d_ra, d_dec = catalogue.spherical_offsets_to(target_coord)
    log.info(
        f"[POINTING_72ED] Proper motion for {queried_name}: {d_ra.arcsec:+.1f}\" RA, {d_dec.arcsec:+.1f}\" Dec "
        f"since J2000 (pmRA* {target.pmra or 0.0:+.1f}, pmDec {target.pmdec or 0.0:+.1f} mas/yr)"
    )


async def _locate_target(
    guide_image: Path, target_coord: SkyCoord, corrected_coord: SkyCoord,
    sampling_arcsec: float | None, slit_x: float, slit_y: float, queried_name: str | None,
) -> tuple[float, float, str]:
    """Plate-solves guide_image and returns the target's pixel position in
    it, with the method used: a window centred on the slit (SIP order 2),
    else the whole image (SIP order FALLBACK_TWEAK_ORDER). Raises
    PlateSolveError when neither solves."""
    start = time.monotonic()
    if SOLVE_WINDOW_FRACTION is not None:
        window_path = guide_image.with_name(f"{guide_image.stem}_window.fits")
        with fits.open(guide_image) as hdul:
            header, data = hdul[0].header, hdul[0].data
            height, width = data.shape
            x0, y0, x1, y1 = _window_bounds(slit_x, slit_y, SOLVE_WINDOW_FRACTION, width, height)
            window_header = fits.Header()
            for key in _WINDOW_HEADER_KEYS:
                if key in header:
                    window_header[key] = header[key]
            fits.writeto(window_path, data[y0:y1, x0:x1], window_header, overwrite=True)
        try:
            await solve_wcs(
                str(window_path), ra_hint=corrected_coord.ra.deg, dec_hint=corrected_coord.dec.deg,
                sampling_arcsec=sampling_arcsec, radius_deg=PHASE2_SEARCH_RADIUS_DEG,
            )
        except PlateSolveError as error:
            reason = "window solve failed"
            log.warning(
                f"[POINTING_72ED] Window plate solve failed for {queried_name} ({error}) -- "
                f"solving the full image with SIP order {FALLBACK_TWEAK_ORDER}"
            )
        else:
            x, y = world_to_pixel(str(window_path), target_coord)
            log.info(
                f"[POINTING_72ED] Plate solve method for {queried_name}: {WINDOW_METHOD} "
                f"({x1 - x0}x{y1 - y0} px around the slit, {time.monotonic() - start:.1f}s)"
            )
            return x + x0, y + y0, WINDOW_METHOD
    else:
        reason = "no window configured"

    await solve_wcs(
        str(guide_image), sampling_arcsec=sampling_arcsec, radius_deg=PHASE2_SEARCH_RADIUS_DEG,
        tweak_order=FALLBACK_TWEAK_ORDER,
    )
    x, y = world_to_pixel(str(guide_image), target_coord)
    log.info(
        f"[POINTING_72ED] Plate solve method for {queried_name}: {FULL_METHOD} "
        f"({reason}, {time.monotonic() - start:.1f}s)"
    )
    return x, y, FULL_METHOD


class Pointing72edPlugin(SubPlugin):
    """Starts PHD2 guiding and nudges its lock position so the target star
    lands on the slit in force."""

    async def execute(self, obs: Observation) -> Observation:
        target = obs.scheduler_data.get("target")
        if not target:
            raise RuntimeError("POINTING_72ED: target missing from scheduler_data")

        if not obs.obs_dir:
            raise RuntimeError("POINTING_72ED: observation directory (obs_dir) not set")

        slew_data = obs.sequencer_data.get("slew_72ed")
        if not slew_data or "corrected_ra_deg" not in slew_data:
            raise RuntimeError(
                "POINTING_72ED: sequencer_data['slew_72ed'] corrected position missing -- "
                "slew_72ed must run before pointing_72ed"
            )

        queried_name = obs.scheduler_data.get("queried_name")
        phd2 = obs.hardware["phd2"]

        guiding_params = SUBPLUGIN_PARAMS.get("guiding", {})
        exposure_seconds = guiding_params["exposure_seconds"]
        sampling_arcsec = guiding_params.get("sampling_arcsec")
        slit_x, slit_y = slit_position(obs)
        slit_origin = obs.sequencer_data.get("slit_xy", {}).get("status", "default")

        # The target's position of the day: its catalogue position (epoch J2000) moved by
        # its proper motion -- what the star really is in tonight's image
        target_coord = target_position(target)
        _log_proper_motion(target, target_coord, queried_name)
        corrected_coord = SkyCoord(
            ra=slew_data["corrected_ra_deg"], dec=slew_data["corrected_dec_deg"], unit="deg", frame="icrs"
        )

        # Step 1: guide image, taken directly (not through PHD2), at the corrected position
        guide_image = await capture_guide_image(
            obs, exposure_seconds,
            ra_deg=corrected_coord.ra.deg, dec_deg=corrected_coord.dec.deg, target_name=queried_name,
            image_to_gui=False,
        )
        log.info(f"[POINTING_72ED] Guiding image acquisition: {guide_image.name}")

        # Where PHD2 may choose its guide star: below or above a band around the nominal
        # slit (see the module docstring), the zone with more stars tried first
        zones: dict[str, list[int]] = {}
        star_counts: dict[str, int] = {}
        if PHD2_EXCLUSION_BAND_PX:
            data = fits.getdata(guide_image)
            nominal_slit_y = guiding_params["slit_y"]
            zones = _guide_zones(nominal_slit_y, PHD2_EXCLUSION_BAND_PX, data.shape[1], data.shape[0])
            star_counts = await asyncio.to_thread(_count_stars, data, zones)
            if zones:
                order = sorted(zones, key=lambda side: star_counts[side], reverse=True)
                attempts = [(side, zones[side]) for side in order]
                band = f"band y {nominal_slit_y:.1f} +/- {PHD2_EXCLUSION_BAND_PX / 2:g} px"
                counts = ", ".join(f"{side} {star_counts[side]} stars" for side in zones)
                log.info(
                    f"[POINTING_72ED] PHD2 guide-star zones for {queried_name}: {counts} ({band}) "
                    f"-> {order[0]} first"
                )
            else:
                log.warning(
                    f"[POINTING_72ED] No room for a guide-star zone outside the slit band "
                    f"({PHD2_EXCLUSION_BAND_PX} px) -- PHD2 chooses on the whole image"
                )
        if not zones:
            attempts = [(None, None)]
        await _publish(obs, guide_image, {"zones": [_overlay_rect(z) for z in zones.values()]} if zones else None)

        # Step 2: start PHD2 guiding (auto-selects a guide star), waits for settle.
        # Timing added 2026-09-02 while investigating the real residual: this settle
        # is on the *current* position (no new mount target commanded), so it's expected to
        # be fast -- logged to confirm that against real timings rather than assume it.
        # INFO since 2026-09-07 (user's own call): unlike the other diagnostics added the
        # same day, settle timing stays operationally useful beyond the investigation itself.
        log.info(f"[POINTING_72ED] Starting PHD2 guiding on {queried_name}")
        # Guarded, unlike the second start_guiding() below: replaying this one after a camera
        # recovery is safe (nothing depends on PHD2's previous state yet), whereas the second
        # one follows set_lock_position() -- a recovery in between would lose that offset, and
        # replaying would then guide on the wrong position without any error.
        settle_start = time.monotonic()
        zone_side, zone = await run_with_guiding_recovery(
            obs, lambda: _start_guiding_in_zones(phd2, attempts, queried_name), "PHD2 start_guiding",
        )
        first_settle_s = time.monotonic() - settle_start
        log.info(f"[POINTING_72ED] PHD2 first settle took {first_settle_s:.1f}s")

        # Step 3: lock position PHD2 chose (its own guide star, generally not the target itself).
        # DEBUG only, added 2026-09-02: needed to later cross-check PHD2's own pixel-coordinate
        # convention against the plate-solve's (astropy, zero-indexed) -- see
        # project field-test notes for the 3-way comparison (PHD2 / Demetra / plate-solve)
        # this value feeds. Briefly promoted to INFO 2026-09-07, reverted the same day.
        lock_x, lock_y = await phd2.get_lock_position()
        log.debug(f"[POINTING_72ED] PHD2 lock position for {queried_name}: ({lock_x:.2f}, {lock_y:.2f})")
        if zone is not None:
            if _in_zone(lock_x, lock_y, zone):
                log.info(
                    f"[POINTING_72ED] PHD2 guide star for {queried_name} at ({lock_x:.1f}, {lock_y:.1f}), "
                    f"{zone_side} the slit"
                )
            else:
                log.warning(
                    f"[POINTING_72ED] PHD2 guide star for {queried_name} at ({lock_x:.1f}, {lock_y:.1f}) "
                    f"is outside the zone given to PHD2 ({zone_side} the slit, rows {zone[1]}-{zone[3] - 1})"
                )
        overlay = {"star": [lock_x, lock_y]}
        if zone is not None:
            overlay["zone"] = _overlay_rect(zone)
        await _publish(obs, guide_image, overlay)

        # Steps 4-5: plate solve this image (window around the slit, else the full image --
        # see _locate_target()), without recording the error (the pointing is already
        # corrected, mount accuracy isn't what's being measured here), with a tighter search
        # radius than slew_72ed's (see PHASE2_SEARCH_RADIUS_DEG above); then the pixel
        # position, in this image, of the real target star (target_coord,
        # not corrected_coord -- corrected_coord is only the artificial point we aimed the
        # mount at; using it here instead of the real star was a real bug, found 2026-08-12
        # by comparing against a live observation: it measured the residual against the aim
        # point, not the star, feeding PHD2 a spurious correction roughly the size of
        # slew_72ed's own pointing-error correction) -- then residual vs. the slit in force
        target_pixel_x, target_pixel_y, solve_method = await _locate_target(
            guide_image, target_coord, corrected_coord, sampling_arcsec, slit_x, slit_y, queried_name,
        )
        dx, dy = target_pixel_x - slit_x, target_pixel_y - slit_y
        # INFO since 2026-09-07 (was DEBUG): kept permanently, not just for the current
        # investigation -- the operationally useful "before" counterpart to
        # stop_phd2_guiding's own post-science residual (the "after").
        log.info(
            f"[POINTING_72ED] Phase 2 residual vs slit ({slit_x:.2f}, {slit_y:.2f}, {slit_origin}) "
            f"for {queried_name}: dx={dx:.1f}px dy={dy:.1f}px, method={solve_method}"
        )

        # Step 6: shift PHD2's lock position by the same offset as the desired field shift --
        # PHD2 will itself move the mount until its own star reaches this new position,
        # dragging the whole field (including the target) with it, onto the slit
        await phd2.set_lock_position(lock_x - dx, lock_y - dy, exact=True)

        # Step 7: wait for the new settle around the corrected lock position
        log.info(f"[POINTING_72ED] Refining PHD2 lock position on {queried_name}")
        settle_start = time.monotonic()
        await phd2.start_guiding()
        refine_settle_s = time.monotonic() - settle_start
        log.info(f"[POINTING_72ED] PHD2 refine settle took {refine_settle_s:.1f}s")
        # PHD2 settling time of this step, for the night's time budget: the rest of
        # the step's duration (recorded by the orchestrator) is fine pointing.
        obs.measurements["guiding_settle_s"] = round(first_settle_s + refine_settle_s, 1)

        # Step 8: done -- star in the slit, guiding active. Only the image this step
        # actually produced and how it was solved (the target is already in
        # scheduler_data, the slit in force in slit_xy's own casier).
        # The PHD2 lines: the zone it chose in ([x0, y0, x1, y1], x1/y1 excluded), the star
        # it chose, and where that star sits once the target is on the slit.
        obs.sequencer_data["pointing_72ed"] = {
            "guide_image": guide_image.name, "solve_method": solve_method,
            "phd2_zone": zone, "phd2_zone_side": zone_side, "star_counts": star_counts or None,
            "phd2_lock_start": [round(lock_x, 2), round(lock_y, 2)],
            "phd2_lock_final": [round(lock_x - dx, 2), round(lock_y - dy, 2)],
        }
        log.info(f"[POINTING_72ED] Star in the slit for {queried_name}, guiding active")
        return obs
