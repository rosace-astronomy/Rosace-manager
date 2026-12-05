"""Unit tests for astro_math.py (altitude calculation with no IERS dependency)."""

import math

from datetime import datetime, timedelta, timezone

import pytest

from rosace.astro_math import (
    altitude_deg,
    apply_proper_motion,
    angular_separation_deg,
    moon_equatorial_deg,
    moon_illuminated_fraction,
    moon_state,
    sun_equatorial_deg,
    azimuth_deg,
    equatorial_from_horizontal_deg,
    hour_angle_deg,
    julian_date,
    local_sidereal_time_deg,
)


class TestJulianDate:

    def test_j2000_epoch(self):
        # Standard reference: 2000-01-01T12:00:00 UTC == JD 2451545.0 exactly.
        assert julian_date(datetime(2000, 1, 1, 12, 0, 0, tzinfo=timezone.utc)) == pytest.approx(2451545.0)


class TestAltitudeDeg:

    def test_north_celestial_pole_equals_latitude_exactly(self):
        # Dec=90 -> the north celestial pole's altitude exactly equals the
        # site's latitude, regardless of RA/time (geocentric formula, no oblateness modeled).
        at = datetime(2026, 8, 16, 21, 0, 0, tzinfo=timezone.utc)
        for ra in (0.0, 123.4, 350.0):
            alt = altitude_deg(ra_deg=ra, dec_deg=90.0, latitude_deg=45.0, longitude_deg=5.0, at=at)
            assert alt == pytest.approx(45.0, abs=1e-9)

    def test_matches_known_reference_values(self):
        # Reference values obtained by comparison with astropy.coordinates.AltAz
        # (site 45N/5E/950m) during implementation -- 0.3° tolerance is well
        # within what MIN_TARGET_ALTITUDE_DEG (10°) needs.
        cases = [
            (10.0, 20.0, datetime(2026, 8, 16, 16, 3, 10, tzinfo=timezone.utc), -22.22),
            (279.23, 38.78, datetime(2026, 8, 16, 22, 30, 0, tzinfo=timezone.utc), 68.12),
            (88.79, 7.41, datetime(2026, 1, 15, 3, 0, 0, tzinfo=timezone.utc), 15.52),
            (201.3, -11.16, datetime(2026, 8, 16, 2, 0, 0, tzinfo=timezone.utc), -51.33),
        ]
        for ra, dec, at, expected in cases:
            alt = altitude_deg(ra_deg=ra, dec_deg=dec, latitude_deg=45.0, longitude_deg=5.0, at=at)
            assert alt == pytest.approx(expected, abs=0.3)

    def test_defaults_to_now_when_at_omitted(self):
        # Must not raise -- just check that calling without `at` works.
        alt = altitude_deg(ra_deg=10.0, dec_deg=20.0, latitude_deg=45.0, longitude_deg=5.0)
        assert -90.0 <= alt <= 90.0


class TestHourAngleDeg:

    AT = datetime(2026, 8, 16, 21, 0, 0, tzinfo=timezone.utc)
    LONGITUDE = 5.0

    def test_ra_equal_to_lst_is_on_the_meridian(self):
        lst_deg = local_sidereal_time_deg(self.LONGITUDE, self.AT)
        assert hour_angle_deg(lst_deg, self.LONGITUDE, at=self.AT) == pytest.approx(0.0, abs=1e-9)

    def test_ra_below_lst_is_after_the_meridian_and_positive(self):
        # An object whose RA is 1.5 deg less than the LST crossed the meridian
        # 1.5 deg of hour angle ago (the V923 Aql case of 2026-09-14: +0.2 .. +1.5).
        lst_deg = local_sidereal_time_deg(self.LONGITUDE, self.AT)
        assert hour_angle_deg(lst_deg - 1.5, self.LONGITUDE, at=self.AT) == pytest.approx(1.5, abs=1e-9)

    def test_ra_above_lst_is_before_the_meridian_and_negative(self):
        lst_deg = local_sidereal_time_deg(self.LONGITUDE, self.AT)
        assert hour_angle_deg(lst_deg + 2.0, self.LONGITUDE, at=self.AT) == pytest.approx(-2.0, abs=1e-9)

    def test_result_wraps_into_minus_180_to_plus_180(self):
        for ra in (0.0, 45.0, 90.0, 179.9, 180.0, 270.0, 359.9):
            ha = hour_angle_deg(ra, self.LONGITUDE, at=self.AT)
            assert -180.0 <= ha < 180.0

    def test_wraps_across_the_ra_zero_boundary(self):
        # LST just past 0 with RA just below 360 is a small negative angle
        # difference on the circle, not ~ +360: 2 deg after the meridian.
        # Build it from a known LST rather than a fixed date.
        lst_deg = local_sidereal_time_deg(self.LONGITUDE, self.AT)
        ra = (lst_deg - 2.0) % 360.0
        assert hour_angle_deg(ra, self.LONGITUDE, at=self.AT) == pytest.approx(2.0, abs=1e-9)

    def test_on_the_meridian_south_of_zenith_matches_azimuth_180(self):
        # equatorial_from_horizontal_deg() at az=180 puts the object on the
        # meridian: hour angle 0.
        ra, _dec = equatorial_from_horizontal_deg(65.0, 180.0, 45.0, self.LONGITUDE, at=self.AT)
        assert hour_angle_deg(ra, self.LONGITUDE, at=self.AT) == pytest.approx(0.0, abs=1e-9)

    def test_advances_fifteen_degrees_per_sidereal_hour_whatever_the_declination(self):
        # The point of measuring in hour angle: no dependence on declination
        # at all (the function doesn't even take one). One hour later, the
        # same RA has moved ~15.04 deg (sidereal rate) towards the west.
        later = datetime(2026, 8, 16, 22, 0, 0, tzinfo=timezone.utc)
        before = hour_angle_deg(100.0, self.LONGITUDE, at=self.AT)
        after = hour_angle_deg(100.0, self.LONGITUDE, at=later)
        assert (after - before) % 360.0 == pytest.approx(15.0411, abs=1e-3)

    def test_defaults_to_now_when_at_omitted(self):
        ha = hour_angle_deg(120.0, 5.0)
        assert -180.0 <= ha < 180.0


