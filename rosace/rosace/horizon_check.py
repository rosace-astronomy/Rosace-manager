# SPDX-FileCopyrightText: 2026 The ROSACE project
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Checks the local horizon on the sky (`rosace --horizon`, see cli.py): points
the mount at each point of the horizon, takes an image with the guiding camera
(what the telescope sees), plate-solves it, shows it with a cross where the
slit is, and asks the observer whether the sky is clear there. Writes the
answers to a new horizon file, never over the current one.

The observer decides, never the plate solve: a field half hidden by a house
still solves. The solve gives the altitude really pointed at, which is the one
written. Altitudes come from astro_math.py, hence in the very convention the
schedulers compare with the horizon.

Only the mount, the guiding camera and the spectroscope are connected; the
mount is neither synced nor parked. Nothing here watches the Sun.

The dialogue is synchronous; every hardware call runs through one event loop
(_Hardware.run()), so Ctrl+C comes back at once, even during a slew, and the
mount can be told to stop.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np
from astropy.io import fits

from .astro_math import altitude_deg, azimuth_deg, equatorial_from_horizontal_deg
from .config import (
    BASE_DATA_DIR, DB_PATH, HORIZON_FILE, SEQUENCER_BACKEND, SIMULATED_EQUIPMENT, SITE_LATITUDE_DEG,
    SITE_LONGITUDE_DEG, SUBPLUGIN_PARAMS,
)
from .hardware.spectroscope import LightSource
from .horizon import (
    HorizonFileError, HorizonPoints, horizon_altitude_deg, horizon_name, load_horizon, write_horizon,
)
from .phd2.phd2_client import Phd2Client
from .plugins import hardware_connectivity
from .plugins.sequencer_plugins import plate_solve_helper
from .simulated_data import RUNNING_MAX_AGE_HOURS
from .time_helpers import astronomical_day_local_date

log = logging.getLogger("spectro.horizon_check")

DEVICES = ["mount", "guiding_camera", "spectroscope"]
DEFAULT_STEP_DEG = 10.0         # between the points of a zone
ALTITUDE_STEP_DEG = 2.0         # + and -
MAX_ALTITUDE_DEG = 85.0
MERIDIAN_MARGIN_DEG = 3.0       # never points closer (azimuth) to north or south
AZIMUTH_WARNING_DEG = 0.5       # solved azimuth this far (on the sky) from the one asked for
SOLVE_TIMEOUT_SECONDS = 10
DARK_COUNT = 3
EXPOSURE_MARGIN_SECONDS = 30    # a camera silent longer than this past its exposure is given up
PHD2_TIMEOUT_SECONDS = 5
PHD2_FREE_STATES = ("Stopped", "Selected")

# check_horizon() return codes
OK, FAILED, STUCK = 0, 1, 3     # STUCK: a device call is still blocked in its thread


class HorizonCheckError(Exception):
    """The check cannot start, or go on; the message is for the observer."""


class _CameraSilent(HorizonCheckError):
    pass


class _Finish(Exception):
    """The observer asked to finish."""


# ── The points to visit ──────────────────────────────────────────────────────

_AZIMUTHS = re.compile(r"(\d+(?:\.\d+)?)(?:-(\d+(?:\.\d+)?)(?:/(\d+(?:\.\d+)?))?)?")


def parse_azimuths(arguments: list[str]) -> list[float]:
    """The azimuths named on the command line: `340` (one), `25-75` (a zone,
    every 10 degrees, both ends included), `280-20/5` (every 5 degrees,
    through the north). Duplicates removed, none -> []."""
    azimuths: list[float] = []
    for argument in arguments:
        match = _AZIMUTHS.fullmatch(argument)
        if match is None:
            raise ValueError(f"{argument!r} is neither an azimuth (340) nor a zone (25-75, 25-75/5)")
        start = float(match[1])
        end = float(match[2]) if match[2] else start
        step = float(match[3]) if match[3] else DEFAULT_STEP_DEG
        if start > 360 or end > 360:
            raise ValueError(f"{argument!r}: an azimuth goes from 0 to 360")
        if step <= 0:
            raise ValueError(f"{argument!r}: the step must be positive")
        found = [start]
        if match[2]:
            span = 360.0 if (start, end) == (0.0, 360.0) else (end - start) % 360.0
            if span == 0:
                raise ValueError(f"{argument!r}: a zone needs two different azimuths")
            count = math.floor(span / step + 1e-9)
            found = [start + i * step for i in range(count + 1)]
            if start + span - found[-1] > 1e-6:
                found.append(start + span)
        for azimuth in found:
            azimuth = round(azimuth % 360.0, 6) % 360.0
            if azimuth not in azimuths:
                azimuths.append(azimuth)
    return azimuths


