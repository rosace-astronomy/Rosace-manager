# SPDX-FileCopyrightText: 2026 The ROSACE project
# SPDX-License-Identifier: GPL-3.0-or-later

"""
SQLite access layer (aiosqlite) — sessions, observations, and per-stage statuses.
"""

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite

from .config import ACTIVE_HARDWARE, DATABASES_DIR, DB_PATH, SIMULATED_EQUIPMENT
from .models import OrchestratorStage, SessionContext, Observation
from .time_helpers import astronomical_day_start_utc

log = logging.getLogger("spectro.database")

# Mapping from stage to its status column name
_STATUS_COL: dict[OrchestratorStage, str] = {
    OrchestratorStage.SCHEDULER: "scheduler_status",
    OrchestratorStage.SEQUENCER: "sequencer_status",
    OrchestratorStage.REDUCTION: "reduction_status",
    OrchestratorStage.SHARING:   "sharing_status",
    OrchestratorStage.ARCHIVE:   "archive_status",
}

# Mapping from stage to its completion timestamp column name
_DONE_COL: dict[OrchestratorStage, str] = {
    OrchestratorStage.SEQUENCER: "sequencer_done",
    OrchestratorStage.REDUCTION: "reduction_done",
    OrchestratorStage.SHARING:   "sharing_done",
    OrchestratorStage.ARCHIVE:   "archive_done",
}


# ─────────────────────────────────────────────────────────────
# Initialisation
# ─────────────────────────────────────────────────────────────