class TestAzimuthDeg:

    AT = datetime(2026, 8, 16, 21, 0, 0, tzinfo=timezone.utc)
    LATITUDE, LONGITUDE = 45.0, 5.0

    def test_meridian_transit_south_of_zenith_is_due_south(self):
        # Hour angle 0 (RA == LST) with dec < latitude: transits south of zenith.
        lst_deg = local_sidereal_time_deg(self.LONGITUDE, self.AT)
        az = azimuth_deg(lst_deg, 20.0, self.LATITUDE, self.LONGITUDE, at=self.AT)
        assert az == pytest.approx(180.0, abs=1e-9)

    def test_meridian_transit_north_of_zenith_is_due_north(self):
        # Hour angle 0 with dec > latitude: transits north of zenith.
        lst_deg = local_sidereal_time_deg(self.LONGITUDE, self.AT)
        az = azimuth_deg(lst_deg, 70.0, self.LATITUDE, self.LONGITUDE, at=self.AT)
        assert az == pytest.approx(0.0, abs=1e-9) or az == pytest.approx(360.0, abs=1e-9)

    def test_object_east_of_meridian_has_azimuth_below_180(self):
        # Rising objects (hour angle < 0, i.e. RA > LST) are in the east: 0 < az < 180.
        lst_deg = local_sidereal_time_deg(self.LONGITUDE, self.AT)
        az = azimuth_deg(lst_deg + 40.0, 10.0, self.LATITUDE, self.LONGITUDE, at=self.AT)
        assert 0.0 < az < 180.0

    def test_object_west_of_meridian_has_azimuth_above_180(self):
        lst_deg = local_sidereal_time_deg(self.LONGITUDE, self.AT)
        az = azimuth_deg(lst_deg - 40.0, 10.0, self.LATITUDE, self.LONGITUDE, at=self.AT)
        assert 180.0 < az < 360.0

    def test_round_trips_through_equatorial_from_horizontal_deg(self):
        # equatorial_from_horizontal_deg() and azimuth_deg() solve the same
        # spherical triangle in opposite directions: an (alt, az) sent through
        # the first and back through the second must reproduce the same az.
        for alt, az in [(65.0, 5.0), (65.0, 90.0), (30.0, 180.0), (30.0, 270.0), (12.0, 350.0), (80.0, 170.0)]:
            ra, dec = equatorial_from_horizontal_deg(alt, az, self.LATITUDE, self.LONGITUDE, at=self.AT)
            recovered = azimuth_deg(ra, dec, self.LATITUDE, self.LONGITUDE, at=self.AT)
            assert recovered == pytest.approx(az, abs=1e-6)

    def test_result_is_within_360_degrees_range(self):
        for ra in (0.0, 90.0, 180.0, 270.0):
            az = azimuth_deg(ra, 30.0, self.LATITUDE, self.LONGITUDE, at=self.AT)
            assert 0.0 <= az < 360.0

    def test_defaults_to_now_when_at_omitted(self):
        az = azimuth_deg(120.0, 30.0, 45.0, 5.0)
        assert 0.0 <= az < 360.0


