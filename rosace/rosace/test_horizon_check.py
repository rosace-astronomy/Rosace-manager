"""
Tests for horizon_check.py (rosace --horizon): fake devices, scripted answers.
Run: pytest test_horizon_check.py -v
"""

import asyncio
import sqlite3
import time
from datetime import datetime, timezone

import numpy as np
import pytest
from astropy.coordinates import SkyCoord
from astropy.io import fits

from rosace import horizon_check as hc
from rosace.astro_math import altitude_deg, azimuth_deg
from rosace.hardware.errors import DeviceCommandError
from rosace.hardware.spectroscope import LightSource
from rosace.horizon import load_horizon

PROFILE = "Horizon Test\n90 20\n180 20\n270 20\n350 46\n"


class FakeMount:
    def __init__(self):
        self.slews, self.calls, self.parked, self.pier = [], [], False, "west"
        self.fail, self.interrupt, self.abort_error = False, False, None

    async def slew_to(self, ra, dec):
        if self.interrupt:
            raise KeyboardInterrupt
        if self.fail:
            raise DeviceCommandError("mount refused")
        now = datetime.now(timezone.utc)
        self.slews.append((azimuth_deg(ra, dec, hc.SITE_LATITUDE_DEG, hc.SITE_LONGITUDE_DEG, now),
                           altitude_deg(ra, dec, hc.SITE_LATITUDE_DEG, hc.SITE_LONGITUDE_DEG, now)))

    async def abort(self):
        self.calls.append("abort")
        if self.abort_error:
            raise DeviceCommandError(self.abort_error)

    async def is_parked(self):
        return self.parked

    async def unpark(self):
        self.calls.append("unpark")

    async def get_pier_side(self):
        return self.pier

    async def disconnect(self):
        self.calls.append("disconnect")


class FakeSpectroscope:
    def __init__(self):
        self.light = None

    async def set_light_source(self, source):
        self.light = source

    async def disconnect(self):
        pass


class FakeCamera:
    def __init__(self, spectroscope):
        self.spectroscope, self.exposures, self.silent = spectroscope, [], False

    async def expose(self, seconds):
        if self.silent:
            await asyncio.sleep(60)
        self.exposures.append((seconds, self.spectroscope.light))
        level = 100 if self.spectroscope.light is LightSource.DARK else 1000
        return fits.HDUList([fits.PrimaryHDU(np.full((30, 40), level, dtype=np.uint16))])

    async def disconnect(self):
        pass