async def db_init() -> None:
    """Creates tables if they do not exist."""
    DATABASES_DIR.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        # WAL: readers (e.g. GUI polling /status, /observations/recent) no longer
        # block a concurrent writer — persists in the file, set once is enough.
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id          TEXT PRIMARY KEY,
                started_at  TEXT NOT NULL,
                closed_at   TEXT,
                status      TEXT NOT NULL DEFAULT 'running',
                session_dir TEXT,
                hardware_profile TEXT,
                simulated   INTEGER
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS observations (
                id               TEXT PRIMARY KEY,
                session_id       TEXT NOT NULL REFERENCES sessions(id),
                target_name      TEXT NOT NULL,
                queried_name     TEXT,
                program_name   TEXT,
                priority         INTEGER,
                yaml_file        TEXT,
                created_at       TEXT NOT NULL,
                error_message    TEXT,
                scheduler_done   TEXT,
                sequencer_done   TEXT,
                reduction_done   TEXT,
                sharing_done     TEXT,
                archive_done     TEXT,
                scheduler_status TEXT NOT NULL DEFAULT 'pending',
                sequencer_status TEXT NOT NULL DEFAULT 'pending',
                reduction_status TEXT NOT NULL DEFAULT 'pending',
                sharing_status   TEXT NOT NULL DEFAULT 'pending',
                archive_status   TEXT NOT NULL DEFAULT 'pending',
                ended_at             TEXT,
                outcome              TEXT,
                proposed_by          TEXT,
                estimated_duration_s REAL,
                ambient_temp_c       REAL,
                camera_temp_c        REAL,
                focus_fwhm_px        REAL,
                slit_y_px            REAL,
                pier_side            TEXT,
                science_exposure_s   REAL,
                slew_s               REAL,
                guiding_settle_s     REAL,
                moon_distance_deg    REAL,
                moon_illumination    REAL,
                moon_altitude_deg    REAL,
                slit_offset_y_px     REAL,
                slit_offset_percent  REAL,
                env_temp_c           REAL,
                env_humidity_percent REAL,
                env_dewpoint_c       REAL
            )
        """)
        # The observation's final documents (Observation.documents), copied after
        # every stage: the GUI offers them, GET /observations/{id}/documents/{name}
        # serves only the files listed here.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS observation_documents (
                observation_id  TEXT NOT NULL,
                name            TEXT NOT NULL,
                file            TEXT NOT NULL,
                PRIMARY KEY (observation_id, name)
            )
        """)
        # The session's time line: consecutive, exclusive intervals recorded by
        # the orchestrator (time_ledger.py); outcome 'failed' marks the
        # intervals of an observation whose acquisition failed. Kept when
        # --purge-failed removes that observation's row: the time it cost
        # still counts in the night's budget.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS time_segments (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id      TEXT NOT NULL,
                started_at      TEXT NOT NULL,
                ended_at        TEXT NOT NULL,
                category        TEXT NOT NULL,
                step            TEXT,
                observation_id  TEXT,
                outcome         TEXT
            )
        """)
        # One row per night and time category, written at CLOSE_SESSION
        # (time_budget.py): the table to compute statistics over many nights.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS night_time_budget (
                night        TEXT NOT NULL,
                category     TEXT NOT NULL,
                seconds      REAL NOT NULL,
                percent      REAL NOT NULL,
                computed_at  TEXT NOT NULL,
                PRIMARY KEY (night, category)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS pointing_errors (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                observation_id  TEXT NOT NULL REFERENCES observations(id),
                target_name     TEXT NOT NULL,
                recorded_at     TEXT NOT NULL,
                mount_ra_deg    REAL NOT NULL,
                mount_dec_deg   REAL NOT NULL,
                solved_ra_deg   REAL NOT NULL,
                solved_dec_deg  REAL NOT NULL,
                pier_side       TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS spectrum_flux (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                observation_id       TEXT NOT NULL REFERENCES observations(id),
                target_name          TEXT NOT NULL,
                magnitude_v          REAL,
                image_name           TEXT NOT NULL,
                recorded_at          TEXT NOT NULL,
                exposure_s           REAL,
                method_version       INTEGER NOT NULL,
                center_x             REAL NOT NULL,
                center_y             REAL NOT NULL,
                angle_deg            REAL NOT NULL,
                trace_method         TEXT NOT NULL,
                bands_used           INTEGER NOT NULL,
                trace_sigma_px       REAL NOT NULL,
                sigma_axes_px        REAL,
                background_adu       REAL NOT NULL,
                background_noise_adu REAL NOT NULL,
                total_adu            REAL NOT NULL,
                column_max_adu       REAL NOT NULL,
                column_max_x         INTEGER NOT NULL,
                peak_pixel_adu       REAL NOT NULL,
                peak_pixel_x         INTEGER NOT NULL,
                peak_pixel_y         INTEGER NOT NULL,
                saturated            INTEGER NOT NULL,
                hot_pixels_replaced  INTEGER NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS bess_validation (
                observation_id    TEXT PRIMARY KEY REFERENCES observations(id),
                session_id        TEXT NOT NULL REFERENCES sessions(id),
                star              TEXT NOT NULL,
                final_spectrum    TEXT NOT NULL,
                created_at        TEXT NOT NULL,
                status            TEXT NOT NULL DEFAULT 'pending',
                decided_at        TEXT,
                decided_by        TEXT,
                comment           TEXT,
                sent_at           TEXT,
                bess_validated_at TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS aerosol_depth (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                observation_id TEXT NOT NULL REFERENCES observations(id),
                session_id     TEXT,
                measured_at    TEXT NOT NULL,
                star           TEXT NOT NULL,
                reference      TEXT NOT NULL,
                reference_label TEXT,
                airmass        REAL NOT NULL,
                tau_applied    REAL NOT NULL,
                tau            REAL NOT NULL,
                error          REAL NOT NULL,
                rms_mag        REAL NOT NULL,
                cams_aod       REAL,
                cams_time      TEXT,
                method_version INTEGER NOT NULL
            )
        """)
        # Sky background measured on the guide images (sky_background), one row
        # per image: the measurement, the camera setup, the reference and the
        # temperature coefficient in force, and the conditions.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sky_background (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                observation_id          TEXT NOT NULL REFERENCES observations(id),
                image                   TEXT NOT NULL,
                role                    TEXT NOT NULL,
                measured_at             TEXT NOT NULL,
                rate_adu_s_arcsec2      REAL NOT NULL,
                noise_adu               REAL NOT NULL,
                mean_adu                REAL NOT NULL,
                temp_image_c            REAL,
                temp_dark_c             REAL,
                temp_source             TEXT,
                focuser_temp_c          REAL,
                env_temp_c              REAL,
                env_humidity_percent    REAL,
                temperature_coefficient REAL,
                correction_adu          REAL,
                camera                  TEXT,
                exposure_s              REAL NOT NULL,
                gain                    REAL,
                offset                  REAL,
                binning                 INTEGER,
                naxis1                  INTEGER,
                naxis2                  INTEGER,
                sampling_arcsec         REAL NOT NULL,
                reference_rate          REAL,
                ratio                   REAL,
                dmag                    REAL,
                target_alt_deg          REAL,
                target_az_deg           REAL,
                moon_illumination       REAL,
                moon_distance_deg       REAL,
                moon_alt_deg            REAL,
                sun_alt_deg             REAL,
                method_version          INTEGER NOT NULL
            )
        """)
        await db.commit()
    log.info(f"[DB] Database initialised: {DB_PATH}")


# ─────────────────────────────────────────────────────────────
# Sessions
# ─────────────────────────────────────────────────────────────

async def db_insert_session(ctx: SessionContext) -> None:
    """Inserts a new session, with the hardware profile in use and whether it
    is simulated (config.SIMULATED_EQUIPMENT) — NULL on rows recorded before
    these columns existed."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            """INSERT INTO sessions (id, started_at, status, session_dir, hardware_profile, simulated)
               VALUES (?, ?, 'running', ?, ?, ?)""",
            (ctx.session_id, ctx.started_at.isoformat(), ctx.session_dir,
             ACTIVE_HARDWARE, int(SIMULATED_EQUIPMENT))
        )
        await db.commit()
    log.info(f"[DB] Session inserted: {ctx.session_id}")


async def db_close_session(ctx: SessionContext, status: str = "closed") -> None:
    """Updates the session record at shutdown."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            "UPDATE sessions SET closed_at = ?, status = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), status, ctx.session_id)
        )
        await db.commit()
    log.info(f"[DB] Session closed: {ctx.session_id} ({status})")


# ─────────────────────────────────────────────────────────────
# Observations
# ─────────────────────────────────────────────────────────────