class TestEquatorialFromHorizontalDeg:

    def test_round_trips_through_altitude_deg(self):
        # For any (alt, az) this produces an (ra, dec) that, fed back through
        # altitude_deg(), must reproduce the same altitude -- the two functions
        # share the same underlying spherical triangle, just solved for
        # different unknowns.
        at = datetime(2026, 8, 16, 21, 0, 0, tzinfo=timezone.utc)
        latitude, longitude = 45.0, 5.0
        for alt, az in [(65.0, 5.0), (65.0, 90.0), (65.0, 175.0), (30.0, 45.0), (80.0, 170.0)]:
            ra, dec = equatorial_from_horizontal_deg(alt, az, latitude, longitude, at=at)
            recovered_alt = altitude_deg(ra_deg=ra, dec_deg=dec, latitude_deg=latitude, longitude_deg=longitude, at=at)
            assert recovered_alt == pytest.approx(alt, abs=1e-6)

    def test_due_south_meridian_crossing(self):
        # Az=180 (due south): hour angle is exactly 0 (meridian transit), so
        # RA == LST exactly, and the standard meridian-transit identity
        # dec = alt + lat - 90 holds (northern-hemisphere observer, object
        # transiting south of zenith).
        at = datetime(2026, 8, 16, 21, 0, 0, tzinfo=timezone.utc)
        latitude, longitude, alt = 45.0, 5.0, 65.0
        lst_deg = local_sidereal_time_deg(longitude, at)

        ra, dec = equatorial_from_horizontal_deg(alt, 180.0, latitude, longitude, at=at)

        assert ra == pytest.approx(lst_deg, abs=1e-9)
        assert dec == pytest.approx(alt + latitude - 90.0, abs=1e-9)

    def test_east_west_mirror_symmetry(self):
        # Azimuths symmetric about the meridian (az and 360-az) at the same
        # altitude are mirror images through the meridian plane: same
        # declination, and their hour angles are negatives of each other
        # (so their RAs average out to LST).
        at = datetime(2026, 8, 16, 21, 0, 0, tzinfo=timezone.utc)
        latitude, longitude, alt = 45.0, 5.0, 65.0
        lst_deg = local_sidereal_time_deg(longitude, at)

        ra_east, dec_east = equatorial_from_horizontal_deg(alt, 60.0, latitude, longitude, at=at)
        ra_west, dec_west = equatorial_from_horizontal_deg(alt, 300.0, latitude, longitude, at=at)

        assert dec_east == pytest.approx(dec_west, abs=1e-9)
        assert ((ra_east + ra_west) / 2.0) % 360.0 == pytest.approx(lst_deg, abs=1e-9)

    def test_defaults_to_now_when_at_omitted(self):
        ra, dec = equatorial_from_horizontal_deg(65.0, 90.0, 45.0, 5.0)
        assert 0.0 <= ra < 360.0
        assert -90.0 <= dec <= 90.0


class TestLocalSiderealTimeDeg:

    def test_object_at_lst_and_site_latitude_is_at_zenith(self):
        # Zero hour angle (RA == LST) and Dec == site latitude -> the object
        # is exactly at zenith (altitude 90°), an invariant independent of
        # any external GMST reference value.
        at = datetime(2026, 8, 16, 21, 0, 0, tzinfo=timezone.utc)
        longitude, latitude = 5.0, 45.0
        lst_deg = local_sidereal_time_deg(longitude, at)
        alt = altitude_deg(ra_deg=lst_deg, dec_deg=latitude, latitude_deg=latitude, longitude_deg=longitude, at=at)
        assert alt == pytest.approx(90.0, abs=1e-9)

    def test_result_is_within_360_degrees_range(self):
        assert 0.0 <= local_sidereal_time_deg(5.0) < 360.0

    def test_defaults_to_now_when_at_omitted(self):
        lst_deg = local_sidereal_time_deg(5.0)
        assert 0.0 <= lst_deg < 360.0


