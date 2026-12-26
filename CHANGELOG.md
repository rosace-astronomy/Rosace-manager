# Changelog

All notable changes to Rosace, for someone using it. Versions are numbered
X.Y.Z.n (see CLAUDE.md, "Versioning"); only published versions (X.Y.Z.0)
are listed, newest first. The reasons behind the changes are in
[HISTORY.md](HISTORY.md).

## [Unreleased]

### Changed

- The All_stars program takes the wide-field image and runs the whole
  native reduction (final spectrum, plots, summary), like Be_stars but
  without the BeSS validation.
- The guide image taken by the focus measurement, right after PHD2 settles
  and before the science exposures, is named after the star
  (`GUIDING_<star>_10s_...`) and recorded in the observation file.
- The A0V program's planner proposes a CALSPEC star first when one is
  observable, a plain A0V otherwise.

### Added

- The sky background is measured on every observation's guide images (new
  `sky_background` reduction step, « Sky-level »): raw image minus guiding
  dark, corrected for the temperature, in ADU/s/arcsec² and in magnitudes
  above a perfect sky declared in the configuration
  (`subplugin_params.sky_background`, with the camera setup it holds for).
  Recorded in the database (`sky_background` table, with the Moon and the
  Sun), shown in the observation summary, on the Be validation page and in
  the night report.
- The night report has a sky background page: the level through the night,
  above the altitudes of the Moon, the Sun and the targets. Failed targets
  are red crosses; three failures in a row or more are one black cross with
  their count, per half hour. The Moon's phase is drawn at the top.
- The observation summary shows the Moon's phase in its header.
- An environment sensor (INDI weather interface, role `environment`) is read
  at every guide image and guiding dark (`ENV-TEMP`, `ENV-HUM`, `ENV-DEWP`
  header cards) and at every observation (`env_temp_c`,
  `env_humidity_percent`, `env_dewpoint_c` measurements).
- The aerosol optical depth τ is measured on every reference star of the
  A0V program (new `aerosol_depth` reduction step: against its CALSPEC
  spectrum, otherwise a typical A0V spectrum), recorded in the database
  with the CAMS forecast of the moment (`subplugin_params.aerosol_depth.cams`,
  off by default) and listed in the night report. The correction keeps the
  configured τ unless `subplugin_params.atmosphere.tau_source` is set to
  `measured`. The observation summary of a reference star shows τ among
  its quality indicators and the fit on its sky page.
- PHD2 no longer chooses its guide star near the slit: it chooses either
  below or above a band around the slit (60 px high,
  `subplugin_params.pointing_72ed.phd2_exclusion_band_px`; 0 = the whole
  image as before), the side with more stars first. The zone and the star
  PHD2 chose are shown on the « Guidage » panel and in the observation
  summary.

- A reduction step `atmosphere`, after the instrumental response: it removes
  the atmospheric extinction (Rayleigh, ozone, aerosols) at the observation's
  air mass, so spectra taken low on the horizon keep their true colour. Its
  aerosol depth is set in the configuration (`atmosphere.tau`, required by
  the programs that run it). Goes with an instrumental response measured out
  of the atmosphere.
- A night report, written at the end of every session into the night's
  directory: `<date>_night_report.pdf`, in English. Thumbnails of the
  night's final spectra (24 per page, marked « clouds » when the flux
  dropped during the series), then a comment written automatically
  (failures and their probable cause, clear and cloudy periods, the Moon,
  anomalies found in the data), then the time budget, which no longer has a
  PDF of its own (its CSV stays). `rosace --night-report DATE` writes it for
  a past night.
- The star's placement across the slit, measured on its light on the guide
  image taken after the science exposures: the star and the dark slit are
  fitted together, giving their offset in pixels and arcseconds and as a
  percentage of the slit's half-width (0 % in the middle, 100 % at the
  edge; the width is `subplugin_params.guiding.slit_width_px`, 4.1 px for a
  23 µm slit). In the log, in the summary PDF (page 1 and a new panel on
  page 2) and on the BeSS validation page (spectra already in the list:
  `rosace --build-validation-data --apply`). **Before starting this
  version**, add two `REAL` columns to the `observations` table of an
  existing `rosace.db`: `slit_offset_y_px` and `slit_offset_percent`.
