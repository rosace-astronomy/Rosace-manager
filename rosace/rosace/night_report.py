# SPDX-FileCopyrightText: 2026 The ROSACE project
# SPDX-License-Identifier: GPL-3.0-or-later

"""
The night report: one PDF per night, <date>_night_report.pdf in the night's
directory, rewritten at every CLOSE_SESSION of the night (build_night_report(),
right after the time budget) and by `rosace --night-report DATE` for a past
night. Pages, in order:
  1. thumbnails of the final spectra, at most 24 per page (6 rows x 4
     columns, always the same size), one per successful observation, in time
     order: name, UT start, pier side, the spectrum coloured by program, H-alpha
     dashed when covered, "clouds" when the flux per second of the series
     varied by more than CLOUD_FLUX_RATIO, "no spectrum" without a final
     spectrum;
  2. a comment, written by fixed rules -- failures and their probable cause,
     sky (probably cloudy and clear periods, Moon), anomalies (one line per
     rule that fires, thresholds below);
  3. the sky background, when any was measured (sky_background table): the
     level on the successful observations' guide images, above the altitudes
     of the Moon, the Sun and the target and its distance to the Moon. A
     failed acquisition is a red cross, its level measured here on its last
     guide image (sky_level.measure_attempt()); BURST_MIN_FAILURES failures in
     a row or more are one black cross with their count, per slice of
     FAILURE_SLICE_MINUTES;
  4. the night's time budget (time_budget.draw_budget_page()), when the night
     has a recorded time line.

Generic: knows no sub-plugin and no program. Reads rosace.db
(db_get_night_report_data()), each observation's final_spectrum document and
that file's FITS header (R, SNR, guiding, dispersion law RMS, rejected
frames, sensor temperature), the YAML dossier's top-level session_data, and
only the level and [TAG] of the log lines. One compatibility exception: an
observation recorded before final_spectrum was declared as a document
(2026-12-13) is looked up under reduction_data's shared key final_spectrum in
its dossier. Never blocking (the caller catches and logs any error).
"""

import asyncio
import logging
import re
import statistics
import textwrap
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from importlib import metadata
from pathlib import Path

import numpy as np
import yaml
from astropy.io import fits
from matplotlib import dates as mdates
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.offsetbox import AnnotationBbox, DrawingArea
from matplotlib.patches import Circle, Polygon, Rectangle
from matplotlib.patheffects import withStroke

from .astro_math import (altitude_deg, angular_separation_deg, moon_equatorial_deg, moon_illuminated_fraction,
                         sun_equatorial_deg)
from .config import OBSERVATORY, SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, SITE_NAME
from .database import db_get_night_report_data, db_get_night_session_dirs
from .session_log_extractor import read_log_lines
from .sky_level import measure_attempt
from .time_budget import NightBudget, draw_budget_page, load_night_budget

log = logging.getLogger("spectro.night_report")

# --- Layout --------------------------------------------------------------
PAGE_SIZE = (8.27, 11.69)          # A4 portrait, inches
GRID_ROWS, GRID_COLUMNS = 6, 4
THUMBNAILS_PER_PAGE = GRID_ROWS * GRID_COLUMNS
GRID_TOP, GRID_BOTTOM = 0.775, 0.075   # same area on every page: same cell size
PROGRAM_COLORS = ["#257de0", "#f47230", "#2a9d5c", "#b8326b", "#8e6bbf", "#c9a227", "#3aa6b9", "#7a7a7a"]
INK, INK2, GRID_INK, FRAME, ALERT = "#191919", "#666666", "#e4e4e4", "#b5b5b5", "#c0392b"
SKY_BLUE, SKY_NAME, MOON_ORANGE, DISTANCE_GREEN, SUN_YELLOW, FAILED_RED = (
    "#2a78d6", "#1b64be", "#eb6834", "#1baf7a", "#f2a600", "#d62728")
MOON_LIT, MOON_DARK = "#f6e7b0", "#4a4a48"   # the phase's disc
HALO = [withStroke(linewidth=2.5, foreground="white")]   # keeps a text readable over a line
CURVE_MIN_ALTITUDE_DEG = -20       # the Moon and the Sun are drawn above this altitude only
H_ALPHA_ANGSTROM = 6562.8
COMMENT_WRAP = 100                 # characters per comment line
COMMENT_LINE_STEP = 0.0165         # figure fraction between two comment lines
MAX_NAMES = 8                      # names listed in one anomaly line, then "and N more"

# --- Rules ---------------------------------------------------------------
# A series whose smallest flux per second is under this fraction of its largest is "clouds".
CLOUD_FLUX_RATIO = 0.8
# Failures in a row from this many on are reported as a burst.
BURST_MIN_FAILURES = 3
# On the sky page, a longer burst is cut into slices of at most this duration.
FAILURE_SLICE_MINUTES = 30
# A target failing this many times or more is named.
REPEATED_FAILURES = 3
# Two sky events further apart than this start a new period.
SKY_PERIOD_GAP_MINUTES = 30
# (substring of the error message, probable cause, cloud-related).
FAILURE_CAUSES = [
    ("no WCS solution", "no plate solution (clouds, or too few stars)", True),
    ("solve-field timed out", "plate solve timeout (clouds, or too few stars)", True),
    ("failed to settle", "PHD2 guiding did not settle (clouds, or a star lost)", True),
    ("BLOB", "camera image not received", False),
]
SLIT_OFFSET_MAX_PERCENT = 50       # star further from the slit centre, in % of the half-width
PIER_OFFSET_MIN_OBSERVATIONS = 3   # per pier side, for the pier-side rule
PIER_OFFSET_MAX_DIFFERENCE_PX = 1.0
GUIDING_MAX_RMS_ARCSEC = 1.5
GUIDING_MAX_ERROR_ARCSEC = 5.0
FOCUS_MAX_FWHM_PX = 3.5
FOCUS_MAX_DRIFT = 0.30             # relative change, first third to last third of the night
FOCUS_MIN_VALUES = 6
POINTING_MAX_RATIO = 2.0           # night median vs the previous days' median
POINTING_MIN_ARCMIN = 5.0          # never flagged below this
POINTING_MIN_HISTORY = 5
LAW_MAX_RMS = {"A": 0.5, "nm": 0.05}
RESOLVING_POWER_TOLERANCE = 0.15   # measured R vs the typical one
MIN_SNR = 20
SENSOR_TEMPERATURE_TOLERANCE_C = 2.0
GAP_MIN_MINUTES = 10               # a stop of Rosace longer than this is named