class Bench:
    """The fake instrument, the scripted answers and the files of one test."""

    def __init__(self, tmp_path, monkeypatch):
        self.mount, self.spectroscope = FakeMount(), FakeSpectroscope()
        self.camera = FakeCamera(self.spectroscope)
        self.horizon = tmp_path / "Horizon.txt"
        self.horizon.write_text(PROFILE)
        self.output = tmp_path / "Horizon_2026-12-01.txt"
        self.params, self.connected_here = {"spectroscope": {}}, {"mount"}
        self.answers, self.prompts, self.connects = [], [], 0
        self.solves, self.solve_shift = True, (0.0, 0.0)
        self.tmp_path, self.monkeypatch = tmp_path, monkeypatch

        async def connect_devices(names, tag):
            self.connects += 1
            devices = {"mount": self.mount, "guiding_camera": self.camera, "spectroscope": self.spectroscope}
            return {name: devices[name] for name in names}, self.params, set(self.connected_here)

        async def solve_wcs(path, ra_hint, dec_hint, **kwargs):
            if not self.solves:
                raise hc.plate_solve_helper.PlateSolveError("no solution")
            self.hint = (ra_hint, dec_hint)

        def solve_result(path, x, y):
            return SkyCoord(self.hint[0] + self.solve_shift[0], self.hint[1] + self.solve_shift[1],
                            unit="deg", frame="icrs")

        def answer(prompt):
            self.prompts.append(prompt)
            reply = self.answers.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return reply

        monkeypatch.setattr(hc, "HORIZON_FILE", self.horizon)
        monkeypatch.setattr(hc, "BASE_DATA_DIR", tmp_path / "data")
        monkeypatch.setattr(hc, "DB_PATH", tmp_path / "rosace.db")
        monkeypatch.setattr(hc, "SEQUENCER_BACKEND", "indi")
        monkeypatch.setattr(hc, "SIMULATED_EQUIPMENT", False)
        monkeypatch.setattr(hc, "SUBPLUGIN_PARAMS", {"guiding": {"exposure_seconds": 10}})
        monkeypatch.setattr(hc, "astronomical_day_local_date", lambda: "2026-12-01")
        monkeypatch.setattr(hc.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(hc.subprocess, "Popen", lambda *a, **k: None)
        monkeypatch.setattr(hc.hardware_connectivity, "connect_devices", connect_devices)
        monkeypatch.setattr(hc.hardware_connectivity, "_load_hardware_config", lambda: {})
        monkeypatch.setattr(hc.plate_solve_helper, "solve_wcs", solve_wcs)
        monkeypatch.setattr(hc.plate_solve_helper, "solve_result", solve_result)
        monkeypatch.setattr("builtins.input", answer)

    def check(self, azimuths, answers, **kwargs):
        """Runs the check: "y" to start, then the answers."""
        self.answers = ["y", *answers]
        return hc.check_horizon(azimuths, **kwargs)

    def written(self):
        return dict(load_horizon(self.output))


@pytest.fixture
def bench(tmp_path, monkeypatch):
    return Bench(tmp_path, monkeypatch)


class TestParseAzimuths:

    @pytest.mark.parametrize("arguments, expected", [
        ([], []),
        (["340", "345", "355"], [340, 345, 355]),
        (["25-75"], [25, 35, 45, 55, 65, 75]),
        (["25-40/5"], [25, 30, 35, 40]),
        (["25-42/5"], [25, 30, 35, 40, 42]),
        (["340-20"], [340, 350, 0, 10, 20]),
        (["340-20/20", "0", "345"], [340, 0, 20, 345]),
        (["0-360/90"], [0, 90, 180, 270]),
        (["360"], [0]),
        (["12.5"], [12.5]),
        (["350-360"], [350, 0]),
    ])
    def test_valid(self, arguments, expected):
        assert hc.parse_azimuths(arguments) == expected

    @pytest.mark.parametrize("argument", ["abc", "25-", "-25", "25/5", "400", "25-75/0", "30-30", "1-2-3", ""])
    def test_invalid(self, argument):
        with pytest.raises(ValueError):
            hc.parse_azimuths([argument])


class TestBuildVisits:

    def _aims(self, azimuths, **kwargs):
        return [(v.azimuth, v.aim) for v in hc.build_visits(azimuths, lambda az: 30, 10, **kwargs)]

    def test_one_side_then_the_other(self):
        assert self._aims([270, 90, 350, 10]) == [(10, 10), (90, 90), (270, 270), (350, 350)]

    def test_starts_on_the_side_given(self):
        assert self._aims([90, 350], first_side="west") == [(350, 350), (90, 90)]

    @pytest.mark.parametrize("azimuth, aims", [
        (0, [(0, 3), (0, 357)]), (180, [(180, 177), (180, 183)]),
        (1, [(1, 3)]), (359, [(359, 357)]), (178, [(178, 177)]), (182, [(182, 183)]),
        (3, [(3, 3)]), (357, [(357, 357)]),
    ])
    def test_never_aims_close_to_the_meridian(self, azimuth, aims):
        assert self._aims([azimuth]) == aims

    @pytest.mark.parametrize("given, expected", [(5, 10), (30, 30), (89, 85)])
    def test_altitude_bounds(self, given, expected):
        assert hc.build_visits([90], lambda az: given, 10)[0].altitude == expected


class TestAnswers:

    def test_kept_point_goes_to_a_new_file(self, bench):
        assert bench.check([90], ["o"]) == hc.OK

        assert bench.written() == {90: pytest.approx(20, abs=0.1), 180: 20, 270: 20, 350: 46}
        assert bench.horizon.read_text() == PROFILE
        assert "# 90: checked, solved" in bench.output.read_text()

    def test_points_at_the_azimuth_and_altitude_asked_for(self, bench):
        bench.check([90], ["o"])

        assert bench.mount.slews == [(pytest.approx(90, abs=0.1), pytest.approx(20, abs=0.1))]

    @pytest.mark.parametrize("answers, altitude", [
        (["+"], 22), (["-"], 18), (["+5"], 25), (["-0.5"], 19.5), (["+", "+", "-1"], 23),
    ])
    def test_up_and_down(self, bench, answers, altitude):
        bench.check([90], [*answers, "o"])

        assert bench.written()[90] == pytest.approx(altitude, abs=0.1)
        assert len(bench.mount.slews) == len(answers) + 1

    @pytest.mark.parametrize("answer, limit", [("-50", 10), ("+80", 85)])
    def test_altitude_is_bounded(self, bench, answer, limit, capsys):
        bench.check([90], [answer, "o"])

        assert bench.written()[90] == pytest.approx(limit, abs=0.1)
        assert "Altitude limited" in capsys.readouterr().out

    def test_new_exposure_retakes_without_moving(self, bench):
        bench.check([90], ["e 0.005", "o"], solve=False)

        assert [e for e, _ in bench.camera.exposures] == [10, 0.005]
        assert len(bench.mount.slews) == 1

    def test_exposure_is_kept_for_the_next_points(self, bench):
        bench.check([90, 100], ["e 2", "o", "o"], solve=False)

        assert [e for e, _ in bench.camera.exposures] == [10, 2, 2]

    def test_new_image_without_moving(self, bench):
        bench.check([90], ["i", "o"], solve=False)

        assert len(bench.camera.exposures) == 2 and len(bench.mount.slews) == 1

    def test_skipped_point_keeps_its_old_value(self, bench):
        bench.check([90, 100], ["p", "+", "o"])

        assert bench.written()[90] == 20

    def test_previous_point(self, bench):
        bench.check([90, 100], ["o", "r", "+", "o", "o"])

        assert bench.written()[90] == pytest.approx(22, abs=0.1)

    def test_finish_keeps_what_was_answered(self, bench):
        assert bench.check([90, 100], ["o", "q"]) == hc.OK

        assert 100 not in bench.written() and 90 in bench.written()

    def test_unknown_answer_asks_again(self, bench, capsys):
        bench.check([90], ["what", "e 0", "o"])

        assert capsys.readouterr().out.count("Not understood") == 2

    def test_new_azimuth_is_added_at_the_interpolated_altitude(self, bench):
        bench.check([310], ["y", "o"])

        assert bench.written()[310] == pytest.approx(33, abs=0.1)

    def test_no_argument_checks_every_point_of_the_file(self, bench):
        bench.check([], ["o", "o", "y", "o", "o", "o"])   # 90, 177 | 183, 270, 350

        assert [round(az) for az, _ in bench.mount.slews] == [90, 177, 183, 270, 350]


class TestMeridian:

    def test_north_needs_both_sides_and_keeps_the_higher(self, bench):
        bench.check([0], ["+4", "o", "y", "o"])

        start = 20 + 0   # the second visit stays at the interpolated altitude
        first = bench.mount.slews[1][1]
        assert bench.written()[0] == pytest.approx(first, abs=0.1)
        assert first > start

    def test_north_seen_on_one_side_only_is_not_written(self, bench):
        bench.check([0, 90], ["o", "o", "y", "q"])

        assert 0 not in bench.written() and 90 in bench.written()

    def test_changing_side_is_confirmed(self, bench):
        bench.check([90, 270], ["o", "n"])

        assert len(bench.mount.slews) == 1
        assert any("flip" in prompt for prompt in bench.prompts)

    def test_starts_on_the_side_the_mount_is_on(self, bench):
        bench.mount.pier = "east"   # tube pointing west

        bench.check([90, 270], ["o", "y", "o"])

        assert [round(az) for az, _ in bench.mount.slews] == [270, 90]


class TestImages:

    def test_solved_altitude_is_the_one_written(self, bench, capsys):
        bench.solve_shift = (0.0, 1.0)
        bench.check([90], ["o"])

        assert bench.written()[90] == pytest.approx(20.7, abs=0.15)   # 1 deg of declination, at the east
        assert "WARNING: the mount points away" in capsys.readouterr().out

    def test_not_solved_writes_the_commanded_altitude(self, bench, capsys):
        bench.solves = False
        bench.check([90], ["o"])

        assert bench.written()[90] == pytest.approx(20, abs=0.1)
        assert "# 90: checked, not solved" in bench.output.read_text()
        assert "NOT solved" in capsys.readouterr().out

    def test_three_darks_then_the_sky(self, bench):
        bench.check([90], ["o"])

        assert [light for _, light in bench.camera.exposures] == [LightSource.DARK] * 3 + [LightSource.SKY]
        image, = (bench.tmp_path / "data" / "horizon" / "check_2026-12-01").glob("*.fits")
        assert fits.getdata(image).max() == 900

    def test_darks_are_taken_once_per_exposure_time(self, bench):
        bench.check([90, 100], ["o", "e 2", "o"])

        darks = [e for e, light in bench.camera.exposures if light is LightSource.DARK]
        assert darks == [10] * 3 + [2] * 3

    def test_no_dark_without_solve(self, bench):
        bench.check([90], ["o"], solve=False)

        assert [light for _, light in bench.camera.exposures] == [LightSource.SKY]

    def test_no_dark_when_the_spectroscope_cannot_hide_the_sky(self, bench):
        bench.params = {"spectroscope": {"obstructs_light": False}}
        bench.check([90], ["o"])

        assert [light for _, light in bench.camera.exposures] == [LightSource.SKY]

    def test_exposure_option(self, bench):
        bench.check([90], ["o"], exposure=0.001, solve=False)

        assert [e for e, _ in bench.camera.exposures] == [0.001]

    def test_preview_and_page_are_written(self, bench):
        bench.check([90], ["o"])

        directory = bench.tmp_path / "data" / "horizon" / "check_2026-12-01"
        assert (directory / "last.png").is_file() and (directory / "view.html").is_file()

    def test_preview_failure_is_not_blocking(self, bench, monkeypatch):
        monkeypatch.setattr(hc, "draw_preview", lambda *a: 1 / 0)

        assert bench.check([90], ["o"]) == hc.OK
        assert 90 in bench.written()

    def test_preview_has_row_0_at_the_bottom_and_the_slit_cross(self, tmp_path, monkeypatch):
        import matplotlib.image
        monkeypatch.setattr(hc, "SUBPLUGIN_PARAMS", {"guiding": {"slit_x": 100, "slit_y": 20}})
        data = np.zeros((100, 200), dtype=np.uint16)
        data[:10] = 1000
        path = tmp_path / "image.fits"
        fits.writeto(path, data)

        png = matplotlib.image.imread(hc.draw_preview(hc.Shot(path, 20, 90, False), "title"))[..., :3]

        assert png[-5:].mean() > 0.5 and png[png.shape[0] // 3].mean() < 0.1
        red = (png[..., 0] > 0.9) & (png[..., 1] < 0.1)
        assert np.argwhere(red)[:, 0].mean() > png.shape[0] / 2   # slit_y 20 of 100: lower half


class TestRefusals:

    def _refused(self, bench, capsys, message, azimuths=(90,), answers=(), **kwargs):
        assert bench.check(list(azimuths), answers, **kwargs) == hc.FAILED
        assert message in capsys.readouterr().out
        assert bench.mount.slews == []

    def test_internal_backend(self, bench, capsys, monkeypatch):
        monkeypatch.setattr(hc, "SEQUENCER_BACKEND", "internal")
        self._refused(bench, capsys, "sequencer_backend")
        assert bench.connects == 0

    def _session(self, bench, started_at):
        db = sqlite3.connect(bench.tmp_path / "rosace.db")
        db.execute("CREATE TABLE sessions (status TEXT, started_at TEXT)")
        db.execute("INSERT INTO sessions VALUES ('running', ?)", (started_at,))
        db.commit()
        db.close()

    def test_running_session(self, bench, capsys):
        self._session(bench, datetime.now(timezone.utc).isoformat())
        self._refused(bench, capsys, "a session is running")
        assert bench.connects == 0

    def test_session_left_running_by_an_old_crash_is_ignored(self, bench):
        self._session(bench, "2026-01-01T00:00:00+00:00")
        assert bench.check([90], ["o"]) == hc.OK

    def test_no_solve_field(self, bench, capsys, monkeypatch):
        monkeypatch.setattr(hc.shutil, "which", lambda name: None)
        self._refused(bench, capsys, "solve-field not found")

    def test_no_solve_field_needed_without_solve(self, bench, monkeypatch):
        monkeypatch.setattr(hc.shutil, "which", lambda name: None)
        assert bench.check([90], ["o"], solve=False) == hc.OK

    def test_no_exposure_time(self, bench, capsys, monkeypatch):
        monkeypatch.setattr(hc, "SUBPLUGIN_PARAMS", {})
        self._refused(bench, capsys, "no exposure time")

    def test_bad_horizon_file(self, bench, capsys):
        bench.horizon.write_text("90 abc\nfoo\n")
        self._refused(bench, capsys, "Horizon file")

    def test_hardware_not_connected(self, bench, capsys, monkeypatch):
        async def refuse(names, tag):
            raise RuntimeError("device 'mount': timeout")
        monkeypatch.setattr(hc.hardware_connectivity, "connect_devices", refuse)
        self._refused(bench, capsys, "device 'mount': timeout")

    def test_start_not_confirmed(self, bench):
        bench.answers = ["n"]
        assert hc.check_horizon([90]) == hc.OK
        assert bench.connects == 0

    def test_closed_input(self, bench):
        bench.answers = [EOFError()]
        assert hc.check_horizon([90]) == hc.OK
        assert bench.connects == 0


class TestPhd2:

    def _phd2(self, bench, monkeypatch, state):
        seen = []

        class FakePhd2:
            def __init__(self, *args, **kwargs):
                self._writer = None

            async def connect(self, profile_name=None, engage_equipment=True):
                seen.append((profile_name, engage_equipment))
                if isinstance(state, Exception):
                    raise state

            async def get_app_state(self):
                return state

        monkeypatch.setattr(hc, "Phd2Client", FakePhd2)
        monkeypatch.setattr(hc.hardware_connectivity, "_load_hardware_config",
                            lambda: {"PHD2_config": {"host": "h", "port": 1, "settle": {}}})
        return seen

    @pytest.mark.parametrize("state", ["Guiding", "Looping", "Calibrating", "LostLock", "Paused"])
    def test_refused_while_phd2_uses_the_camera(self, bench, monkeypatch, capsys, state):
        self._phd2(bench, monkeypatch, state)
        assert bench.check([90], []) == hc.FAILED
        assert state in capsys.readouterr().out
        assert bench.connects == 0

    @pytest.mark.parametrize("state", ["Stopped", "Selected"])
    def test_free_phd2_is_only_read(self, bench, monkeypatch, state):
        seen = self._phd2(bench, monkeypatch, state)
        assert bench.check([90], ["o"]) == hc.OK
        assert seen == [(None, False)]

    def test_phd2_not_running(self, bench, monkeypatch, capsys):
        self._phd2(bench, monkeypatch, ConnectionRefusedError())
        assert bench.check([90], ["o"]) == hc.OK
        assert "PHD2 does not answer" in capsys.readouterr().out


class TestMount:

    def test_parked_mount_is_unparked_when_confirmed(self, bench):
        bench.mount.parked = True
        bench.check([90], ["y", "o"])
        assert "unpark" in bench.mount.calls

    def test_parked_mount_left_parked_otherwise(self, bench):
        bench.mount.parked = True
        bench.check([90], ["n"])
        assert "unpark" not in bench.mount.calls and bench.mount.slews == []

    def test_failed_slew_lets_the_observer_choose(self, bench, capsys):
        bench.mount.fail = True
        bench.check([90], ["o", "p"])
        out = capsys.readouterr().out
        assert "mount refused" in out and "No image here" in out
        assert not bench.output.exists()

    def test_retry_after_a_failed_slew_points_again(self, bench):
        bench.mount.fail = True

        def recover(prompt, replies=iter(["y", "i", "o"])):
            reply = next(replies)
            if reply == "i":
                bench.mount.fail = False
            return reply
        bench.monkeypatch.setattr("builtins.input", recover)

        assert hc.check_horizon([90]) == hc.OK
        assert len(bench.mount.slews) == 1 and 90 in bench.written()

    def test_only_what_the_tool_connected_is_disconnected(self, bench):
        bench.check([90], ["o"])
        assert bench.mount.calls == ["disconnect"]

    def test_devices_connected_by_another_client_stay_connected(self, bench):
        bench.connected_here = set()
        bench.check([90], ["o"])
        assert bench.mount.calls == []


class TestInterruptions:

    def _interrupt_second_slew(self, bench):
        def reply(prompt, replies=iter(["y", "o"])):
            answer = next(replies)
            if answer == "o":
                bench.mount.interrupt = True
            return answer
        bench.monkeypatch.setattr("builtins.input", reply)

    def test_ctrl_c_during_a_slew_stops_the_mount_and_keeps_the_answers(self, bench, capsys):
        self._interrupt_second_slew(bench)

        assert hc.check_horizon([90, 100]) == hc.STUCK
        assert bench.mount.calls == ["abort"]
        assert list(bench.written()) == [90, 180, 270, 350]
        assert "Stop sent to the mount" in capsys.readouterr().out

    def test_a_stop_that_cannot_be_sent_is_said_loudly(self, bench, capsys):
        bench.mount.abort_error = "no link"
        self._interrupt_second_slew(bench)

        assert hc.check_horizon([90, 100]) == hc.STUCK
        assert "COULD NOT BE SENT" in capsys.readouterr().out

    def test_ctrl_c_at_the_prompt(self, bench):
        assert bench.check([90, 100], ["o", KeyboardInterrupt()]) == hc.FAILED
        assert 90 in bench.written()
        assert bench.mount.calls == ["disconnect"]

    def test_silent_camera(self, bench, monkeypatch, capsys):
        monkeypatch.setattr(hc, "EXPOSURE_MARGIN_SECONDS", 0.1)
        bench.camera.silent = True
        started = time.monotonic()

        assert bench.check([90], [], exposure=0.1, solve=False) == hc.STUCK
        assert time.monotonic() - started < 5
        assert "does not answer" in capsys.readouterr().out


class TestFile:

    def test_same_day_run_starts_from_the_file_of_the_day(self, bench, capsys):
        bench.check([90], ["+", "o"])
        bench.check([270], ["y", "o"])

        assert bench.written()[90] == pytest.approx(22, abs=0.1)
        assert "Starting from: Horizon_2026-12-01.txt" in capsys.readouterr().out

    @pytest.mark.parametrize("current, present, created, latest", [
        ("H.txt", [], "H_2026-12-01.txt", None),
        ("H_2026-09-21.txt", [], "H_2026-12-01.txt", None),
        ("H.txt", ["H_2026-12-01.txt"], "H_2026-12-01_2.txt", "H_2026-12-01.txt"),
        ("H.txt", ["H_2026-12-01.txt", "H_2026-12-01_2.txt"], "H_2026-12-01_3.txt", "H_2026-12-01_2.txt"),
        # today's file became the configured one: it is the reference, never written to
        ("H_2026-12-01.txt", ["H_2026-12-01.txt"], "H_2026-12-01_2.txt", None),
        ("H_2026-12-01_2.txt", ["H_2026-12-01.txt", "H_2026-12-01_2.txt"], "H_2026-12-01_3.txt", None),
        ("H_2026-12-01.txt", ["H_2026-12-01.txt", "H_2026-12-01_2.txt"],
         "H_2026-12-01_3.txt", "H_2026-12-01_2.txt"),
    ])
    def test_files_of_the_day(self, bench, tmp_path, current, present, created, latest):
        for name in present:
            (tmp_path / name).touch()
        assert hc.day_files("2026-12-01", tmp_path / current) == (
            tmp_path / created, tmp_path / latest if latest else None)

    def test_simulated_equipment_is_marked_everywhere(self, bench, monkeypatch, capsys):
        monkeypatch.setattr(hc, "SIMULATED_EQUIPMENT", True)

        bench.check([90], ["o"])

        written = bench.tmp_path / "Horizon_simulated_2026-12-01.txt"
        assert "SIMULATED EQUIPMENT" in written.read_text() and 90 in dict(load_horizon(written))
        assert not bench.output.exists()
        assert [d.name for d in (bench.tmp_path / "data" / "horizon").iterdir()] == ["check_simulated_2026-12-01"]
        assert "To use it" not in capsys.readouterr().out

    def test_a_simulated_file_of_the_day_is_not_a_real_starting_point(self, bench, monkeypatch):
        monkeypatch.setattr(hc, "SIMULATED_EQUIPMENT", True)
        bench.check([90], ["+20", "o"])
        monkeypatch.setattr(hc, "SIMULATED_EQUIPMENT", False)

        bench.check([270], ["y", "o"])

        assert bench.written()[90] == 20

    def test_new_starts_blank_in_its_own_file(self, bench, capsys):
        bench.check([90], ["+", "o"])
        before = bench.output.read_text()
        bench.check([100], ["+5", "o"], new=True)

        assert bench.output.read_text() == before and bench.horizon.read_text() == PROFILE
        written = dict(load_horizon(bench.tmp_path / "Horizon_2026-12-01_2.txt"))
        assert sorted(written) == list(range(0, 360, 10))
        assert written.pop(100) == pytest.approx(15, abs=0.1)
        assert set(written.values()) == {10}
        assert "a blank profile" in capsys.readouterr().out

    def test_run_after_new_goes_on_with_the_new_file(self, bench):
        bench.check([90], ["o"])
        bench.check([100], ["+5", "o"], new=True)
        bench.check([110], ["o"])

        written = dict(load_horizon(bench.tmp_path / "Horizon_2026-12-01_2.txt"))
        assert written[100] == pytest.approx(15, abs=0.1)
        assert not (bench.tmp_path / "Horizon_2026-12-01_3.txt").exists()

    def test_new_ignores_a_bad_horizon_file(self, bench):
        bench.horizon.write_text("foo\nbar\n")
        assert bench.check([90], ["o"], new=True) == hc.OK

    def test_new_without_azimuth_goes_round(self, bench, capsys):
        bench.answers = ["n"]
        hc.check_horizon([], new=True)
        assert "38 pointings" in capsys.readouterr().out   # 36 points, north and south on both sides

    def test_no_horizon_file_yet(self, bench, monkeypatch):
        monkeypatch.setattr(hc, "HORIZON_FILE", None)

        assert bench.check([90, 100], ["o", "o"]) == hc.OK

        written = load_horizon(bench.tmp_path / "data" / "horizon" / "horizon_2026-12-01.txt")
        assert [azimuth for azimuth, _ in written] == list(range(0, 360, 10))
        assert [altitude for _, altitude in written] == pytest.approx([10] * 36, abs=0.1)

    def test_log_goes_to_the_check_directory_and_the_logger_is_restored(self, bench):
        import logging
        logger = logging.getLogger("spectro")
        before = (list(logger.handlers), logger.propagate)
        bench.mount.fail = True

        bench.check([90], ["p"])

        assert (logger.handlers, logger.propagate) == before
        log_file = bench.tmp_path / "data" / "horizon" / "check_2026-12-01" / "horizon_check.log"
        assert "mount refused" in log_file.read_text()