- `rosace --horizon`: checks the local horizon on the sky. The mount points
  at each point of it (`340 345`, a zone `280-20/5`, or the whole horizon
  file), an image is taken with the guiding camera, plate-solved
  (`--no-solve` by day, with `--exposure`) and shown with a cross at the
  slit; you say whether the sky is clear, higher or lower. The answers go
  to a new, complete horizon file (the current one corrected and
  completed; `--new`: from a blank one, every 10° at the minimum
  altitude), the current one is never changed. It moves the mount: stay
  next to it. Refused while a session runs.
- The distance to the Moon, for every program the multi-program selector
  runs: while the Moon is up, a target closer to it than a minimum
  distance × the Moon's illuminated fraction is not observed (half Moon:
  half the distance; Moon down: no constraint). The installation's value
  (`subplugin_params.selector.min_moon_distance_deg`, 0 = off) applies to
  every program and to the manual list; a program may ask for more
  (`min_moon_distance_deg` in its planner's params: 45° for `PN` and
  `Cataclysmic`, 30° for `A0V`). Each observation now records the Moon's
  distance, illuminated fraction and altitude at the start of its science
  exposures. **Before starting this version**, add three columns to the
  `observations` table of an existing `rosace.db` (`moon_distance_deg`,
  `moon_illumination`, `moon_altitude_deg`, all `REAL`), or every
  observation fails: `ALTER TABLE observations ADD COLUMN moon_distance_deg
  REAL;` and the same for the two others.
- The `A0V` program now observes on its own (with the multi-program
  selector): one reference star at the start of the night, then one every
  4 hours, the stars taking turns among those nearly as high as the best
  one (air mass at most 1.5); after a failed attempt (clouds) it waits
  30 minutes. Time shares: `Be_stars` 75 % (was 80 %), `A0V` 5 %.
- `rosace --list-programs`: every scientific program with its planner
  (or « manual list » when it has none), its time share and its
  description.
- The `A0V` program, for reference stars (CALSPEC and clean A0V) used to
  measure the instrumental response: the same acquisition and reduction as
  `Be_stars`, without the BeSS validation queue or the Demetra export. Not
  active by itself yet: observed through the manual list (Program column
  `A0V`). To use it, create the program in the catalogue (`POST /programs`)
  and link its stars to it with their exposure time.
- On the main page, each observation's row ends with « Résumé » and
  « Spectre » buttons, which open its summary PDF and its final spectrum in
  a new tab — shown only when the observation has that document (a program
  that makes no summary or no spectrum plot has no button).
- The night's time budget: at the end of each session, Rosace writes where
  the night's time went — science exposure (shutter open), readout, slew,
  fine pointing, PHD2 settling, calibrations, measurements on the target,
  waits, failed attempts... — as a one-page PDF and a CSV in the night's
  directory (`<date>_time_budget.pdf`/`.csv`), and as rows of the new table
  `night_time_budget` of `rosace.db`, for statistics over weeks or months.
  **Before starting this version**, add three columns to the
  `observations` table of an existing `rosace.db` (`science_exposure_s`,
  `slew_s`, `guiding_settle_s`, all `REAL`), or every observation fails:
  `ALTER TABLE observations ADD COLUMN science_exposure_s REAL;` and the
  same for the two others.
- `rosace --salon-mode <night>`: the real instrument at work by day,
  indoors (an astronomy fair). The mount, the spectrograph's lamps and the
  guiding and pointing cameras are driven for real, while the sky is
  replayed from the named night: every successful observation of it, again
  and again, each type of object through its own program so the different
  steps show on screen, and every fifth observation failing on a "cloud".
  The science camera may stay unplugged. Configured by
  `~/.config/rosace/config_salon.yaml` and `hardware_salon.yaml` (templates
  in `conf/`), data under `~/.rosace-salon`; the real installation's data
  are only read. The GUI shows MODE SALON. `--no-hardware` tests it at home
  without the instrument, every device replayed as in the demo.
- The Simbad servers used to import stars are set in the configuration,
  tried in order: when the first does not answer, the next one is used, and
  the rest of an import list no longer waits for the dead server star after
  star. **The key `simbad_tap_urls` is required**: add it to your
  `config.yaml` (copy it from the packaged `conf/config.yaml`: the CDS in
  Strasbourg, then its mirror at Harvard), or Rosace does not start.
- The demo's Docker image is published on Codeberg's container registry:
  `docker run ... codeberg.org/francoiscochard/rosace-demo`, nothing to
  build (see `docker/README.md`).
- The `rosace` command works (it failed at once before): `rosace` starts
  the server, with the same options as `python -m rosace.main`.