async def db_insert_observation(obs: Observation, session_id: str) -> None:
    """Inserts a new observation after SCHEDULER completes, from the SCHEDULER
    contract keys of scheduler_data (see plugins/schedulers/blank/scheduler.py).
    proposed_by and estimated_duration_s are optional contract keys (NULL when absent)."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            """INSERT INTO observations
               (id, session_id, target_name, queried_name, program_name, priority,
                proposed_by, estimated_duration_s, created_at, scheduler_done, scheduler_status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'done')""",
            (
                obs.id,
                session_id,
                obs.scheduler_data["target"].name,
                obs.scheduler_data.get("queried_name"),
                obs.scheduler_data.get("program"),
                obs.scheduler_data.get("priority"),
                obs.scheduler_data.get("proposed_by"),
                obs.scheduler_data.get("estimated_duration_s"),
                obs.created_at.isoformat(),
                datetime.now(timezone.utc).isoformat(),
            )
        )
        await db.commit()
    log.info(f"[DB] Observation inserted: {obs.id}")


async def db_count_observations_for_target(program_name: str, target_name: str) -> int:
    """Counts how many observations already exist during the current *astronomical
    day* (not scoped to a single session_id) for a given (program, target) pair —
    used by SCHEDULER to know how many times a line from its observation list has
    already been consumed. Scoped by night rather than by session so that stopping
    and restarting the session (e.g. after a pause) doesn't reset the count."""
    since = astronomical_day_start_utc()
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(
            """SELECT COUNT(*) FROM observations
               WHERE created_at >= ? AND program_name = ? AND target_name = ?""",
            (since, program_name, target_name)
        ) as cursor:
            row = await cursor.fetchone()
            return row[0]


async def db_get_successes_for_target(
    program_name: str, target_name: str, now: datetime | None = None,
    start: datetime | None = None, end: datetime | None = None,
) -> tuple[int, datetime | None]:
    """Number of successful observations (SEQUENCER completed) of a target for
    a program during the current astronomical day, and the start time of the
    most recent one (None if there is none) — the history helper offered to
    the program schedulers. `now` defaults to the current time; a planner
    passes its SchedulingContext.now. start/end (optional) keep only the
    observations started in [start, end), e.g. inside a time window."""
    since = astronomical_day_start_utc(now)
    query = """SELECT COUNT(*), MAX(created_at) FROM observations
               WHERE created_at >= ? AND program_name = ? AND target_name = ?
                 AND sequencer_status = 'done'"""
    params: list = [since, program_name, target_name]
    if start is not None:
        query += " AND created_at >= ?"
        params.append(start.astimezone(timezone.utc).isoformat())
    if end is not None:
        query += " AND created_at < ?"
        params.append(end.astimezone(timezone.utc).isoformat())
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(query, params) as cursor:
            count, last = await cursor.fetchone()
            return count, (datetime.fromisoformat(last) if last else None)


async def db_get_last_failure(
    program_name: str, target_name: str, now: datetime | None = None
) -> datetime | None:
    """Time of the most recent failed observation (SEQUENCER error) of a target
    for a program during the current astronomical day, or None — used by the
    program schedulers' failure backoff. ended_at when known, else created_at
    (rows recorded before ended_at existed)."""
    since = astronomical_day_start_utc(now)
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(
            """SELECT MAX(COALESCE(ended_at, created_at)) FROM observations
               WHERE created_at >= ? AND program_name = ? AND target_name = ?
                 AND sequencer_status = 'error'""",
            (since, program_name, target_name)
        ) as cursor:
            (last,) = await cursor.fetchone()
            return datetime.fromisoformat(last) if last else None


async def db_get_last_program_failure(program_name: str, now: datetime | None = None) -> datetime | None:
    """Time of the most recent failed observation (SEQUENCER error) of a
    program, any target, during the current astronomical day, or None — for a
    planner that pauses after a failure. ended_at when known, else created_at."""
    since = astronomical_day_start_utc(now)
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(
            """SELECT MAX(COALESCE(ended_at, created_at)) FROM observations
               WHERE created_at >= ? AND program_name = ? AND sequencer_status = 'error'""",
            (since, program_name)
        ) as cursor:
            (last,) = await cursor.fetchone()
            return datetime.fromisoformat(last) if last else None


async def db_get_first_observation_time(now: datetime | None = None) -> datetime | None:
    """Start time of the first observation of the current astronomical day,
    any program and outcome, or None — when the night's observing began."""
    since = astronomical_day_start_utc(now)
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(
            "SELECT MIN(created_at) FROM observations WHERE created_at >= ?", (since,)
        ) as cursor:
            (first,) = await cursor.fetchone()
            return datetime.fromisoformat(first) if first else None


async def db_count_trailing_failures(
    program_name: str, target_name: str, now: datetime | None = None
) -> int:
    """Number of consecutive failed observations (SEQUENCER error) of a target
    for a program since its last success, during the current astronomical day
    — used by series planners to stop a series after repeated failures.
    Observations still running (neither success nor failure) are not counted."""
    since = astronomical_day_start_utc(now)
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(
            """SELECT sequencer_status FROM observations
               WHERE created_at >= ? AND program_name = ? AND target_name = ?
                 AND sequencer_status IN ('done', 'error')
               ORDER BY created_at DESC""",
            (since, program_name, target_name)
        ) as cursor:
            rows = await cursor.fetchall()
    count = 0
    for (status,) in rows:
        if status != "error":
            break
        count += 1
    return count