_LOG_LINE_RE = re.compile(r"^\S+ \S+ - (WARNING|ERROR|CRITICAL) - (?:\[([A-Z0-9_]+)\])?")
_LAW_RMS_RE = re.compile(r"RMS ([0-9.]+) (A|nm)\b")


@dataclass
class ObsInfo:
    id: str
    name: str
    program: str
    created: datetime
    ended: datetime | None
    status: str                    # success, failed, interrupted
    error: str = ""
    row: dict = field(default_factory=dict)       # the observations row (measurements)
    spectrum_file: str | None = None
    header: fits.Header | None = None
    wavelength: np.ndarray | None = None
    flux: np.ndarray | None = None
    flux_ratio: float | None = None               # min/max flux per second of the series
    saturated: int = 0
    frames: int = 0
    camera_target_c: float | None = None

    @property
    def end(self) -> datetime:
        return self.ended or self.created


@dataclass
class FailureMark:
    """One cross of the sky page: a failure, or several in a row (count)."""
    at: datetime
    count: int
    altitude_deg: float | None = None
    rate: float | None = None      # ADU / s / arcsec^2, None when not measured


@dataclass
class Night:
    directory: Path
    sessions: list[dict]
    observations: list[ObsInfo]
    pointing_errors: list[dict]
    pointing_history: list[dict]
    log_lines: list[str]
    missing_logs: list[str]
    current_session_id: str | None = None
    aerosol_depths: list[dict] = field(default_factory=list)
    sky_backgrounds: list[dict] = field(default_factory=list)
    failure_marks: list[FailureMark] = field(default_factory=list)

    @property
    def date(self) -> str:
        return self.directory.name[:10]

    @property
    def site(self) -> str:
        return self.directory.name[11:] or SITE_NAME

    @property
    def successes(self) -> list[ObsInfo]:
        return [o for o in self.observations if o.status == "success"]

    @property
    def failures(self) -> list[ObsInfo]:
        return [o for o in self.observations if o.status == "failed"]


@dataclass
class Comments:
    failures: list[str]
    sky: list[str]
    anomalies: list[str]


# --- Collecting ----------------------------------------------------------

def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _hm(t: datetime) -> str:
    return f"{t:%H:%M}"


def _status(row: dict) -> str:
    if row.get("outcome") == "success" or row.get("sequencer_status") == "done":
        return "success"
    if row.get("outcome") == "failed" or row.get("sequencer_status") == "error":
        return "failed"
    return "interrupted"