class TestSunAndMoon:
    """Against AstroPy's geocentric positions (its built-in ephemeris, no
    download), on dates spread over a year."""

    DATES = [datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=37 * i, hours=5 * i) for i in range(10)]

    @pytest.mark.parametrize("at", DATES)
    def test_positions_and_phase_match_astropy(self, at):
        import warnings
        from astropy.coordinates import get_body, get_sun
        from astropy.time import Time
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            t = Time(at)
            moon, sun = get_body("moon", t), get_sun(t)
            elongation = moon.separation(sun).deg
            moon_ra, moon_dec, sun_ra, sun_dec = moon.ra.deg, moon.dec.deg, sun.ra.deg, sun.dec.deg

        assert angular_separation_deg(*moon_equatorial_deg(at), moon_ra, moon_dec) < 0.1
        assert angular_separation_deg(*sun_equatorial_deg(at), sun_ra, sun_dec) < 0.05
        import math
        assert moon_illuminated_fraction(at) == pytest.approx((1 - math.cos(math.radians(elongation))) / 2,
                                                              abs=0.005)

    def test_full_and_new_moon(self):
        assert moon_illuminated_fraction(datetime(2026, 1, 3, 10, 3, tzinfo=timezone.utc)) > 0.99
        assert moon_illuminated_fraction(datetime(2026, 1, 18, 19, 52, tzinfo=timezone.utc)) < 0.01

    def test_angular_separation(self):
        assert angular_separation_deg(0, 0, 90, 0) == pytest.approx(90)
        assert angular_separation_deg(10, 89, 190, 89) == pytest.approx(2)
        assert angular_separation_deg(45, 30, 45, 30) == 0
        assert angular_separation_deg(0, -90, 123, 90) == pytest.approx(180)

    def test_moon_state(self):
        at = datetime(2026, 1, 3, 23, 0, tzinfo=timezone.utc)
        moon_ra, moon_dec = moon_equatorial_deg(at)
        state = moon_state(moon_ra + 10, moon_dec, 45.0, 6.0, at)
        assert state.distance_deg == pytest.approx(10 * math.cos(math.radians(moon_dec)), abs=0.1)
        assert state.illumination > 0.95
        assert state.altitude_deg == pytest.approx(altitude_deg(moon_ra, moon_dec, 45.0, 6.0, at))


class TestApplyProperMotion:
    """Linear proper motion from epoch J2000.0, checked against astropy's
    rigorous apply_space_motion() (no distance: pure proper motion)."""

    @staticmethod
    def _astropy(ra, dec, pmra, pmdec, at):
        import warnings
        import astropy.units as u
        from astropy.coordinates import SkyCoord
        from astropy.time import Time
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            moved = SkyCoord(ra=ra * u.deg, dec=dec * u.deg, pm_ra_cosdec=pmra * u.mas / u.yr,
                             pm_dec=pmdec * u.mas / u.yr, obstime=Time("J2000")).apply_space_motion(new_obstime=Time(at))
        return moved

    @pytest.mark.parametrize("name, ra, dec, pmra, pmdec", [
        ("Vega", 279.23473479, 38.78368896, 200.94, 286.23),
        ("Polaris", 37.95456067, 89.26410897, 44.48, -11.85),
        ("HD 42818", 93.21456, 56.85544, 47.0, -111.0),
    ])
    def test_matches_astropy_within_10_mas(self, name, ra, dec, pmra, pmdec):
        from astropy.coordinates import SkyCoord
        at = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)
        new_ra, new_dec = apply_proper_motion(ra, dec, pmra, pmdec, at)
        expected = self._astropy(ra, dec, pmra, pmdec, at)
        assert SkyCoord(new_ra, new_dec, unit="deg").separation(SkyCoord(expected.ra, expected.dec)).arcsec < 0.01

    def test_vega_moved_about_9_arcsec_by_2026(self):
        from astropy.coordinates import SkyCoord
        ra, dec = 279.23473479, 38.78368896
        new_ra, new_dec = apply_proper_motion(ra, dec, 200.94, 286.23, datetime(2026, 12, 5, tzinfo=timezone.utc))
        assert SkyCoord(ra, dec, unit="deg").separation(SkyCoord(new_ra, new_dec, unit="deg")).arcsec == pytest.approx(9.4, abs=0.1)
        assert new_dec > dec and new_ra > ra

    def test_unknown_proper_motion_leaves_the_position(self):
        at = datetime(2026, 12, 5, tzinfo=timezone.utc)
        assert apply_proper_motion(10.0, 20.0, None, None, at) == (10.0, 20.0)

    def test_at_j2000_nothing_moves(self):
        at = datetime(2000, 1, 1, 12, 0, tzinfo=timezone.utc)
        assert apply_proper_motion(10.0, 20.0, 500.0, -300.0, at) == pytest.approx((10.0, 20.0))

    def test_ra_stays_in_range(self):
        new_ra, _ = apply_proper_motion(359.99999, 0.0, 10000.0, 0.0, datetime(2026, 1, 1, tzinfo=timezone.utc))
        assert 0 <= new_ra < 360
