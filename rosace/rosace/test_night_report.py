"""Tests for night_report.py: the night report, written at CLOSE_SESSION."""

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
import yaml
from astropy.io import fits
from matplotlib.figure import Figure

from rosace import database as db_mod
from rosace.database import db_init
from rosace import night_report as module
from rosace.night_report import (FailureMark, Night, ObsInfo, _draw_moon_phase, _sky_page, analyse,
                                 build_night_report, failure_cause, failure_groups, rebuild_night_report, write_pdf)

T0 = datetime(2026, 12, 12, 18, 0, 0, tzinfo=timezone.utc)


def _spectrum(path, unit="Angstrom", **cards):
    h = fits.Header()
    h["CRVAL1"], h["CDELT1"], h["CRPIX1"], h["CUNIT1"] = 3750.0, 3.5, 1.0, unit
    for key, value in cards.items():
        h[key] = value
    wavelength = 3750.0 + 3.5 * np.arange(1000)
    fits.writeto(path, np.exp(-((wavelength - 5000) / 2000) ** 2).astype(np.float32), h, overwrite=True)


def _obs(minutes, status="success", name="Vega", error="", ratio=None, **row) -> ObsInfo:
    created = T0 + timedelta(minutes=minutes)
    info = ObsInfo(id=uuid.uuid4().hex[:8], name=name, program=row.pop("program", "A0V"), created=created,
                   ended=created + timedelta(minutes=8), status=status, error=error, row=row)
    info.flux_ratio = ratio
    return info


def _night(observations, tmp_path, sessions=None, log_lines=(), pointing=(), history=()) -> Night:
    return Night(tmp_path / "2026-12-12_TestSite", sessions or [{"id": "s1", "status": "closed",
                 "started_at": T0.isoformat()}], observations, list(pointing), list(history),
                 list(log_lines), [], "s1")


def test_failure_causes():
    assert failure_cause("solve_wcs: no WCS solution for GUIDING_x.fits")[1] is True
    assert failure_cause("PHD2: guiding failed to settle: timed-out")[0].startswith("PHD2")
    assert failure_cause("expose(10) failed: Timeout while waiting for BLOB on QHY") == \
        ("camera image not received", False)
    assert failure_cause("something new")[0] == "other: something new"


def test_failures_bursts_and_repeated_targets(tmp_path):
    wcs = "solve_wcs: no WCS solution for X"
    observations = [_obs(0, ratio=1.0)] + [_obs(10 + i, "failed", name="18 Ori", error=wcs) for i in range(3)] \
        + [_obs(20, ratio=0.95), _obs(30, "failed", error="expose failed: BLOB")]
    sessions = [{"id": "s0", "status": "running", "started_at": T0.isoformat()},
                {"id": "s1", "status": "running", "started_at": T0.isoformat()}]
    comments = analyse(_night(observations, tmp_path, sessions))
    text = "\n".join(comments.failures)
    assert "2 successful acquisition(s) out of 6 attempt(s); 4 failed." in text
    assert "3 × no plate solution" in text and "1 × camera image not received" in text
    assert "18:10–18:20 UT: 3 failures in a row" in text
    assert "18 Ori (3×)" in text
    # The session being closed is still running: only the other one is named.
    assert "Session s0" in text and "Session s1" not in text


def test_sky_periods_and_moon(tmp_path):
    wcs = "solve_wcs: no WCS solution for X"
    observations = [_obs(0, ratio=0.99, moon_illumination=0.1, moon_altitude_deg=20, moon_distance_deg=60),
                    _obs(10, ratio=0.98, moon_illumination=0.12, moon_altitude_deg=-5, moon_distance_deg=90),
                    _obs(60, "failed", error=wcs), _obs(70, ratio=0.5),
                    _obs(200, ratio=1.0)]
    sky = analyse(_night(observations, tmp_path)).sky
    assert sky[0] == "Clear 18:00–18:18 UT (2 clean series)."
    assert sky[1].startswith("Probably cloudy 19:00–19:18 UT (1 cloud-related failure(s), 1 series")
    assert sky[2] == "Clear 21:20–21:28 UT (1 clean series)."
    assert sky[3] == ("Moon: 10–12 % illuminated, above the horizon for 1 of 2 observations, "
                      "closest 60° from a target.")