- `--port` and `--host` choose where the server listens, e.g.
  `rosace --demo-mode --port 8001` beside a real server.
- `--version` prints the version; the server's first log line gives the
  version and the configuration in use.
- `rosace --init-config` creates `~/.config/rosace/config.yaml`, a copy of
  the simulators configuration to adapt to the installation.
- `rosace --purge-failed <date>` removes what a night's failed acquisitions
  left (database rows, guide images, observation files), keeping every
  other observation complete; without `--apply`, only lists what would go.
- Tab completion of the `rosace` options (one line to add to `~/.bashrc`,
  see README.md).

### Changed

- Stars are placed in the slit at their position of the day: their proper
  motion since 2000 (from Simbad, up to 9″ for Vega) is now applied when
  putting the star on the slit, and when marking it on the guide images of
  the summary and the Be validation page. `targets.db` gets two columns
  (`pmra`, `pmdec`), filled from Simbad for existing stars by a one-off
  script; stars imported from Simbad get them directly. The log says which
  proper motion was applied to each observation.
- The star is placed more precisely in the slit: the plate solve that puts
  it there (`pointing_72ed`) now works on a window of the guide image
  centred on the slit (`subplugin_params.pointing_72ed.solve_window_fraction`,
  0.5 of the image's height), where the astrometric solution is more
  accurate than over the whole image. When the window holds too few stars,
  the whole image is solved with a finer distortion model (SIP order 3).
  The log says which was used (`window_order2` / `full_order3`).
- An installation's own configuration now lives in `~/.config/rosace/`
  (`config.yaml`, and its hardware profiles next to it), outside the code:
  a bare `rosace` starts it, or the INDI simulators when there is none.
  `conf/base_data_dir.yaml` and the `~/.rosace/conf/config.yaml` lookup are
  gone. `rosace --check-config` also names the hardware profile found.
- A mistake on the command line (unknown option, typo, bad port, options
  that do not go together) is reported clearly, with exit code 2, instead of
  a Python traceback or being silently ignored; `--option=value` is accepted.
- `POST /programs` refuses a name already taken, whatever its case (HTTP
  409 « Programme déjà existant »), instead of creating a second program of
  the same name. Looking a program or a star up by name no longer treats
  `_` or `%` as wildcards (`A_B` could find `AxB`, even for a `DELETE`).
- The API page `/docs` (and `/redoc`) asks to log in to the interface first,
  with a link, instead of showing operations that then all fail with 401.
- The terminal where Rosace runs no longer shows a line for every web
  request (`GET /status ...`), nor Rosace's DEBUG lines: only what the
  interface's Journal shows. `rosace.log` still holds the DEBUG lines.

### Fixed

- A device or PHD2 that does not answer in time is now said in full
  (« no answer within 5 s », with the address tried) when a session
  starts and by the « Test » button; the message was empty.

## [0.1.0.0] — 2026-10-25

First numbered version. Rosace at this point:

- Runs a whole night on its own, from target selection to archiving, and
  stops cleanly when asked; start and stop can be scheduled at a time of day.
- Web interface: session control, observations list with live step
  progress, log, guide image, 2D and 1D spectrum viewers; login accounts.
- Target catalogue and scientific programs, with Simbad import.
- Multi-program selector: one planner per program (Be stars, random pick,
  hand-written observation list), time shares, local horizon mask,
  meridian filter.
- 72ED setup (AM3 mount, Alpy 600, INDI, PHD2): measured homing, pointing
  corrected by plate solving, slit position measured on each observation,
  PHD2 guiding onto the slit, guiding-camera focus measurement, recovery
  from a dead guiding camera.
- Science camera cooled to a per-night temperature; dark, bias, lamp and
  flat series reused when possible, dark library by temperature.
- Native reduction of Be star spectra down to a BeSS-compliant FITS:
  masters, preprocessing with hot-pixel replacement, tilt and smile,
  extraction, stacking, dispersion law, wavelength calibration, response,
  scaling, crop; resolving power, signal-to-noise ratio and guiding
  statistics in the header; plots and a summary PDF per observation.
- PHD2 guide log rebuilt for each observation; FRIPON all-sky image and
  wide-field image of the target's field.
- BeSS validation page (`/be/`): each Be spectrum checked by the observer,
  compared with the star's earlier Rosace and BeSS spectra.
- Export to Shelyak's Demetra software.
- Demo on replayed hardware (`--demo-mode`), and its Docker image.