@dataclass(frozen=True)
class Visit:
    azimuth: float     # the horizon point
    aim: float         # where the telescope points: away from the meridian
    altitude: float    # where it starts

    @property
    def side(self) -> str:
        return "east" if self.aim < 180 else "west"


def build_visits(azimuths: list[float], altitude_at: Callable[[float], float], floor: float,
                 first_side: str = "east") -> list[Visit]:
    """The pointings, one side of the meridian then the other (each change of
    side flips the mount). Azimuths 0 and 180 are visited on both sides."""
    visits = []
    for azimuth in azimuths:
        nearest = 180.0 * round(azimuth / 180.0)     # 0, 180 or 360
        offset = azimuth - nearest
        if offset == 0:
            aims = [nearest - MERIDIAN_MARGIN_DEG, nearest + MERIDIAN_MARGIN_DEG]
        elif abs(offset) < MERIDIAN_MARGIN_DEG:
            aims = [nearest + math.copysign(MERIDIAN_MARGIN_DEG, offset)]
        else:
            aims = [azimuth]
        altitude = round(min(max(altitude_at(azimuth), floor), MAX_ALTITUDE_DEG), 1)
        visits += [Visit(azimuth, aim % 360.0, altitude) for aim in aims]
    return sorted(visits, key=lambda v: (v.side != first_side, v.aim))


# ── The result ───────────────────────────────────────────────────────────────

def day_files(today: str, horizon_file: Optional[Path]) -> tuple[Path, Optional[Path]]:
    """(next file to create, today's latest file or None). Today's files are
    <horizon file>_<date> (<horizon file>_simulated_<date> with simulated
    equipment, so that a trial is never taken for a measurement), then _<date>_2, _3...: a new one never replaces an
    earlier one, and an earlier one is never the configured horizon file."""
    directory = horizon_file.parent if horizon_file else BASE_DATA_DIR / "horizon"
    stem = re.sub(r"(_simulated)?_\d{4}-\d{2}-\d{2}(_\d+)?$", "", horizon_file.stem) if horizon_file else "horizon"
    if SIMULATED_EQUIPMENT:
        stem += "_simulated"
    suffix = horizon_file.suffix if horizon_file else ".txt"
    latest, number = None, 1
    while True:
        path = directory / f"{stem}_{today}{f'_{number}' if number > 1 else ''}{suffix}"
        if not path.exists() and path != horizon_file:
            return path, latest
        # Today's file once configured is the new reference: the files before
        # it are superseded, and it is never written to.
        latest = None if path == horizon_file else path
        number += 1


@dataclass
class Results:
    """The answers so far, and the file they make with the starting profile."""
    path: Path
    name: str
    base: dict[float, float]
    visits: list[Visit]
    source: str
    accepted: dict[Visit, tuple[float, str]] = field(default_factory=dict)

    def new_points(self) -> dict[float, tuple[float, str]]:
        """{azimuth: (altitude, note)} of the points checked. A point visited
        on both sides of the meridian counts once both are done, with the
        higher altitude."""
        points = {}
        for azimuth in {v.azimuth for v in self.accepted}:
            visits = [v for v in self.visits if v.azimuth == azimuth]
            if all(v in self.accepted for v in visits):
                points[azimuth] = max(self.accepted[v] for v in visits)
        return points

    def save(self) -> bool:
        """Writes the whole profile; False when there is nothing to write yet
        (a point visited on both sides, only one of them done)."""
        new = self.new_points()
        points = {**self.base, **{azimuth: altitude for azimuth, (altitude, _) in new.items()}}
        if not new:
            return False
        write_horizon(
            self.path, self.name, list(points.items()),
            comments=(["SIMULATED EQUIPMENT: not a measurement"] if SIMULATED_EQUIPMENT else [])
                     + ["Local horizon (azimuth altitude), checked with rosace --horizon",
                      f"Started from {self.source}; points without a comment were not checked this time"],
            notes={azimuth: note for azimuth, (_, note) in new.items()},
        )
        return True

    def table(self) -> str:
        rows = ["azimuth   before    now"]
        for azimuth, (altitude, note) in sorted(self.new_points().items()):
            old = f"{self.base[azimuth]:6.1f}" if azimuth in self.base else "     -"
            rows.append(f"{azimuth:7g}   {old} {altitude:6.1f}   {note}")
        return "\n".join(rows)