async def db_get_last_success_per_target(program_name: str) -> dict[str, datetime]:
    """Start time of the most recent successful observation (SEQUENCER
    completed) of every target observed for a program, over the whole history
    (not only the current astronomical day) — for cadence planners, which need
    "when was this star last observed" across nights. Keyed by target_name
    (the canonical name); a target never observed successfully is absent."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(
            """SELECT target_name, MAX(created_at) FROM observations
               WHERE program_name = ? AND sequencer_status = 'done'
               GROUP BY target_name""",
            (program_name,)
        ) as cursor:
            rows = await cursor.fetchall()
    return {name: datetime.fromisoformat(last) for name, last in rows}


async def db_get_program_time_s(since: datetime) -> dict[str, float]:
    """Telescope time used per program since `since` (seconds): the sum of
    ended_at - created_at (end of SEQUENCER, success or failure) of its
    observations. Rows without ended_at (recorded before that column existed,
    or still running) are ignored."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(
            """SELECT program_name, created_at, ended_at FROM observations
               WHERE created_at >= ? AND ended_at IS NOT NULL AND program_name IS NOT NULL""",
            (since.isoformat(),)
        ) as cursor:
            rows = await cursor.fetchall()
    totals: dict[str, float] = {}
    for program, created_at, ended_at in rows:
        seconds = (datetime.fromisoformat(ended_at) - datetime.fromisoformat(created_at)).total_seconds()
        totals[program] = totals.get(program, 0.0) + max(0.0, seconds)
    return totals


# Measurement name (Observation.measurements) -> column of the observations
# table. The names describe the measurement, never the sub-plugin that made it.
MEASUREMENT_COLUMNS = {
    "ambient_temp_c": "ambient_temp_c",
    "camera_temp_c": "camera_temp_c",
    "focus_fwhm_px": "focus_fwhm_px",
    "slit_y_px": "slit_y_px",
    "pier_side": "pier_side",
    "science_exposure_s": "science_exposure_s",
    "slew_s": "slew_s",
    "guiding_settle_s": "guiding_settle_s",
    "moon_distance_deg": "moon_distance_deg",
    "moon_illumination": "moon_illumination",
    "moon_altitude_deg": "moon_altitude_deg",
    "slit_offset_y_px": "slit_offset_y_px",
    "slit_offset_percent": "slit_offset_percent",
    "env_temp_c": "env_temp_c",
    "env_humidity_percent": "env_humidity_percent",
    "env_dewpoint_c": "env_dewpoint_c",
}


async def db_record_measurements(obs_id: str, measurements: dict) -> None:
    """Copies the declared measurements of an observation into its row; names
    not declared in MEASUREMENT_COLUMNS stay in the YAML dossier only."""
    known = {MEASUREMENT_COLUMNS[name]: value for name, value in measurements.items()
             if name in MEASUREMENT_COLUMNS}
    unknown = sorted(set(measurements) - set(MEASUREMENT_COLUMNS))
    if unknown:
        log.debug(f"[DB] Measurements not stored in the observations table: {unknown}")
    if not known:
        return
    assignments = ", ".join(f"{column} = ?" for column in known)
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            f"UPDATE observations SET {assignments} WHERE id = ?",
            (*known.values(), obs_id)
        )
        await db.commit()


async def db_set_yaml_file(obs_id: str, yaml_file: str) -> None:
    """Records the YAML file path for an observation."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            "UPDATE observations SET yaml_file = ? WHERE id = ?",
            (yaml_file, obs_id)
        )
        await db.commit()
    log.info(f"[DB] yaml_file recorded for {obs_id}")


async def db_set_stage_status(obs_id: str, stage: OrchestratorStage, status: str) -> None:
    """Sets the status of a stage for a given observation.

    status: 'pending' | 'running' | 'done' | 'error'
    """
    col = _STATUS_COL.get(stage)
    if not col:
        return
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            f"UPDATE observations SET {col} = ? WHERE id = ?",
            (status, obs_id)
        )
        if stage == OrchestratorStage.SEQUENCER and status == "error":
            await db.execute(
                "UPDATE observations SET ended_at = ?, outcome = 'failed' WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), obs_id)
            )
        await db.commit()
    log.debug(f"[DB] {col} = '{status}' for {obs_id}")


async def db_stamp_stage(obs_id: str, stage: OrchestratorStage) -> None:
    """Records the completion timestamp and sets status to 'done' for a stage."""
    done_col   = _DONE_COL.get(stage)
    status_col = _STATUS_COL.get(stage)
    if not done_col:
        return
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            f"UPDATE observations SET {done_col} = ?, {status_col} = 'done' WHERE id = ?",
            (now, obs_id)
        )
        if stage == OrchestratorStage.SEQUENCER:
            # End of the telescope time used by this observation (also set on failure).
            await db.execute(
                "UPDATE observations SET ended_at = ?, outcome = 'success' WHERE id = ?",
                (now, obs_id)
            )
        await db.commit()
    log.info(f"[DB] {done_col} stamped for {obs_id}")


async def db_set_error(obs_id: str, message: str) -> None:
    """Records an error message on an observation."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            "UPDATE observations SET error_message = ? WHERE id = ?",
            (message, obs_id)
        )
        await db.commit()
    log.info(f"[DB] Error recorded for {obs_id}")