def _read_dossier(directory: Path, yaml_file: str | None) -> dict:
    if not yaml_file:
        return {}
    try:
        with open(directory / Path(yaml_file).name, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as e:
        log.debug(f"[NIGHT_REPORT] Dossier {yaml_file} unreadable: {e}")
        return {}


def _load_spectrum(info: ObsInfo, path: Path) -> None:
    try:
        data, header = fits.getdata(path, header=True)
    except (OSError, ValueError) as e:
        log.warning(f"[NIGHT_REPORT] Final spectrum {path.name} unreadable: {e}")
        return
    data = np.asarray(data, dtype=float).ravel()
    if header.get("NAXIS") != 1 or "CRVAL1" not in header or "CDELT1" not in header:
        log.warning(f"[NIGHT_REPORT] {path.name} is not a 1D spectrum with a wavelength axis")
        return
    info.header = header
    info.flux = data
    info.wavelength = header["CRVAL1"] + header["CDELT1"] * (np.arange(data.size) + 1 - header.get("CRPIX1", 1))


def _display_name(name: str) -> str:
    """The name without Simbad's object-type prefix ("* zet Tau" -> "zet Tau")."""
    words = name.split()
    return " ".join(words[1:] if len(words) > 1 and words[0] in ("*", "V*", "**") else words)


def _observation(directory: Path, row: dict, documents: dict, flux_rows: list[dict]) -> ObsInfo:
    info = ObsInfo(
        id=row["id"], name=_display_name(row.get("queried_name") or row["target_name"]),
        program=row.get("program_name") or "?", created=_time(row["created_at"]),
        ended=_time(row.get("ended_at")), status=_status(row),
        error=row.get("error_message") or "", row=row,
    )
    rates = [r["total_adu"] / r["exposure_s"] for r in flux_rows
             if r.get("exposure_s") and r.get("total_adu") is not None]
    if len(rates) >= 2 and max(rates) > 0:
        info.flux_ratio = min(rates) / max(rates)
    info.saturated = sum(1 for r in flux_rows if r.get("saturated"))
    info.frames = len(flux_rows)
    if info.status != "success":
        return info
    dossier = _read_dossier(directory, row.get("yaml_file"))
    info.camera_target_c = (dossier.get("session_data") or {}).get("camera_target_temperature_deg_c")
    # The final_spectrum document; before 2026-12-13, the shared key in the dossier.
    info.spectrum_file = documents.get(info.id) or (dossier.get("reduction_data") or {}).get("final_spectrum")
    if info.spectrum_file:
        path = directory / Path(info.spectrum_file).name
        if path.is_file():
            _load_spectrum(info, path)
        else:
            log.warning(f"[NIGHT_REPORT] Final spectrum {path.name} of {info.name} not found")
    return info


def _night_log_lines(directory: Path, sessions: list[dict], current_session_id: str | None,
                     since: datetime | None) -> tuple[list[str], list[str]]:
    """The night's log lines: the current session's from rosace.log, the
    others' from their session log in the night's directory."""
    lines, missing = [], []
    for session in sessions:
        if session["id"] == current_session_id and since is not None:
            lines += read_log_lines(since)[0]
            continue
        files = sorted(directory.glob(f"*_{session['id']}_session.log"))
        if not files:
            missing.append(session["id"])
            continue
        lines += files[0].read_text(errors="replace").splitlines()
    return lines, missing


def failure_groups(observations: list[ObsInfo]) -> list[list[ObsInfo]]:
    """The night's failures, one group per cross of the sky page: from
    BURST_MIN_FAILURES in a row (no success in between) on, those of a slice of
    FAILURE_SLICE_MINUTES go together; fewer stay one by one."""
    slices: list[list[ObsInfo]] = []
    open_slice = False
    for o in observations:
        if o.status == "success":
            open_slice = False
        elif o.status == "failed":
            if open_slice and o.created - slices[-1][0].created <= timedelta(minutes=FAILURE_SLICE_MINUTES):
                slices[-1].append(o)
            else:
                slices.append([o])
                open_slice = True
    groups = []
    for items in slices:
        groups += [items] if len(items) >= BURST_MIN_FAILURES else [[o] for o in items]
    return groups


def _failure_mark(directory: Path, group: list[ObsInfo]) -> FailureMark:
    """The cross of a group, placed at its middle failure; when that one has no
    usable image, at the next one that has (then the earlier ones)."""
    middle = len(group) // 2
    chosen, measured = group[middle], None
    for o in group[middle:] + group[:middle][::-1]:
        measured = measure_attempt(directory, o.created, o.end)
        if measured is not None:
            chosen = o
            break
    mark = FailureMark(chosen.created, len(group))
    if measured is not None:
        mark.at, mark.rate = measured
    target = (_read_dossier(directory, chosen.row.get("yaml_file")).get("scheduler_data") or {}).get("target") or {}
    if target.get("ra") is not None and target.get("dec") is not None:
        mark.altitude_deg = altitude_deg(target["ra"], target["dec"], SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, mark.at)
    return mark


def _failure_marks(directory: Path, observations: list[ObsInfo]) -> list[FailureMark]:
    try:
        return [_failure_mark(directory, group) for group in failure_groups(observations)]
    except Exception as e:  # noqa: BLE001 -- the report is written without them
        log.warning(f"[NIGHT_REPORT] Failures not placed on the sky page: {type(e).__name__}: {e}")
        return []


async def collect(session_dir: str | Path, current_session_id: str | None = None,
                  since: datetime | None = None) -> Night:
    directory = Path(session_dir)
    data = await db_get_night_report_data(str(directory))
    observations = [_observation(directory, row, data["documents"], data["flux"].get(row["id"], []))
                    for row in data["observations"]]
    lines, missing = _night_log_lines(directory, data["sessions"], current_session_id, since)
    sky_backgrounds = data.get("sky_backgrounds", [])
    marks = await asyncio.to_thread(_failure_marks, directory, observations) if sky_backgrounds else []
    return Night(directory, data["sessions"], observations, data["pointing_errors"],
                 data["pointing_history"], lines, missing, current_session_id,
                 data.get("aerosol_depths", []), sky_backgrounds, marks)


# --- The comment ---------------------------------------------------------

def failure_cause(message: str) -> tuple[str, bool]:
    """(probable cause, cloud-related) of an acquisition's error message."""
    for marker, cause, cloudy in FAILURE_CAUSES:
        if marker in message:
            return cause, cloudy
    text = " ".join(message.split())
    return (f"other: {text[:80]}{'…' if len(text) > 80 else ''}" if text else "other: no message"), False


def _names(items: list[str]) -> str:
    shown = ", ".join(items[:MAX_NAMES])
    return shown + (f" and {len(items) - MAX_NAMES} more" if len(items) > MAX_NAMES else "")


def _failure_comments(night: Night) -> list[str]:
    attempts = [o for o in night.observations if o.status in ("success", "failed")]
    failures = night.failures
    out = [f"{len(night.successes)} successful acquisition(s) out of {len(attempts)} attempt(s); "
           f"{len(failures)} failed."]
    interrupted = [o for o in night.observations if o.status == "interrupted"]
    if interrupted:
        out.append(f"{len(interrupted)} observation(s) without an outcome (interrupted): "
                   f"{_names([f'{o.name} {_hm(o.created)}' for o in interrupted])}.")
    causes = Counter(failure_cause(o.error)[0] for o in failures)
    for cause, count in causes.most_common():
        out.append(f"{count} × {cause}.")
    run: list[ObsInfo] = []
    for o in attempts + [None]:
        if o is not None and o.status == "failed":
            run.append(o)
            continue
        if len(run) >= BURST_MIN_FAILURES:
            main_cause = Counter(failure_cause(f.error)[0] for f in run).most_common(1)[0][0]
            out.append(f"{_hm(run[0].created)}–{_hm(run[-1].end)} UT: {len(run)} failures in a row "
                       f"(mostly {main_cause}).")
        run = []
    repeated = Counter(o.name for o in failures)
    names = [f"{n} ({c}×)" for n, c in repeated.most_common() if c >= REPEATED_FAILURES]
    if names:
        out.append(f"Targets failing {REPEATED_FAILURES} times or more: {_names(names)}.")
    for session in night.sessions:
        if session["id"] != night.current_session_id and session.get("status") != "closed":
            out.append(f"Session {session['id']} (started {_hm(_time(session['started_at']))} UT) "
                       f"was not closed cleanly: server stopped or crashed.")
    return out


def _sky_comments(night: Night) -> list[str]:
    # (start, end, cloudy, kind) -- a clouded or clean series, or a cloud-related failure.
    events = []
    for o in night.observations:
        if o.status == "success" and o.flux_ratio is not None:
            events.append((o.created, o.end, o.flux_ratio < CLOUD_FLUX_RATIO, "series"))
        elif o.status == "failed" and failure_cause(o.error)[1]:
            events.append((o.created, o.end, True, "failure"))
    events.sort(key=lambda e: e[0])
    groups: list[list[tuple]] = []
    for event in events:
        last = groups[-1][-1] if groups else None
        if (last is not None and last[2] == event[2]
                and event[0] - last[1] <= timedelta(minutes=SKY_PERIOD_GAP_MINUTES)):
            groups[-1].append(event)
        else:
            groups.append([event])
    out = []
    for group in groups:
        start, end = _hm(group[0][0]), _hm(max(e[1] for e in group))
        series = sum(1 for e in group if e[3] == "series")
        if group[0][2]:
            failed = sum(1 for e in group if e[3] == "failure")
            parts = ([f"{failed} cloud-related failure(s)"] if failed else []) + \
                    ([f"{series} series with a flux loss over {100 - 100 * CLOUD_FLUX_RATIO:.0f} %"] if series else [])
            out.append(f"Probably cloudy {start}–{end} UT ({', '.join(parts)}).")
        else:
            out.append(f"Clear {start}–{end} UT ({series} clean series).")
    if not out:
        out.append("No sky indicator: no measured series and no cloud-related failure.")
    moon = [o.row for o in night.successes if o.row.get("moon_illumination") is not None]
    if moon:
        illumination = [r["moon_illumination"] * 100 for r in moon]
        up = [r for r in moon if (r.get("moon_altitude_deg") or -90) > 0]
        text = f"Moon: {min(illumination):.0f}–{max(illumination):.0f} % illuminated"
        if up:
            closest = min(r["moon_distance_deg"] for r in up if r.get("moon_distance_deg") is not None)
            text += f", above the horizon for {len(up)} of {len(moon)} observations, closest {closest:.0f}° from a target"
        else:
            text += ", below the horizon for every observation"
        out.append(text + ".")
    for r in night.aerosol_depths:
        when = _hm(datetime.fromisoformat(r["measured_at"]))
        kind = "CALSPEC" if r["reference"] == "calspec" else "template, less reliable"
        cams = f", CAMS {r['cams_aod']:.2f}" if r.get("cams_aod") is not None else ""
        out.append(f"Aerosols {when} UT on {_display_name(r['star'])}: tau {r['tau']:.3f} ± {r['error']:.3f} "
                   f"({kind}, air mass {r['airmass']:.2f}), applied {r['tau_applied']:.3g}{cams}.")
    sky_line = _sky_background_line(night.sky_backgrounds)
    if sky_line:
        out.append(sky_line)
    return out


def _sky_background_line(rows: list[dict]) -> str | None:
    """The sky background measured on the night's guide images (sky_background
    table): median and range in magnitudes against the perfect sky, or in
    ADU / s / arcsec2 when no image had an indicator."""
    if not rows:
        return None
    with_mag = [r for r in rows if r.get("dmag") is not None]
    if with_mag:
        dmag = sorted(r["dmag"] for r in with_mag)
        references = sorted({r["reference_rate"] for r in with_mag})
        reference = "/".join(f"{v:g}" for v in references)
        return (f"Sky background (guide images): median {statistics.median(dmag):+.2f} mag, from {dmag[0]:+.2f} "
                f"to {dmag[-1]:+.2f} mag ({len(with_mag)} images; perfect sky {reference} ADU/s/arcsec²).")
    rates = sorted(r["rate_adu_s_arcsec2"] for r in rows)
    return (f"Sky background (guide images): median {statistics.median(rates):.2f} ADU/s/arcsec², "
            f"from {rates[0]:.2f} to {rates[-1]:.2f} ({len(rows)} images; no perfect-sky reference).")


def _header_value(o: ObsInfo, key: str) -> float | None:
    if o.header is None or key not in o.header:
        return None
    try:
        return float(o.header[key])
    except (TypeError, ValueError):
        return None


def _label(o: ObsInfo) -> str:
    return f"{o.name} {_hm(o.created)}"


def _pointing_error_arcmin(row: dict) -> float:
    return 60 * angular_separation_deg(row["mount_ra_deg"], row["mount_dec_deg"],
                                       row["solved_ra_deg"], row["solved_dec_deg"])


def _anomaly_comments(night: Night, budget: NightBudget | None) -> list[str]:
    out = []
    good = night.successes
    missing = [_label(o) for o in good if o.flux is None]
    if missing:
        out.append(f"Successful acquisitions without a final spectrum (reduction failed, or not in the "
                   f"program's steps): {_names(missing)}.")
    saturated = [f"{_label(o)} ({o.saturated} of {o.frames})" for o in good if o.saturated]
    if saturated:
        out.append(f"Saturated science frames: {_names(saturated)}.")
    rejected = []
    for o in good:
        count = sum(1 for c in (o.header.get("COMMENT", []) if o.header is not None else [])
                    if str(c).startswith("Rejected"))
        if count:
            rejected.append(f"{_label(o)} ({count})")
    if rejected:
        out.append(f"Frames rejected when stacking (flux too low): {_names(rejected)}.")
    off = [f"{_label(o)} ({o.row['slit_offset_percent']:+.0f} %)" for o in good
           if o.row.get("slit_offset_percent") is not None
           and abs(o.row["slit_offset_percent"]) > SLIT_OFFSET_MAX_PERCENT]
    if off:
        out.append(f"Star more than {SLIT_OFFSET_MAX_PERCENT} % of the half-width from the slit centre "
                   f"at the end of the exposures: {_names(off)}.")
    sides = {}
    for o in good:
        if o.row.get("slit_offset_y_px") is not None and o.row.get("pier_side") in ("east", "west"):
            sides.setdefault(o.row["pier_side"], []).append(o.row["slit_offset_y_px"])
    if all(len(sides.get(s, [])) >= PIER_OFFSET_MIN_OBSERVATIONS for s in ("east", "west")):
        east, west = statistics.mean(sides["east"]), statistics.mean(sides["west"])
        if abs(east - west) > PIER_OFFSET_MAX_DIFFERENCE_PX:
            out.append(f"Star offset across the slit depends on the pier side: pier east {east:+.2f} px "
                       f"(n={len(sides['east'])}), pier west {west:+.2f} px (n={len(sides['west'])}).")
    guiding = []
    for o in good:
        rms = _header_value(o, "GUIDRMS")
        largest = max((v for v in (_header_value(o, "GUIDMAXR"), _header_value(o, "GUIDMAXD")) if v is not None),
                      default=None)
        if (rms is not None and rms > GUIDING_MAX_RMS_ARCSEC) or (largest is not None and largest > GUIDING_MAX_ERROR_ARCSEC):
            guiding.append(f"{_label(o)} (RMS {rms if rms is not None else '?'}″, largest {largest if largest is not None else '?'}″)")
    if guiding:
        out.append(f"Guiding RMS over {GUIDING_MAX_RMS_ARCSEC}″ or an error over {GUIDING_MAX_ERROR_ARCSEC}″: "
                   f"{_names(guiding)}.")
    focus = [o.row["focus_fwhm_px"] for o in night.observations if o.row.get("focus_fwhm_px")]
    if focus:
        median = statistics.median(focus)
        if median > FOCUS_MAX_FWHM_PX:
            out.append(f"Guiding camera stars wide: median FWHM {median:.2f} px (over {FOCUS_MAX_FWHM_PX} px).")
        if len(focus) >= FOCUS_MIN_VALUES:
            third = len(focus) // 3
            first, last = statistics.median(focus[:third]), statistics.median(focus[-third:])
            if first > 0 and abs(last - first) / first > FOCUS_MAX_DRIFT:
                out.append(f"Guiding camera FWHM drifted during the night: {first:.2f} px at the start, "
                           f"{last:.2f} px at the end.")
    if night.pointing_errors and len(night.pointing_history) >= POINTING_MIN_HISTORY:
        tonight = statistics.median(_pointing_error_arcmin(r) for r in night.pointing_errors)
        before = statistics.median(_pointing_error_arcmin(r) for r in night.pointing_history)
        if tonight > POINTING_MIN_ARCMIN and before > 0 and tonight > POINTING_MAX_RATIO * before:
            out.append(f"First-pointing error larger than usual: median {tonight:.1f}′ tonight, "
                       f"{before:.1f}′ over the previous days (polar alignment, mount sync?).")
    law, power, snr, temperature = [], [], [], []
    for o in good:
        if o.header is None:
            continue
        text = " ".join(str(c) for c in o.header.get("COMMENT", []))
        match = _LAW_RMS_RE.search(text)
        if match and float(match.group(1)) > LAW_MAX_RMS[match.group(2)]:
            law.append(f"{_label(o)} ({match.group(1)} {match.group(2)})")
        measured, typical = _header_value(o, "BSS_ESRP"), _header_value(o, "BSS_ITRP")
        if measured and typical and abs(measured - typical) / typical > RESOLVING_POWER_TOLERANCE:
            power.append(f"{_label(o)} (R {measured:.0f})")
        value = _header_value(o, "SNR1")
        if value is not None and value < MIN_SNR:
            snr.append(f"{_label(o)} ({value:.0f})")
        sensor = _header_value(o, "CCD-TEMP")
        if sensor is not None and o.camera_target_c is not None \
                and abs(sensor - o.camera_target_c) > SENSOR_TEMPERATURE_TOLERANCE_C:
            temperature.append(f"{_label(o)} ({sensor:.1f} °C for {o.camera_target_c:.0f} °C)")
    if law:
        out.append(f"Dispersion law less precise than usual (RMS): {_names(law)}.")
    if power:
        out.append(f"Resolving power more than {RESOLVING_POWER_TOLERANCE:.0%} from the typical one: {_names(power)}.")
    if snr:
        out.append(f"Signal-to-noise ratio under {MIN_SNR} (SNR1): {_names(snr)}.")
    if temperature:
        out.append(f"Sensor more than {SENSOR_TEMPERATURE_TOLERANCE_C:.0f} °C from its target: {_names(temperature)}.")
    if budget is not None:
        gaps = [s for s in budget.segments
                if s.category == "between_sessions" and s.seconds > GAP_MIN_MINUTES * 60]
        if gaps:
            out.append("Rosace not running: " + ", ".join(f"{_hm(s.start)}–{_hm(s.end)} UT" for s in gaps) + ".")
    if night.missing_logs:
        out.append(f"No session log for session(s) {', '.join(night.missing_logs)} (log counts below incomplete).")
    levels: dict[str, Counter] = {"WARNING": Counter(), "ERROR": Counter()}
    for line in night.log_lines:
        match = _LOG_LINE_RE.match(line)
        if match and match.group(2) != "NIGHT_REPORT":
            levels["ERROR" if match.group(1) == "CRITICAL" else match.group(1)][match.group(2) or "no tag"] += 1
    parts = []
    for level, counts in levels.items():
        if counts:
            detail = ", ".join(f"{tag} {n}" for tag, n in counts.most_common(6))
            parts.append(f"{sum(counts.values())} {level.lower()}(s) ({detail})")
    if parts:
        out.append("Log: " + "; ".join(parts) + ".")
    return out


def analyse(night: Night, budget: NightBudget | None = None) -> Comments:
    return Comments(_failure_comments(night), _sky_comments(night), _anomaly_comments(night, budget))


# --- Drawing -------------------------------------------------------------

def _version() -> str:
    try:
        return f"Rosace {metadata.version('rosace')}"
    except metadata.PackageNotFoundError:
        return "Rosace"


def _equipment() -> str:
    parts = [OBSERVATORY.get(k) for k in ("telescope", "spectrograph", "camera") if OBSERVATORY.get(k)]
    return " + ".join(parts) or OBSERVATORY.get("equipment") or ""


def _fmt_hm(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    return f"{minutes // 60} h {minutes % 60:02d}"


def _program_colors(night: Night) -> dict[str, str]:
    programs = sorted({o.program for o in night.successes})
    return {p: PROGRAM_COLORS[i % len(PROGRAM_COLORS)] for i, p in enumerate(programs)}


def _footer(fig: Figure, page: int, pages: int) -> None:
    fig.text(0.06, 0.018, f"Written by {_version()}, automatically.", fontsize=7, color=INK2)
    fig.text(0.94, 0.018, f"{page}/{pages}", fontsize=7, color=INK2, ha="right")


def _draw_thumbnail(fig: Figure, o: ObsInfo, x0: float, y0: float, cw: float, ch: float, color: str) -> None:
    fig.add_artist(Rectangle((x0, y0), cw, ch, transform=fig.transFigure, fill=False, lw=0.6, ec=FRAME))
    ax = fig.add_axes([x0 + 0.008, y0 + 0.017, cw - 0.016, ch - 0.036])
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID_INK)
    ax.set_yticks([])
    ax.set_title(o.name, loc="left", fontsize=8, weight="bold", color=INK, pad=2.5)
    pier = {"east": " · pier E", "west": " · pier W"}.get(o.row.get("pier_side"), "")
    ax.text(1.0, 1.0, f"{_hm(o.created)} UT{pier}", transform=ax.transAxes, ha="right", va="bottom",
            fontsize=6.5, color=INK2)
    if o.flux_ratio is not None and o.flux_ratio < CLOUD_FLUX_RATIO:
        ax.text(0.98, 0.92, "clouds", transform=ax.transAxes, ha="right", va="top", fontsize=6, color=ALERT)
    finite = np.isfinite(o.flux) if o.flux is not None else None
    if o.flux is None or not finite.any():
        ax.set_xticks([])
        ax.text(0.5, 0.45, "no spectrum", transform=ax.transAxes, ha="center", va="center",
                fontsize=7.5, color=INK2, style="italic")
        return
    w, f = o.wavelength[finite], o.flux[finite]
    ax.plot(w, f, lw=0.7, color=color)
    unit = str(o.header.get("CUNIT1", "Angstrom")).lower()
    h_alpha = H_ALPHA_ANGSTROM / 10 if unit.startswith("nm") else H_ALPHA_ANGSTROM
    if w.min() < h_alpha < w.max():
        ax.axvline(h_alpha, color=INK2, lw=0.5, ls=(0, (2, 2)), zorder=0)
    ax.set_xlim(w.min(), w.max())
    top = np.nanpercentile(f, 99.7)
    ax.set_ylim(min(0.0, np.nanmin(f)), (top if top > 0 else 1.0) * 1.12)
    ax.tick_params(axis="x", labelsize=5.5, colors=INK2, length=2, pad=1.5)
    ax.locator_params(axis="x", nbins=4)
    ax.grid(axis="x", color=GRID_INK, lw=0.4)


def _thumbnail_page(fig: Figure, night: Night, budget: NightBudget | None, items: list[ObsInfo],
                    colors: dict[str, str], page: int) -> None:
    title = f"Night {night.date} — {night.site}"
    if page == 1:
        fig.text(0.06, 0.965, title, fontsize=20, weight="bold", color=INK, va="top")
        fig.text(0.06, 0.937, _equipment(), fontsize=10, color=INK2, va="top")
        attempts = sum(1 for o in night.observations if o.status in ("success", "failed"))
        spectra = sum(1 for o in night.successes if o.flux is not None)
        kpis = [(str(len(night.successes)), f"successful\nobservations (of {attempts})"),
                (str(spectra), "final\nspectra")]
        if budget is not None and budget.total > 0:
            exposure = budget.seconds.get("science_exposure", 0.0)
            kpis += [(_fmt_hm(exposure), "science\nexposure"),
                     (f"{100 * exposure / budget.total:.0f} %", "of the active time\nshutter open")]
        for i, (value, label) in enumerate(kpis):
            x = 0.06 + i * 0.225
            fig.text(x, 0.905, value, fontsize=22, weight="bold", color=INK, va="top")
            fig.text(x, 0.868, label, fontsize=8.5, color=INK2, va="top", linespacing=1.3)
    else:
        fig.text(0.06, 0.965, f"{title} — continued", fontsize=14, weight="bold", color=INK, va="top")
    if colors:
        handles = [Line2D([], [], color=c, lw=2) for c in colors.values()]
        fig.legend(handles, list(colors), loc="upper left", bbox_to_anchor=(0.055, 0.835),
                   ncol=min(6, len(colors)), frameon=False, fontsize=8.5, labelcolor=INK, handlelength=1.8)
    if not items:
        fig.text(0.5, 0.5, "No successful observation this night.", ha="center", fontsize=12, color=INK2)
    left, right, hgap, vgap = 0.06, 0.97, 0.022, 0.020
    cw = (right - left - (GRID_COLUMNS - 1) * hgap) / GRID_COLUMNS
    ch = (GRID_TOP - GRID_BOTTOM - (GRID_ROWS - 1) * vgap) / GRID_ROWS
    for i, o in enumerate(items):
        r, c = divmod(i, GRID_COLUMNS)
        _draw_thumbnail(fig, o, left + c * (cw + hgap), GRID_TOP - (r + 1) * ch - r * vgap, cw, ch,
                        colors.get(o.program, INK))
    fig.text(0.515, 0.055, f"Wavelength · dashed: H-alpha · clouds: the flux per second of the series varied by "
             f"more than {100 - 100 * CLOUD_FLUX_RATIO:.0f} %\n"
             f"pier E/W: the mount's side of the pier · times: start of the observation, UT",
             ha="center", va="top", fontsize=6.5, color=INK2, linespacing=1.5)


def _comment_lines(comments: Comments) -> list[tuple[str, str]]:
    """(style, text) lines: title, heading, note, text."""
    lines = [("note", "Written by fixed rules from Rosace's own records: causes are probable, not diagnosed."),
             ("gap", "")]
    for heading, items in (("Failures", comments.failures), ("Sky", comments.sky),
                           ("Anomalies", comments.anomalies or ["None found by the rules."])):
        lines.append(("heading", heading))
        for item in items:
            wrapped = textwrap.wrap(item, COMMENT_WRAP) or [""]
            lines.append(("text", f"•  {wrapped[0]}"))
            lines += [("text", f"    {part}") for part in wrapped[1:]]
        lines.append(("gap", ""))
    return lines


def _comment_pages(night: Night, comments: Comments) -> list[Figure]:
    figures, fig, y = [], None, 0.0
    for style, text in _comment_lines(comments):
        if fig is None or y < 0.06:
            fig = Figure(figsize=PAGE_SIZE)
            figures.append(fig)
            suffix = "" if len(figures) == 1 else " (continued)"
            fig.text(0.06, 0.965, f"Night {night.date} — comment{suffix}", fontsize=16,
                     weight="bold", color=INK, va="top")
            y = 0.92
        if style == "heading":
            fig.text(0.06, y, text, fontsize=12, weight="bold", color=INK, va="top")
            y -= COMMENT_LINE_STEP * 1.5
        elif style == "note":
            fig.text(0.06, y, text, fontsize=8.5, color=INK2, va="top", style="italic")
            y -= COMMENT_LINE_STEP
        elif style == "gap":
            y -= COMMENT_LINE_STEP * 0.6
        else:
            fig.text(0.07, y, text, fontsize=9.5, color=INK, va="top")
            y -= COMMENT_LINE_STEP
    return figures


def _place_names(ax, points: list[tuple[datetime, float]], names: list[tuple[datetime, float, str]]) -> None:
    """Writes the names above their points, the highest first, a little
    higher when needed, leaving out one that would still touch a name already
    written, a point, or the plot's edge. The
    axes' limits must be final."""
    size = 7.5
    scale = ax.figure.dpi / 72
    to_px = lambda t, y: ax.transData.transform((mdates.date2num(t), y))  # noqa: E731
    dots = [to_px(t, y) for t, y in points]
    area = ax.get_window_extent()
    taken: list[tuple[float, float, float, float]] = []
    margin = 4 * scale   # about a marker's radius

    def free(box) -> bool:
        if box[0] < area.x0 or box[2] > area.x1 or box[3] > area.y1:
            return False
        if any(box[0] < b[2] and b[0] < box[2] and box[1] < b[3] and b[1] < box[3] for b in taken):
            return False
        return not any(box[0] - margin < x < box[2] + margin and box[1] - margin < v < box[3] + margin
                       for x, v in dots)

    for t, y, name in sorted(names, key=lambda n: -n[1]):
        px, py = to_px(t, y)
        half = 0.32 * size * len(name) * scale
        for offset in (6, 9, 12):   # points above the marker
            bottom = py + offset * scale
            box = (px - half, bottom, px + half, bottom + size * scale)
            if free(box):
                taken.append(box)
                ax.annotate(name, (t, y), xytext=(0, offset), textcoords="offset points", ha="center",
                            fontsize=size, color=SKY_NAME)
                break


def _draw_moon_phase(fig: Figure, at: datetime) -> None:
    """The Moon's disc at the top right of the page, with its lit part as seen
    from the northern hemisphere (right side when waxing; the disc's tilt in
    the sky is not shown), its illuminated fraction and an arrow, up when it
    is waxing and down when it is waning."""
    lit = moon_illuminated_fraction(at)
    waxing = moon_illuminated_fraction(at + timedelta(hours=1)) > lit
    radius = 17
    angles = np.linspace(-np.pi / 2, np.pi / 2, 60)
    side = 1 if waxing else -1
    x = side * np.concatenate([np.cos(angles), (1 - 2 * lit) * np.cos(angles[::-1])])   # limb, then terminator
    y = np.concatenate([np.sin(angles), np.sin(angles[::-1])])
    area = DrawingArea(2 * radius, 2 * radius)
    area.add_artist(Circle((radius, radius), radius, facecolor=MOON_DARK, edgecolor="none"))
    area.add_artist(Polygon(radius + radius * np.column_stack([x, y]), facecolor=MOON_LIT, edgecolor="none"))
    area.add_artist(Circle((radius, radius), radius, facecolor="none", edgecolor=MOON_DARK, lw=0.8))
    fig.add_artist(AnnotationBbox(area, (0.90, 0.945), xycoords="figure fraction", frameon=False))
    fig.text(0.862, 0.945, f"Moon {100 * lit:.0f} % {'↗' if waxing else '↘'}", ha="right", va="center",
             fontsize=10, color=INK)


def _sky_page(night: Night) -> Figure:
    """The sky background through the night, above the Sun, Moon and target."""
    names = {o.id: o.name for o in night.observations}
    series: dict[str, list[dict]] = {}
    for r in night.sky_backgrounds:
        series.setdefault(r["observation_id"], []).append({**r, "at": _time(r["measured_at"])})
    rows = [r for items in series.values() for r in items]
    marks = night.failure_marks
    times = [r["at"] for r in rows] + [m.at for m in marks]
    start, end = min(times) - timedelta(minutes=25), max(times) + timedelta(minutes=25)

    fig = Figure(figsize=PAGE_SIZE)
    fig.text(0.06, 0.965, f"Night {night.date} — sky background", fontsize=16, weight="bold", color=INK, va="top")
    fig.text(0.06, 0.935, "Measured on the guide images. Times in UT.", fontsize=9, color=INK2, va="top")
    _draw_moon_phase(fig, start + (end - start) / 2)
    top = fig.add_axes([0.09, 0.53, 0.85, 0.34])
    low = fig.add_axes([0.09, 0.12, 0.85, 0.32])

    single = [m for m in marks if m.count == 1]
    several = [m for m in marks if m.count > 1]

    def crosses(ax, value) -> None:
        for items, color, label in ((single, FAILED_RED, "failed target"),
                                    (several, INK, "several failures in a row (×count)")):
            shown = [m for m in items if value(m) is not None]
            if shown:
                ax.scatter([m.at for m in shown], [value(m) for m in shown], marker="X", s=48, color=color,
                           edgecolor="white", lw=0.7, zorder=5, label=label)
            for m in shown:
                if m.count > 1:
                    ax.annotate(f"×{m.count}", (m.at, value(m)), xytext=(0, -11), textcoords="offset points", ha="center",
                                fontsize=7.5, color=INK, weight="bold", zorder=6)

    def moon_up(r: dict) -> bool:
        return r.get("moon_alt_deg") is None or r["moon_alt_deg"] > CURVE_MIN_ALTITUDE_DEG

    def pairs(ax, key, color, keep=lambda r: True, width=1.8) -> None:
        for items in series.values():
            items = [r for r in items if keep(r)]
            ax.plot([r["at"] for r in items], [r[key] for r in items], color=color, lw=width, alpha=0.45, zorder=2)

    # The level.
    pairs(top, "rate_adu_s_arcsec2", SKY_BLUE)
    for final, face, label in ((False, "white", "before the exposures"), (True, SKY_BLUE, "after the exposures")):
        shown = [r for r in rows if (r["role"] == "end") == final]
        if shown:
            top.scatter([r["at"] for r in shown], [r["rate_adu_s_arcsec2"] for r in shown], s=26, facecolor=face,
                        edgecolor=SKY_BLUE, lw=1.3, zorder=3, label=label)
    crosses(top, lambda m: m.rate)
    levels = [(r["at"], r["rate_adu_s_arcsec2"]) for r in rows] + [(m.at, m.rate) for m in marks if m.rate is not None]
    top.set_ylim(min(0.0, min(y for _, y in levels)), 1.12 * max(max(y for _, y in levels), 0.1))
    references = sorted({r["reference_rate"] for r in rows if r.get("reference_rate")})
    for reference in references:
        top.axhline(reference, color=INK2, lw=0.9, ls="--", zorder=1)
        top.annotate(f"perfect sky {reference:g}", (1, reference), xycoords=("axes fraction", "data"),
                     xytext=(-3, -3), textcoords="offset points", ha="right", va="top", fontsize=7.5, color=INK2,
                     path_effects=HALO, zorder=6)
    top.set_title("Sky background (ADU/s/arcsec²)", loc="left", fontsize=10, color=INK)

    # The altitudes.
    grid = [start + timedelta(minutes=5 * i) for i in range(int((end - start).total_seconds() // 300) + 1)]

    for position, color, width, body in ((moon_equatorial_deg, MOON_ORANGE, 2, "Moon"),
                                         (sun_equatorial_deg, SUN_YELLOW, 2.5, "Sun")):
        heights = [altitude_deg(*position(t), SITE_LATITUDE_DEG, SITE_LONGITUDE_DEG, t) for t in grid]
        shown = [h if h > CURVE_MIN_ALTITUDE_DEG else np.nan for h in heights]
        if not np.all(np.isnan(shown)):
            low.plot(grid, shown, color=color, lw=width, label=f"{body} altitude (above {CURVE_MIN_ALTITUDE_DEG}°)")
            peak = int(np.nanargmax(shown))   # the name is written over the curve's highest point
            side = "left" if peak < 0.1 * len(grid) else "right" if peak > 0.9 * len(grid) else "center"
            low.annotate(body, (grid[peak], shown[peak]), xytext=(0, 5), textcoords="offset points", ha=side,
                         fontsize=8, weight="bold", color=color, path_effects=HALO, zorder=6)
    for key, color, marker, label, keep in (
            ("target_alt_deg", SKY_BLUE, "^", "target altitude", lambda r: True),
            ("moon_distance_deg", DISTANCE_GREEN, "s", "target–Moon distance", moon_up)):
        shown = [r for r in rows if keep(r)]
        if shown:
            pairs(low, key, color, keep)
            low.scatter([r["at"] for r in shown], [r[key] for r in shown], s=14, color=color, marker=marker,
                        zorder=3, label=label)
    crosses(low, lambda m: m.altitude_deg)
    low.axhline(0, color=INK2, lw=0.8)
    low.set_title("Sun, Moon and target (degrees)", loc="left", fontsize=10, color=INK)

    for ax in (top, low):
        ax.set_xlim(start, end)
        ax.grid(axis="y", color=GRID_INK, lw=0.7)
        ax.set_axisbelow(True)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(FRAME)
        ax.tick_params(length=0, labelsize=8, colors=INK2)
        locator = mdates.AutoDateLocator(minticks=4, maxticks=16, tz=timezone.utc)
        ax.xaxis.set_major_locator(locator)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=timezone.utc))
        ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.07), frameon=False, ncol=3, fontsize=8)
    _place_names(top, levels, [(items[-1]["at"], items[-1]["rate_adu_s_arcsec2"], names.get(key, ""))
                               for key, items in series.items()])
    return fig