# ── The hardware ─────────────────────────────────────────────────────────────

@dataclass
class Shot:
    """One image: where it points, as the mount was told and as it solved."""
    path: Path
    altitude: float                 # under the slit when solved, else as commanded
    azimuth: float
    solved: bool
    offset: Optional[tuple[float, float]] = None   # solved - commanded (azimuth on the sky, altitude)


class _Hardware:
    """The three devices, driven synchronously through one event loop."""

    def __init__(self, directory: Path, solve: bool) -> None:
        self.loop = asyncio.new_event_loop()
        self.directory = directory
        self.solve = solve
        self.adapters: dict[str, Any] = {}
        self.params: dict[str, dict] = {}
        self.connected_here: set[str] = set()
        self.darks: dict[float, np.ndarray] = {}
        self.target: Optional[tuple[float, float]] = None
        self.stuck = False
        self._count = 0

    def run(self, coroutine) -> Any:
        """Ctrl+C raises KeyboardInterrupt from here at once; the blocking call
        may still be running in its thread."""
        task = self.loop.create_task(coroutine)
        try:
            return self.loop.run_until_complete(task)
        except KeyboardInterrupt:
            self.stuck = True
            task.cancel()
            raise

    def connect(self) -> None:
        try:
            self.adapters, self.params, self.connected_here = self.run(
                hardware_connectivity.connect_devices(DEVICES, "HORIZON"))
        except RuntimeError as e:
            raise HorizonCheckError(f"hardware: {e}") from e

    def close(self) -> None:
        """Disconnects what this tool connected itself -- unless a call is
        still blocked: the device is then left alone."""
        if self.stuck:
            return
        for name in sorted(self.connected_here):
            try:
                self.run(self.adapters[name].disconnect())
            except Exception as e:
                log.error(f"[HORIZON] Failed to disconnect '{name}': {e}")
        self.loop.close()

    def first_side(self) -> str:
        """The side of the meridian the telescope points to now (a mount west
        of its pier points east)."""
        try:
            return "west" if self.run(self.adapters["mount"].get_pier_side()) == "east" else "east"
        except Exception as e:
            log.warning(f"[HORIZON] Pier side unknown: {e}")
            return "east"

    def point(self, altitude: float, azimuth: float) -> None:
        mount = self.adapters["mount"]
        self.target = None
        ra, dec = equatorial_from_horizontal_deg(altitude, azimuth, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG)
        try:
            self.run(mount.slew_to(ra, dec))
        except KeyboardInterrupt:
            try:
                self.run(mount.abort())
                print("\nStop sent to the mount.")
            except Exception as e:
                log.error(f"[HORIZON] abort failed: {e}")
                print(f"\n*** THE STOP COULD NOT BE SENT ({e}): use the mount's power switch ***")
            raise
        self.target = (ra, dec)

    def _expose(self, exposure: float, light_source: LightSource) -> Any:
        self.run(self.adapters["spectroscope"].set_light_source(light_source))
        try:
            return self.run(asyncio.wait_for(self.adapters["guiding_camera"].expose(exposure),
                                             exposure + EXPOSURE_MARGIN_SECONDS))
        except asyncio.TimeoutError:
            self.stuck = True
            raise _CameraSilent("the guiding camera does not answer") from None

    def dark(self, exposure: float) -> Optional[np.ndarray]:
        """Median dark of this exposure time, taken the first time it is
        needed -- hot pixels defeat the plate solve. None when not solving, or
        when the spectroscope cannot hide the sky."""
        if not self.solve or not self.params.get("spectroscope", {}).get("obstructs_light", True):
            return None
        if exposure not in self.darks:
            print(f"Taking {DARK_COUNT} darks of {exposure:g} s...")
            frames = [np.array(self._expose(exposure, LightSource.DARK)[0].data, dtype=np.float64)
                      for _ in range(DARK_COUNT)]
            self.darks[exposure] = np.median(frames, axis=0)
        return self.darks[exposure]

    def shoot(self, exposure: float) -> Shot:
        ra, dec = self.target
        dark = self.dark(exposure)
        started = datetime.now(timezone.utc)
        image = self._expose(exposure, LightSource.SKY)
        at = started + timedelta(seconds=exposure / 2)
        if dark is not None and dark.shape == image[0].data.shape:
            raw = image[0].data
            image[0].data = np.clip(raw.astype(np.float64) - dark, 0, None).astype(raw.dtype)
        self._count += 1
        azimuth, altitude = _horizontal(ra, dec, at)
        path = self.directory / f"{started:%Y%m%dT%H%M%S}_{self._count:03d}_az{azimuth:05.1f}_alt{altitude:04.1f}.fits"
        image.writeto(path, overwrite=True)
        if not self.solve:
            return Shot(path, altitude, azimuth, False)
        guiding = SUBPLUGIN_PARAMS.get("guiding", {})
        try:
            self.run(plate_solve_helper.solve_wcs(
                str(path), ra_hint=ra, dec_hint=dec, sampling_arcsec=guiding.get("sampling_arcsec"),
                timeout=SOLVE_TIMEOUT_SECONDS))
            coord = plate_solve_helper.solve_result(str(path), guiding.get("slit_x"), guiding.get("slit_y"))
        except plate_solve_helper.PlateSolveError:
            for leftover in (".axy", "-indx.xyls"):
                path.with_name(path.stem + leftover).unlink(missing_ok=True)
            return Shot(path, altitude, azimuth, False)
        solved_azimuth, solved_altitude = _horizontal(coord.ra.deg, coord.dec.deg, at)
        on_sky = ((solved_azimuth - azimuth + 180) % 360 - 180) * math.cos(math.radians(altitude))
        return Shot(path, solved_altitude, solved_azimuth, True, (on_sky, solved_altitude - altitude))