async def db_get_recent_observations(limit: int | None = None) -> list[dict]:
    """Returns observations from the current astronomical day (local noon to noon), newest first.
    No limit by default: the astronomical-day filter alone already bounds the result set to one night.
    An explicit limit is still accepted (used by tests to isolate their own rows in the shared DB)."""
    since = astronomical_day_start_utc()
    query = """SELECT id, target_name, queried_name, program_name, priority, created_at, error_message,
                      scheduler_done, sequencer_done, reduction_done,
                      sharing_done, archive_done,
                      scheduler_status, sequencer_status, reduction_status,
                      sharing_status, archive_status
               FROM observations
               WHERE created_at >= ?
               ORDER BY created_at DESC"""
    params: list = [since]
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
        documents: dict[str, list[str]] = {}
        ids = [row["id"] for row in rows]
        if ids:
            marks = ",".join("?" * len(ids))
            async with db.execute(
                f"SELECT observation_id, name FROM observation_documents "
                f"WHERE observation_id IN ({marks}) ORDER BY name", ids,
            ) as cursor:
                for doc in await cursor.fetchall():
                    documents.setdefault(doc["observation_id"], []).append(doc["name"])
    return [
        {
            "id":            row["id"],
            "target_name":   row["target_name"],
            "queried_name":  row["queried_name"],
            "program_name":  row["program_name"],
            "priority":      row["priority"],
            "created_at":    row["created_at"],
            "error_message": row["error_message"],
            "documents":     documents.get(row["id"], []),
            "stages": {
                "scheduler": {
                    "status": row["scheduler_status"] or "pending",
                    "done_at": row["scheduler_done"],
                },
                "sequencer": {
                    "status": row["sequencer_status"] or "pending",
                    "done_at": row["sequencer_done"],
                },
                "reduction": {
                    "status": row["reduction_status"] or "pending",
                    "done_at": row["reduction_done"],
                },
                "sharing": {
                    "status": row["sharing_status"] or "pending",
                    "done_at": row["sharing_done"],
                },
                "archive": {
                    "status": row["archive_status"] or "pending",
                    "done_at": row["archive_done"],
                },
            },
        }
        for row in rows
    ]


# ─────────────────────────────────────────────────────────────
# Pointing errors
# ─────────────────────────────────────────────────────────────

async def db_insert_pointing_error(
    observation_id: str,
    target_name: str,
    mount_ra_deg: float,
    mount_dec_deg: float,
    solved_ra_deg: float,
    solved_dec_deg: float,
    pier_side: str | None = None,
) -> None:
    """Records one plate-solve pointing measurement (mount-reported position
    vs. plate-solved position, both J2000) for trending pointing/polar-alignment
    drift over time. Called only when the caller has decided the measurement
    is worth keeping — see plugins/sequencer_plugins/plate_solve_helper.py::
    solve_wcs()'s record_error argument. target_name is
    redundant with observation_id (joinable via the observations table) but
    kept for human readability, same precedent as observations.target_name.
    pier_side is the side the mount reported at that moment ("east": mount
    east of the pier, tube pointing west; "west": the reverse -- see
    hardware/mount.py::Mount.get_pier_side()), or None if unknown; NULL on
    every row recorded before 2026-09-26."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            """INSERT INTO pointing_errors
               (observation_id, target_name, recorded_at, mount_ra_deg, mount_dec_deg, solved_ra_deg, solved_dec_deg, pier_side)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                observation_id,
                target_name,
                datetime.now(timezone.utc).isoformat(),
                mount_ra_deg,
                mount_dec_deg,
                solved_ra_deg,
                solved_dec_deg,
                pier_side,
            )
        )
        await db.commit()
    log.info(f"[DB] Pointing error recorded for observation {observation_id} ({target_name})")


# ─────────────────────────────────────────────────────────────
# Spectrum flux
# ─────────────────────────────────────────────────────────────

# Measured values of one spectrum_flux row, filled from the calculate_flux
# REDUCTION sub-plugin's result (plugins/reduction_plugins/spectrum_flux_helpers.py
# ::SpectrumFlux) -- listed here so this module never imports a plugin.
SPECTRUM_FLUX_MEASUREMENT_COLUMNS: tuple[str, ...] = (
    "method_version",
    "center_x",
    "center_y",
    "angle_deg",
    "trace_method",
    "bands_used",
    "trace_sigma_px",
    "sigma_axes_px",
    "background_adu",
    "background_noise_adu",
    "total_adu",
    "column_max_adu",
    "column_max_x",
    "peak_pixel_adu",
    "peak_pixel_x",
    "peak_pixel_y",
    "saturated",
    "hot_pixels_replaced",
)