def test_sky_aerosol_depths(tmp_path):
    night = _night([_obs(0, ratio=0.99)], tmp_path)
    night.aerosol_depths = [
        {"measured_at": "2026-12-12T18:02:00+00:00", "star": "*  10 Lac", "reference": "calspec",
         "tau": 0.012, "error": 0.008, "airmass": 1.06, "tau_applied": 0.08, "cams_aod": 0.04},
        {"measured_at": "2026-12-12T21:35:00+00:00", "star": "* c And", "reference": "template",
         "tau": -0.128, "error": 0.007, "airmass": 1.07, "tau_applied": 0.08, "cams_aod": None},
    ]
    sky = analyse(night).sky
    assert sky[-2] == ("Aerosols 18:02 UT on 10 Lac: tau 0.012 ± 0.008 (CALSPEC, air mass 1.06), "
                       "applied 0.08, CAMS 0.04.")
    assert sky[-1] == ("Aerosols 21:35 UT on c And: tau -0.128 ± 0.007 (template, less reliable, "
                       "air mass 1.07), applied 0.08.")


def test_sky_background_line(tmp_path):
    night = _night([_obs(0, ratio=0.99)], tmp_path)
    rows = [{"dmag": d, "reference_rate": 0.38, "rate_adu_s_arcsec2": 0.38 * 10 ** (0.4 * d)} for d in (0.1, 0.3, 2.5)]
    night.sky_backgrounds = rows
    assert analyse(night).sky[-1] == ("Sky background (guide images): median +0.30 mag, from +0.10 to +2.50 mag "
                                      "(3 images; perfect sky 0.38 ADU/s/arcsec²).")
    night.sky_backgrounds = [dict(r, dmag=None, reference_rate=None) for r in rows]
    assert analyse(night).sky[-1].startswith("Sky background (guide images): median 0.50 ADU/s/arcsec², from 0.42 to")


def test_no_anomaly_on_a_clean_night(tmp_path):
    clean = _obs(0, ratio=1.0)
    clean.flux = np.ones(10)
    assert analyse(_night([clean], tmp_path)).anomalies == []


def test_success_without_final_spectrum_is_named(tmp_path):
    anomalies = analyse(_night([_obs(0, ratio=1.0, name="NGC 7027")], tmp_path)).anomalies
    assert anomalies == ["Successful acquisitions without a final spectrum (reduction failed, or not in the "
                         "program's steps): NGC 7027 18:00."]


def test_anomaly_rules(tmp_path):
    observations = []
    for i in range(3):
        observations.append(_obs(i * 10, ratio=1.0, pier_side="east", slit_offset_y_px=-0.8,
                                 slit_offset_percent=-40, focus_fwhm_px=2.0))
    for i in range(3):
        observations.append(_obs(100 + i * 10, ratio=1.0, pier_side="west", slit_offset_y_px=0.9,
                                 slit_offset_percent=60 if i == 0 else 30, focus_fwhm_px=3.0))
    first = observations[0]
    first.saturated, first.frames = 2, 5
    first.camera_target_c = -15.0
    first.header = fits.Header()
    for key, value in (("GUIDRMS", 2.0), ("GUIDMAXR", 1.0), ("GUIDMAXD", 6.0), ("BSS_ESRP", 400.0),
                       ("BSS_ITRP", 600.0), ("SNR1", 12.0), ("CCD-TEMP", -10.0)):
        first.header[key] = value
    first.header["COMMENT"] = "Rejected (flux 20% of the brightest):STAR-3_1d.fits"
    first.header["COMMENT"] = "8 reference lines, RMS 0.700 A (0.2 px); valid between 4158 and 7147 A."
    errors = [{"mount_ra_deg": 10.0, "mount_dec_deg": 0.0, "solved_ra_deg": 10.2, "solved_dec_deg": 0.0}]
    history = [{"mount_ra_deg": 10.0, "mount_dec_deg": 0.0, "solved_ra_deg": 10.02, "solved_dec_deg": 0.0}] * 5
    lines = ["2026-12-12 18:01:00 - WARNING - [FOCUS] few stars",
             "2026-12-12 18:02:00 - ERROR - [PLATE_SOLVE] failed",
             "2026-12-12 18:03:00 - WARNING - [NIGHT_REPORT] ignored"]
    anomalies = analyse(_night(observations, tmp_path, log_lines=lines, pointing=errors, history=history)).anomalies
    text = "\n".join(anomalies)
    assert "Saturated science frames: Vega 18:00 (2 of 5)" in text
    assert "Frames rejected when stacking (flux too low): Vega 18:00 (1)" in text
    assert "slit centre at the end of the exposures: Vega 19:40 (+60 %)" in text
    assert "pier east -0.80 px (n=3), pier west +0.90 px (n=3)" in text
    assert "Guiding RMS over 1.5″" in text
    assert "FWHM drifted during the night: 2.00 px at the start, 3.00 px at the end" in text
    assert "First-pointing error larger than usual: median 12.0′ tonight, 1.2′" in text
    assert "Dispersion law less precise than usual (RMS): Vega 18:00 (0.700 A)" in text
    assert "Resolving power" in text and "Signal-to-noise ratio under 20" in text
    assert "Sensor more than 2 °C from its target: Vega 18:00 (-10.0 °C for -15 °C)" in text
    assert "Log: 1 warning(s) (FOCUS 1); 1 error(s) (PLATE_SOLVE 1)." in text