def _horizontal(ra: float, dec: float, at: datetime) -> tuple[float, float]:
    return (azimuth_deg(ra, dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at),
            altitude_deg(ra, dec, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, at))


# ── The image shown ──────────────────────────────────────────────────────────

_VIEW_PAGE = """<!doctype html><meta charset="utf-8"><title>rosace --horizon</title>
<body style="margin:0;background:#111"><img id="i" src="last.png" style="max-width:100vw;max-height:100vh">
<script>setInterval(() => { document.getElementById("i").src = "last.png?" + Date.now(); }, 1000);</script>
"""


def draw_preview(shot: Shot, title: str) -> Path:
    """last.png next to the image: stretched, FITS row 0 at the bottom, a cross
    where the slit is (the frame's centre when the slit is not configured)."""
    from matplotlib.figure import Figure

    data = np.asarray(fits.getdata(shot.path), dtype=float)
    guiding = SUBPLUGIN_PARAMS.get("guiding", {})
    height, width = data.shape
    x = guiding.get("slit_x", (width - 1) / 2)
    y = guiding.get("slit_y", (height - 1) / 2)
    low, high = np.percentile(data, [1, 99.5])
    figure = Figure(figsize=(10, 10 * height / width + 0.5), dpi=100)
    axes = figure.add_axes((0, 0, 1, 1 - 0.5 / figure.get_figheight()))
    axes.imshow(data, cmap="gray", origin="lower", vmin=low, vmax=max(high, low + 1), aspect="auto")
    axes.plot(x, y, marker="+", markersize=60, markeredgewidth=1.5, color="red")
    axes.set_axis_off()
    figure.suptitle(title, fontsize=12, y=0.99)
    path = shot.path.with_name("last.png")
    temporary = path.with_name("last.tmp.png")
    figure.savefig(temporary)
    temporary.replace(path)
    return path