async def db_insert_spectrum_flux(
    observation_id: str,
    target_name: str,
    magnitude_v: float | None,
    image_name: str,
    exposure_s: float | None,
    measurement: dict,
) -> None:
    """Records the flux measured on one raw science sub-exposure, for trending
    spectrum intensity over time (transparency, exposure tuning). `measurement`
    must hold every key of SPECTRUM_FLUX_MEASUREMENT_COLUMNS (a KeyError names
    the missing one); extra keys are ignored. target_name and magnitude_v are
    redundant with observations/targets.db but kept for readability, same
    precedent as pointing_errors.target_name."""
    values = [measurement[column] for column in SPECTRUM_FLUX_MEASUREMENT_COLUMNS]
    columns = ("observation_id", "target_name", "magnitude_v", "image_name", "recorded_at", "exposure_s") + (
        SPECTRUM_FLUX_MEASUREMENT_COLUMNS
    )
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            f"INSERT INTO spectrum_flux ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
            (
                observation_id,
                target_name,
                magnitude_v,
                image_name,
                datetime.now(timezone.utc).isoformat(),
                exposure_s,
                *values,
            ),
        )
        await db.commit()

# ─────────────────────────────────────────────────────────────
# Aerosol optical depth measured on reference stars (aerosol_depth)
# ─────────────────────────────────────────────────────────────

AEROSOL_DEPTH_COLUMNS = (
    "observation_id", "session_id", "measured_at", "star", "reference", "reference_label",
    "airmass", "tau_applied", "tau", "error", "rms_mag", "cams_aod", "cams_time", "method_version",
)


async def db_insert_aerosol_depth(measurement: dict) -> None:
    """Records one aerosol optical depth measurement. `measurement` must hold
    every key of AEROSOL_DEPTH_COLUMNS (a KeyError names the missing one);
    measured_at is the middle of the observation (ISO UTC)."""
    values = [measurement[column] for column in AEROSOL_DEPTH_COLUMNS]
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            f"INSERT INTO aerosol_depth ({', '.join(AEROSOL_DEPTH_COLUMNS)}) "
            f"VALUES ({', '.join('?' * len(AEROSOL_DEPTH_COLUMNS))})",
            values,
        )
        await db.commit()


async def db_get_aerosol_depths(since: str, until: str) -> list[dict]:
    """The aerosol optical depth measurements whose measured_at lies in
    [since, until) (ISO UTC), oldest first."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM aerosol_depth WHERE measured_at >= ? AND measured_at < ? ORDER BY measured_at",
            (since, until),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


# ─────────────────────────────────────────────────────────────
# Sky background measured on the guide images (sky_background)
# ─────────────────────────────────────────────────────────────

SKY_BACKGROUND_COLUMNS = (
    "observation_id", "image", "role", "measured_at", "rate_adu_s_arcsec2", "noise_adu", "mean_adu",
    "temp_image_c", "temp_dark_c", "temp_source", "focuser_temp_c", "env_temp_c", "env_humidity_percent",
    "temperature_coefficient", "correction_adu", "camera", "exposure_s", "gain", "offset", "binning",
    "naxis1", "naxis2", "sampling_arcsec", "reference_rate", "ratio", "dmag", "target_alt_deg",
    "target_az_deg", "moon_illumination", "moon_distance_deg", "moon_alt_deg", "sun_alt_deg",
    "method_version",
)


async def db_insert_sky_background(measurement: dict) -> None:
    """Records the sky background of one guide image. `measurement` must hold
    every key of SKY_BACKGROUND_COLUMNS (a KeyError names the missing one);
    measured_at is the middle of the image's exposure (ISO UTC)."""
    values = [measurement[column] for column in SKY_BACKGROUND_COLUMNS]
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            f"INSERT INTO sky_background ({', '.join(SKY_BACKGROUND_COLUMNS)}) "
            f"VALUES ({', '.join('?' * len(SKY_BACKGROUND_COLUMNS))})",
            values,
        )
        await db.commit()


async def db_get_sky_backgrounds(since: str, until: str) -> list[dict]:
    """The sky background measurements whose measured_at lies in [since,
    until) (ISO UTC), oldest first."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM sky_background WHERE measured_at >= ? AND measured_at < ? ORDER BY measured_at",
            (since, until),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


# ─────────────────────────────────────────────────────────────
# BeSS validation (spectra waiting for the observer's decision)
# ─────────────────────────────────────────────────────────────

# Life of a spectrum meant for BeSS: pending (waiting for the observer) →
# accepted (by the observer) → sent (to BeSS by hand, marked by the observer)
# → bess_validated (accepted by BeSS, to be found by Rosace); or rejected by
# the observer. The observer's decision can change until it is sent.
BESS_DECIDABLE_STATUSES = ("pending", "accepted", "rejected")


async def db_queue_bess_validation(
    observation_id: str, session_id: str, star: str, final_spectrum: str
) -> bool:
    """Adds a spectrum to the BeSS validation list, status 'pending'. A row that
    already exists is left untouched (a reduction run again never undoes a
    decision). Returns True when a row was added."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        cursor = await db.execute(
            "INSERT OR IGNORE INTO bess_validation "
            "(observation_id, session_id, star, final_spectrum, created_at) VALUES (?, ?, ?, ?, ?)",
            (observation_id, session_id, star, final_spectrum, datetime.now(timezone.utc).isoformat()),
        )
        await db.commit()
        return cursor.rowcount > 0