def write_pdf(path: Path, night: Night, comments: Comments, budget: NightBudget | None) -> int:
    """Writes the report; returns its page count."""
    colors = _program_colors(night)
    items = night.successes
    chunks = [items[i:i + THUMBNAILS_PER_PAGE] for i in range(0, len(items), THUMBNAILS_PER_PAGE)] or [[]]
    figures = []
    for page, chunk in enumerate(chunks, start=1):
        fig = Figure(figsize=PAGE_SIZE)
        _thumbnail_page(fig, night, budget, chunk, colors, page)
        figures.append(fig)
    figures += _comment_pages(night, comments)
    if night.sky_backgrounds:
        try:
            figures.append(_sky_page(night))
        except Exception as e:  # noqa: BLE001 -- the rest of the report is still written
            log.warning(f"[NIGHT_REPORT] Sky background page not drawn: {type(e).__name__}: {e}")
    if budget is not None and budget.segments:
        fig = Figure(figsize=PAGE_SIZE)
        draw_budget_page(fig, night.directory.name, budget)
        figures.append(fig)
    with PdfPages(path) as pdf:
        for page, fig in enumerate(figures, start=1):
            _footer(fig, page, len(figures))
            pdf.savefig(fig)
    return len(figures)


def report_path(session_dir: str | Path) -> Path:
    directory = Path(session_dir)
    return directory / f"{directory.name[:10]}_night_report.pdf"