def open_view(directory: Path) -> None:
    """Opens the page showing the last image in the browser; its path is
    printed in every case (no display, remote terminal...)."""
    page = directory / "view.html"
    page.write_text(_VIEW_PAGE, encoding="utf-8")
    print(f"The images are shown by {page}")
    try:
        subprocess.Popen(["xdg-open", str(page)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        log.warning(f"[HORIZON] The page could not be opened: {e}")


# ── The dialogue ─────────────────────────────────────────────────────────────

_HELP = ("  o clear, keep   + / - 2 deg higher / lower (+5, -0.5: that much)   e 0.005 other exposure\n"
         "  i new image     p skip this point   r previous point   q finish")


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip().lower()
    except EOFError:
        raise _Finish from None


def _confirm(question: str) -> bool:
    return _ask(f"{question} [y/N] ") in ("y", "yes", "o", "oui")


class _Check:
    """The visits one after the other, and the observer's answers."""

    def __init__(self, hardware: _Hardware, results: Results, exposure: float, floor: float,
                 side: Optional[str]) -> None:
        self.hardware, self.results, self.exposure, self.floor = hardware, results, exposure, floor
        self.side = side      # the side of the meridian the telescope is on
        self.view_opened = False

    def run(self) -> None:
        index = 0
        while index < len(self.results.visits):
            visit = self.results.visits[index]
            if visit.side != self.side:
                if not _confirm(f"\nNext point on the {visit.side} side: the mount will flip. Go on?"):
                    raise _Finish
                self.side = visit.side
            forward = self._visit(visit, f"Point {index + 1}/{len(self.results.visits)}")
            index = index + 1 if forward else max(index - 1, 0)

    def _visit(self, visit: Visit, label: str) -> bool:
        """One point, until the observer has an answer. True: next point,
        False: previous one."""
        if visit.aim != visit.azimuth:
            print(f"\nAzimuth {visit.azimuth:g} is too close to the meridian: pointing at {visit.aim:g} instead.")
        altitude, move = visit.altitude, True
        shot: Optional[Shot] = None
        while True:
            print(f"\n{label} -- azimuth {visit.aim:g}, altitude {altitude:g}")
            shot = self._take(altitude, visit.aim, move)
            move = False
            while True:
                answer = _ask(f"{_HELP}\n> ")
                if answer == "o":
                    if shot is None:
                        print("No image here: i to try again, p to skip.")
                        continue
                    note = "checked, solved" if shot.solved else "checked, not solved"
                    self.results.accepted[visit] = (shot.altitude, note)
                    if not self.results.save():
                        print("(written once seen on the other side of the meridian too)")
                    print(f"Kept: azimuth {visit.azimuth:g}, altitude {shot.altitude:.1f} ({note})")
                    return True
                if answer == "p":
                    return True
                if answer == "r":
                    return False
                if answer == "q":
                    raise _Finish
                if answer == "i":
                    move = self.hardware.target is None
                    break
                if re.fullmatch(r"[+-](\d+(\.\d+)?)?", answer):
                    step = float(answer[1:] or ALTITUDE_STEP_DEG)
                    wanted = altitude + (step if answer[0] == "+" else -step)
                    bounded = min(max(wanted, self.floor), MAX_ALTITUDE_DEG)
                    if bounded != wanted:
                        print(f"Altitude limited to {bounded:g} ({self.floor:g} to {MAX_ALTITUDE_DEG:g}).")
                    if bounded == altitude:
                        continue
                    altitude, move = bounded, True
                    break
                exposure = re.fullmatch(r"e\s*(\d+(?:\.\d+)?)", answer)
                if exposure and 0 < float(exposure[1]) <= 3600:
                    self.exposure, move = float(exposure[1]), self.hardware.target is None
                    break
                print("Not understood.")

    def _take(self, altitude: float, azimuth: float, move: bool) -> Optional[Shot]:
        """Points if needed, takes the image and shows it. None when the mount
        or the camera refused: the observer chooses what to do."""
        try:
            if move:
                self.hardware.point(altitude, azimuth)
            shot = self.hardware.shoot(self.exposure)
        except HorizonCheckError:
            raise
        except Exception as e:
            log.error(f"[HORIZON] azimuth {azimuth:g} altitude {altitude:g}: {e}")
            print(f"  failed: {e}")
            return None
        if shot.solved:
            on_sky, height = shot.offset
            state = (f"solved: azimuth {shot.azimuth:.1f}, altitude {shot.altitude:.1f} under the slit "
                     f"(mount off by {on_sky:+.2f} / {height:+.2f} deg)")
            if abs(on_sky) > AZIMUTH_WARNING_DEG:
                state += "\n  WARNING: the mount points away from the azimuth asked for -- sync it first"
        elif self.hardware.solve:
            state = "NOT solved (hidden, clouds, or too few stars): altitude as given by the mount"
        else:
            state = "no plate solve: altitude as given by the mount"
        print(f"  {state}")
        try:
            draw_preview(shot, f"azimuth {shot.azimuth:.1f}  altitude {shot.altitude:.1f}  "
                               f"{self.exposure:g} s  {'solved' if shot.solved else 'not solved'}")
            if not self.view_opened:
                self.view_opened = True
                open_view(shot.path.parent)
        except Exception as e:
            log.warning(f"[HORIZON] Preview failed: {e}")
            print(f"  the preview could not be drawn ({e}); image: {shot.path}")
        return shot


# ── Preliminary checks ───────────────────────────────────────────────────────

def _session_running(db_path: Path) -> bool:
    if not db_path.is_file():
        return False
    since = (datetime.now(timezone.utc) - timedelta(hours=RUNNING_MAX_AGE_HOURS)).isoformat()
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return db.execute("SELECT 1 FROM sessions WHERE status = 'running' AND started_at > ?",
                          (since,)).fetchone() is not None
    finally:
        db.close()


def _check_phd2(hardware: _Hardware) -> None:
    """Refuses while PHD2 uses the guiding camera. Only reads its state."""
    phd2 = hardware_connectivity._load_hardware_config().get("PHD2_config")
    if not phd2:
        return

    async def app_state() -> str:
        client = Phd2Client(phd2["host"], phd2["port"], settle=phd2["settle"])
        try:
            await client.connect(engage_equipment=False)
            return await client.get_app_state()
        finally:
            if client._writer is not None:
                await client.disconnect()

    try:
        state = hardware.run(asyncio.wait_for(app_state(), PHD2_TIMEOUT_SECONDS))
    except Exception as e:
        log.info(f"[HORIZON] PHD2 state unknown: {e}")
        print("PHD2 does not answer: make sure it is not using the guiding camera.")
        return
    if state not in PHD2_FREE_STATES:
        raise HorizonCheckError(f"PHD2 is using the guiding camera (state: {state}): stop it first")


def _starting_profile(today: str, new: bool, floor: float) -> tuple[Path, str, dict[float, float], str]:
    """(file to write, profile name, starting points, where they come from):
    today's latest file when there is one -- a check made in several runs --,
    else the configured horizon, completed and corrected in a new file. With
    `new`, or when there is neither, a blank profile: every 10 degrees, at the
    minimum altitude."""
    next_path, latest = day_files(today, HORIZON_FILE)
    source = None if new else latest or HORIZON_FILE
    if source is None:
        blank = {float(azimuth): floor for azimuth in range(0, 360, int(DEFAULT_STEP_DEG))}
        return next_path, "Horizon", blank, f"a blank profile (every {DEFAULT_STEP_DEG:g} deg, altitude {floor:g})"
    try:
        points: HorizonPoints = load_horizon(source)
    except HorizonFileError as e:
        raise HorizonCheckError(str(e)) from e
    return latest or next_path, horizon_name(source), dict(points), source.name


def _log_to_file(directory: Path) -> tuple[logging.Logger, logging.Handler, bool]:
    """The tool's own log, never rosace.log (a server may be running)."""
    logger = logging.getLogger("spectro")
    handler = logging.FileHandler(directory / "horizon_check.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    propagate = logger.propagate
    logger.addHandler(handler)
    logger.propagate = False
    return logger, handler, propagate


def check_horizon(azimuths: list[float], exposure: Optional[float] = None, solve: bool = True,
                  new: bool = False) -> int:
    """`rosace --horizon`. azimuths: [] = every point of the starting profile
    (_starting_profile(); new: a blank one).
    Returns OK, FAILED (said on the screen), or STUCK (the same, with a device
    call still blocked in its thread)."""
    hardware: Optional[_Hardware] = None
    results: Optional[Results] = None
    logger_state = None
    code = OK
    try:
        if SEQUENCER_BACKEND != "indi":
            raise HorizonCheckError("needs real equipment (sequencer_backend: indi)")
        if _session_running(DB_PATH):
            raise HorizonCheckError("a session is running -- run this again once it has closed")
        if solve and shutil.which(plate_solve_helper.SOLVE_FIELD_BIN) is None:
            raise HorizonCheckError("solve-field not found: install astrometry.net, or use --no-solve")
        exposure = exposure or SUBPLUGIN_PARAMS.get("guiding", {}).get("exposure_seconds")
        if not exposure:
            raise HorizonCheckError("no exposure time: give --exposure, or set "
                                    "subplugin_params.guiding.exposure_seconds")
        today = astronomical_day_local_date()
        floor = float(SUBPLUGIN_PARAMS.get("selector", {}).get("min_altitude_deg", 10))
        path, name, base, source = _starting_profile(today, new, floor)
        azimuths = azimuths or sorted(base)
        points = sorted(base.items())

        def altitude_at(azimuth: float) -> float:
            return horizon_altitude_deg(points, azimuth)

        visits = build_visits(azimuths, altitude_at, floor)
        print(f"Starting from: {source}\nWriting to:    {path}\n")
        for visit in visits:
            aimed = f" (pointing at {visit.aim:g})" if visit.aim != visit.azimuth else ""
            print(f"  azimuth {visit.azimuth:5g}{aimed}  altitude {visit.altitude:5.1f}  {visit.side}")
        print(f"\n{len(visits)} pointings, {exposure:g} s images, "
              + ("plate-solved." if solve else "no plate solve.")
              + "\nTHE MOUNT WILL MOVE: stay next to it, a hand on its power switch."
                "\nBy day, the Sun is yours to watch: nothing here checks it.")
        if not _confirm("Start?"):
            raise _Finish

        directory = BASE_DATA_DIR / "horizon" / f"check{'_simulated' if SIMULATED_EQUIPMENT else ''}_{today}"
        directory.mkdir(parents=True, exist_ok=True)
        logger_state = _log_to_file(directory)
        hardware = _Hardware(directory, solve)
        _check_phd2(hardware)
        hardware.connect()
        mount = hardware.adapters["mount"]
        if hardware.run(mount.is_parked()):
            if not _confirm("The mount is parked. Unpark it?"):
                raise _Finish
            hardware.run(mount.unpark())
        side = hardware.first_side()
        results = Results(path, name, base, build_visits(azimuths, altitude_at, floor, side), source)
        _Check(hardware, results, exposure, floor, side).run()
        print("\nEvery point visited.")
    except _Finish:
        print("\nFinished.")
    except KeyboardInterrupt:
        print("\nInterrupted.")
        code = FAILED
    except Exception as e:
        log.error(f"[HORIZON] {e}")
        print(f"[FAIL] {e}")
        code = FAILED
    finally:
        if results is not None and results.new_points():
            print(f"\n{results.table()}")
            if results.path.is_file():
                print(f"\n[OK] written: {results.path}\n"
                      + ("Simulated equipment: not a measurement." if SIMULATED_EQUIPMENT else
                         "To use it, set observatory.horizon_file to it, then run rosace --check-config."))
        if hardware is not None:
            hardware.close()
            if hardware.stuck:
                code = STUCK
        if logger_state is not None:
            logger, handler, propagate = logger_state
            logger.removeHandler(handler)
            logger.propagate = propagate
            handler.close()
    return code