async def db_get_bess_validations() -> list[dict]:
    """Spectra not validated in BeSS yet -- sent ones included, so the observer
    keeps an eye on BeSS's validation --, with their observation's start and
    their session's start: most recent session first, then by observation time."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT v.observation_id, v.session_id, v.star, v.final_spectrum, v.status,
                   v.decided_at, v.decided_by, v.comment, v.sent_at,
                   o.created_at AS observed_at, s.started_at AS session_started_at
            FROM bess_validation v
            LEFT JOIN observations o ON o.id = v.observation_id
            LEFT JOIN sessions s ON s.id = v.session_id
            WHERE v.status != 'bess_validated'
            ORDER BY s.started_at DESC, v.session_id, o.created_at
            """
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


async def db_get_bess_validation(observation_id: str) -> dict | None:
    """One spectrum of the BeSS validation list, whatever its status, with its
    observation's start and its session's start and directory; None when
    unknown."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT v.*, o.created_at AS observed_at, s.started_at AS session_started_at, s.session_dir
            FROM bess_validation v
            LEFT JOIN observations o ON o.id = v.observation_id
            LEFT JOIN sessions s ON s.id = v.session_id
            WHERE v.observation_id = ?
            """,
            (observation_id,),
        ) as cursor:
            row = await cursor.fetchone()
    return dict(row) if row else None


async def db_get_bess_validations_by_stars(names: list[str]) -> list[dict]:
    """Every spectrum of the BeSS validation list, whatever its status, whose
    star (the queried name) is one of these names, with its session's directory."""
    if not names:
        return []
    placeholders = ", ".join("?" * len(names))
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""
            SELECT v.*, s.session_dir
            FROM bess_validation v
            LEFT JOIN sessions s ON s.id = v.session_id
            WHERE v.star IN ({placeholders})
            """,
            list(names),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


async def db_set_bess_decision(observation_id: str, decision: str, user: str, comment: str | None) -> int:
    """The observer's decision ('accepted' or 'rejected'), replacing any
    earlier one, as long as the spectrum has not been sent to BeSS; 'pending'
    takes the decision back (decided_at and decided_by cleared, the comment
    kept). Returns the number of rows changed (0: unknown, or already sent)."""
    if decision not in BESS_DECIDABLE_STATUSES:
        raise ValueError(f"Unknown decision: {decision!r}")
    decided = decision != "pending"
    placeholders = ", ".join("?" * len(BESS_DECIDABLE_STATUSES))
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        cursor = await db.execute(
            f"UPDATE bess_validation SET status = ?, decided_at = ?, decided_by = ?, comment = ? "
            f"WHERE observation_id = ? AND status IN ({placeholders})",
            (decision, datetime.now(timezone.utc).isoformat() if decided else None, user if decided else None,
             comment or None, observation_id, *BESS_DECIDABLE_STATUSES),
        )
        await db.commit()
        return cursor.rowcount


async def db_mark_bess_sent(observation_id: str) -> int:
    """Records that the observer sent an accepted spectrum to BeSS (by hand,
    for now): status 'sent', sent_at now. Returns the number of rows changed
    (0: unknown, or not 'accepted')."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        cursor = await db.execute(
            "UPDATE bess_validation SET status = 'sent', sent_at = ? WHERE observation_id = ? AND status = 'accepted'",
            (datetime.now(timezone.utc).isoformat(), observation_id),
        )
        await db.commit()
        return cursor.rowcount


# ─────────────────────────────────────────────────────────────
# Time budget (time_ledger.py, time_budget.py)
# ─────────────────────────────────────────────────────────────

async def db_insert_time_segment(session_id: str, started_at: datetime, ended_at: datetime,
                                 category: str, step: str | None, observation_id: str | None,
                                 outcome: str | None) -> None:
    """Records one closed interval of the session's time line."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            "INSERT INTO time_segments (session_id, started_at, ended_at, category, step, "
            "observation_id, outcome) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (session_id, started_at.isoformat(), ended_at.isoformat(), category,
             step or None, observation_id or None, outcome),
        )
        await db.commit()


async def db_mark_segments_failed(observation_id: str) -> None:
    """Marks every recorded interval of an observation as a failed attempt."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute(
            "UPDATE time_segments SET outcome = 'failed' WHERE observation_id = ?",
            (observation_id,),
        )
        await db.commit()


async def db_get_night_time_data(session_dir: str) -> tuple[list[dict], list[dict], dict[str, dict]]:
    """Everything the time budget of one night needs: its sessions (oldest
    first), their time segments (in time order) and the time measurements of
    their observations, {observation_id: {measurement: value}}."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, started_at, closed_at FROM sessions WHERE session_dir = ? ORDER BY started_at",
            (session_dir,),
        ) as cur:
            sessions = [dict(r) for r in await cur.fetchall()]
        ids = [s["id"] for s in sessions]
        if not ids:
            return [], [], {}
        marks = ",".join("?" * len(ids))
        async with db.execute(
            f"SELECT session_id, started_at, ended_at, category, step, observation_id, outcome "
            f"FROM time_segments WHERE session_id IN ({marks}) ORDER BY started_at, id",
            ids,
        ) as cur:
            segments = [dict(r) for r in await cur.fetchall()]
        async with db.execute(
            f"SELECT id, science_exposure_s, slew_s, guiding_settle_s "
            f"FROM observations WHERE session_id IN ({marks})",
            ids,
        ) as cur:
            measurements = {r["id"]: dict(r) for r in await cur.fetchall()}
    return sessions, segments, measurements


async def db_get_night_session_dirs(night: str) -> list[str]:
    """The session directories of the night `night` (YYYY-MM-DD, the date
    their name starts with), as recorded in sessions."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(
            "SELECT DISTINCT session_dir FROM sessions WHERE session_dir IS NOT NULL ORDER BY session_dir"
        ) as cur:
            dirs = [r[0] for r in await cur.fetchall()]
    return [d for d in dirs if Path(d).name.startswith(f"{night}_")]