async def build_night_report(session_dir: str | Path, budget: NightBudget | None = None,
                             current_session_id: str | None = None,
                             since: datetime | None = None) -> Path:
    """Writes the night report of the night session_dir belongs to. At
    CLOSE_SESSION, current_session_id and since (its start) say which
    session's lines are still only in rosace.log. Returns the file."""
    night = await collect(session_dir, current_session_id, since)
    comments = analyse(night, budget)
    path = report_path(session_dir)
    pages = await asyncio.to_thread(write_pdf, path, night, comments, budget)
    attempts = sum(1 for o in night.observations if o.status in ("success", "failed"))
    log.info(f"[NIGHT_REPORT] Night {night.date}: {len(night.successes)} successful of {attempts} "
             f"attempt(s), {len(comments.anomalies)} anomaly line(s), {pages} page(s) — {path.name}")
    return path


async def rebuild_night_report(night: str) -> list[Path]:
    """Writes again the report of a past night (YYYY-MM-DD), one per session
    directory of that night: its budget is computed from the database
    without writing anything, its log lines read from the session logs.
    Raises RuntimeError when the night has no session."""
    directories = await db_get_night_session_dirs(night)
    if not directories:
        raise RuntimeError(f"no session recorded for the night of {night}")
    paths = []
    for directory in directories:
        if not Path(directory).is_dir():
            raise RuntimeError(f"session directory not found: {directory}")
        paths.append(await build_night_report(directory, await load_night_budget(directory)))
    return paths