def test_pages_hold_at_most_24_thumbnails(tmp_path):
    (tmp_path / "2026-12-12_TestSite").mkdir()
    _spectrum(tmp_path / "s.fits")
    data, header = fits.getdata(tmp_path / "s.fits", header=True)
    observations = []
    for i in range(25):
        o = _obs(i * 10, ratio=1.0, program="Be_stars" if i % 2 else "A0V")
        if i != 3:   # one without a final spectrum
            o.header, o.flux = header, data.astype(float)
            o.wavelength = 3750.0 + 3.5 * np.arange(data.size)
        observations.append(o)
    night = _night(observations, tmp_path)
    pages = write_pdf(tmp_path / "report.pdf", night, analyse(night), None)
    assert pages == 3   # 24 + 1 thumbnails, one comment page, no time budget
    assert (tmp_path / "report.pdf").stat().st_size > 0


async def test_build_night_report_from_the_database(tmp_path):
    await db_init()
    night_dir = tmp_path / "2026-12-12_TestSite"
    night_dir.mkdir()
    sid = uuid.uuid4().hex[:8]
    _spectrum(night_dir / "declared.fits", SNR1=80.0)
    _spectrum(night_dir / "old.fits")
    (night_dir / "old.yaml").write_text(yaml.safe_dump(
        {"reduction_data": {"final_spectrum": "old.fits"},
         "session_data": {"camera_target_temperature_deg_c": -15}}))
    (night_dir / f"20261212T180000_{sid}_session.log").write_text(
        "2026-12-12 18:05:00 - WARNING - [SLIT_XY] slit not found\n")
    rows = [  # id suffix, minutes, outcome, sequencer status, error, yaml
        ("a", 0, "success", "done", None, None),
        ("b", 10, "success", "done", None, "old.yaml"),
        ("c", 20, "failed", "error", "solve_wcs: no WCS solution for X", None),
    ]
    with sqlite3.connect(db_mod.DB_PATH) as db:
        db.execute("INSERT INTO sessions (id, started_at, closed_at, status, session_dir) "
                   "VALUES (?, ?, ?, 'closed', ?)", (sid, T0.isoformat(), T0.isoformat(), str(night_dir)))
        for suffix, minutes, outcome, status, error, yaml_file in rows:
            created = (T0 + timedelta(minutes=minutes)).isoformat()
            db.execute("INSERT INTO observations (id, session_id, target_name, queried_name, program_name, "
                       "created_at, ended_at, outcome, sequencer_status, error_message, yaml_file) "
                       "VALUES (?, ?, 'Vega', '* alf Lyr', 'A0V', ?, ?, ?, ?, ?, ?)",
                       (sid + suffix, sid, created, created, outcome, status, error, yaml_file))
        db.execute("INSERT INTO observation_documents (observation_id, name, file) "
                   "VALUES (?, 'final_spectrum', 'declared.fits')", (sid + "a",))

    path = (await rebuild_night_report("2026-12-12"))[-1]

    assert path == night_dir / "2026-12-12_night_report.pdf" and path.stat().st_size > 0
    from rosace.night_report import collect
    night = await collect(night_dir)
    by_id = {o.id: o for o in night.observations}
    assert by_id[sid + "a"].name == "alf Lyr" and by_id[sid + "a"].header["SNR1"] == 80.0
    assert by_id[sid + "b"].spectrum_file == "old.fits" and by_id[sid + "b"].flux is not None
    assert by_id[sid + "b"].camera_target_c == -15
    assert [o.status for o in night.observations] == ["success", "success", "failed"]
    assert any("[SLIT_XY]" in line for line in night.log_lines)

    # At CLOSE_SESSION: the current session's lines come from rosace.log instead.
    await build_night_report(night_dir, None, sid, T0)


async def test_rebuild_unknown_night(tmp_path):
    await db_init()
    with pytest.raises(RuntimeError, match="no session"):
        await rebuild_night_report("1999-01-01")


def _groups(*observations):
    return [len(g) for g in failure_groups(list(observations))]


def test_failure_groups():
    failed = lambda m: _obs(m, "failed")  # noqa: E731
    assert _groups(failed(0), failed(4)) == [1, 1]
    assert _groups(failed(0), failed(4), failed(8)) == [3]
    # A success cuts the run.
    assert _groups(failed(0), failed(4), _obs(8), failed(20), failed(24)) == [1, 1, 1, 1]
    # A long run: slices of 30 minutes, a short last one stays failure by failure.
    assert _groups(*[failed(10 * i) for i in range(10)]) == [4, 4, 1, 1]