async def db_get_night_report_data(session_dir: str, history_days: int = 30) -> dict:
    """Everything the night report reads from rosace.db, for the night
    session_dir belongs to: its sessions (oldest first), every observation
    of them (time order, every column), each observation's final_spectrum
    document, the science frames' flux (spectrum_flux), the aerosol optical
    depths measured on them (aerosol_depth), the sky background of their
    guide images (sky_background), and the pointing errors of the night and
    of the history_days before it. Read only."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM sessions WHERE session_dir = ? ORDER BY started_at", (session_dir,)
        ) as cur:
            sessions = [dict(r) for r in await cur.fetchall()]
        data = {"sessions": sessions, "observations": [], "documents": {}, "flux": {},
                "pointing_errors": [], "pointing_history": [], "aerosol_depths": [], "sky_backgrounds": []}
        ids = [s["id"] for s in sessions]
        if not ids:
            return data
        marks = ",".join("?" * len(ids))
        async with db.execute(
            f"SELECT * FROM observations WHERE session_id IN ({marks}) ORDER BY created_at", ids
        ) as cur:
            data["observations"] = [dict(r) for r in await cur.fetchall()]
        obs_ids = [o["id"] for o in data["observations"]]
        if obs_ids:
            obs_marks = ",".join("?" * len(obs_ids))
            async with db.execute(
                f"SELECT observation_id, file FROM observation_documents "
                f"WHERE name = 'final_spectrum' AND observation_id IN ({obs_marks})", obs_ids
            ) as cur:
                data["documents"] = {r["observation_id"]: r["file"] for r in await cur.fetchall()}
            async with db.execute(
                f"SELECT observation_id, exposure_s, total_adu, saturated FROM spectrum_flux "
                f"WHERE observation_id IN ({obs_marks}) ORDER BY recorded_at", obs_ids
            ) as cur:
                for r in await cur.fetchall():
                    data["flux"].setdefault(r["observation_id"], []).append(dict(r))
            async with db.execute(
                f"SELECT * FROM pointing_errors WHERE observation_id IN ({obs_marks}) ORDER BY recorded_at",
                obs_ids
            ) as cur:
                data["pointing_errors"] = [dict(r) for r in await cur.fetchall()]
            async with db.execute(
                f"SELECT * FROM aerosol_depth WHERE observation_id IN ({obs_marks}) ORDER BY measured_at",
                obs_ids
            ) as cur:
                data["aerosol_depths"] = [dict(r) for r in await cur.fetchall()]
            async with db.execute(
                f"SELECT * FROM sky_background WHERE observation_id IN ({obs_marks}) ORDER BY measured_at",
                obs_ids
            ) as cur:
                data["sky_backgrounds"] = [dict(r) for r in await cur.fetchall()]
        start = datetime.fromisoformat(sessions[0]["started_at"])
        since = (start - timedelta(days=history_days)).isoformat()
        async with db.execute(
            "SELECT * FROM pointing_errors WHERE recorded_at >= ? AND recorded_at < ? ORDER BY recorded_at",
            (since, sessions[0]["started_at"]),
        ) as cur:
            data["pointing_history"] = [dict(r) for r in await cur.fetchall()]
    return data


async def db_replace_night_time_budget(night: str, seconds: dict[str, float]) -> None:
    """Replaces the budget rows of one night (one per category), in one transaction."""
    total = sum(seconds.values())
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute("DELETE FROM night_time_budget WHERE night = ?", (night,))
        await db.executemany(
            "INSERT INTO night_time_budget (night, category, seconds, percent, computed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [(night, category, round(value, 1), round(100 * value / total, 2) if total else 0.0, now)
             for category, value in seconds.items()],
        )
        await db.commit()


# ─────────────────────────────────────────────────────────────
# Observation documents (Observation.documents)
# ─────────────────────────────────────────────────────────────

async def db_record_documents(obs_id: str, documents: dict[str, str]) -> None:
    """Copies an observation's final documents into observation_documents
    (one row per name, replaced when the file changes)."""
    if not documents:
        return
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.executemany(
            "INSERT OR REPLACE INTO observation_documents (observation_id, name, file) VALUES (?, ?, ?)",
            [(obs_id, name, file) for name, file in documents.items()],
        )
        await db.commit()


async def db_get_document(obs_id: str, name: str) -> tuple[str, str] | None:
    """(file name, session directory) of an observation's document, or None."""
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        async with db.execute(
            "SELECT d.file, s.session_dir FROM observation_documents d "
            "JOIN observations o ON o.id = d.observation_id "
            "JOIN sessions s ON s.id = o.session_id "
            "WHERE d.observation_id = ? AND d.name = ?",
            (obs_id, name),
        ) as cursor:
            row = await cursor.fetchone()
    return (row[0], row[1]) if row and row[1] else None