def test_failure_mark_uses_the_middle_failure_then_the_next_with_an_image(tmp_path, monkeypatch):
    group = [_obs(5 * i, "failed", yaml_file=f"{i}.yaml") for i in range(4)]
    for i in range(4):
        (tmp_path / f"{i}.yaml").write_text(yaml.safe_dump({"scheduler_data": {"target": {"ra": 10.0 * i, "dec": 80.0}}}))
    at = group[3].created + timedelta(seconds=30)
    monkeypatch.setattr(module, "measure_attempt",
                        lambda directory, start, end: (at, 2.5) if start == group[3].created else None)
    mark = module._failure_mark(tmp_path, group)
    assert (mark.at, mark.count, mark.rate) == (at, 4, 2.5) and mark.altitude_deg is not None
    # No image at all: the middle failure, an altitude but no level.
    monkeypatch.setattr(module, "measure_attempt", lambda *a: None)
    mark = module._failure_mark(tmp_path, group)
    assert mark.at == group[2].created and mark.rate is None and mark.altitude_deg is not None


def _sky_night(tmp_path, reference=0.38):
    observations = [_obs(0, name="10 Lac"), _obs(30, name="zet Tau")]
    night = _night(observations, tmp_path)
    for o, rate in zip(observations, (0.6, 2.7)):
        for minutes, role in ((2, "after_settle"), (7, "end")):
            night.sky_backgrounds.append({
                "observation_id": o.id, "role": role, "measured_at": (o.created + timedelta(minutes=minutes)).isoformat(),
                "rate_adu_s_arcsec2": rate, "reference_rate": reference, "dmag": 1.0 if reference else None,
                "target_alt_deg": 50.0, "moon_distance_deg": 90.0, "moon_illumination": 0.93})
    night.failure_marks = [FailureMark(T0 + timedelta(minutes=15), 1, 30.0, 1.5),
                           FailureMark(T0 + timedelta(minutes=20), 12, 25.0, None)]
    return night


@pytest.mark.parametrize("reference", [0.38, None])
def test_sky_page(tmp_path, reference):
    top, low = _sky_page(_sky_night(tmp_path, reference)).axes
    texts = [t.get_text() for t in top.texts]
    assert {"10 Lac", "zet Tau"} <= set(texts) and ("perfect sky 0.38" in texts) == bool(reference)
    legend = [t.get_text() for t in top.get_legend().get_texts()]
    assert "failed target" in legend and not any("several" in x for x in legend)   # not measured: bottom only
    assert "×12" in [t.get_text() for t in low.texts]


@pytest.mark.parametrize("moon_dec, drawn", [(80.0, True), (-80.0, False)])
def test_moon_drawn_only_above_minus_20_degrees(tmp_path, monkeypatch, moon_dec, drawn):
    monkeypatch.setattr(module, "SITE_LATITUDE_DEG", 45.0)
    monkeypatch.setattr(module, "moon_equatorial_deg", lambda t: (0.0, moon_dec))
    night = _sky_night(tmp_path)
    for r in night.sky_backgrounds:
        r["moon_alt_deg"] = 30.0 if drawn else -35.0
    legend = [t.get_text() for t in _sky_page(night).axes[1].get_legend().get_texts()]
    assert any("Moon altitude" in x for x in legend) == drawn
    assert ("target–Moon distance" in legend) == drawn and "target altitude" in legend


@pytest.mark.parametrize("day, arrow", [(14, "↗"), (28, "↘")])   # new Moon on 2026-12-09, full on 12-24
def test_moon_phase(day, arrow):
    fig = Figure()
    _draw_moon_phase(fig, datetime(2026, 12, day, 22, tzinfo=timezone.utc))
    text = fig.texts[0].get_text()
    assert text.startswith("Moon ") and text.endswith(f"% {arrow}")


def test_sky_page_only_with_measurements_and_never_blocking(tmp_path, monkeypatch, caplog):
    night = _sky_night(tmp_path)
    night.directory.mkdir()
    path = tmp_path / "report.pdf"
    assert write_pdf(path, night, analyse(night), None) == 3    # thumbnails, comment, sky
    monkeypatch.setattr(module, "_sky_page", lambda night: 1 / 0)
    assert write_pdf(path, night, analyse(night), None) == 2
    assert "Sky background page not drawn" in caplog.text
    night.sky_backgrounds = []
    caplog.clear()
    assert write_pdf(path, night, analyse(night), None) == 2 and not caplog.text
