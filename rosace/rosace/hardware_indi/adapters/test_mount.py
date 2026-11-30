from unittest.mock import MagicMock

import pytest
from astropy.coordinates import SkyCoord

from rosace.hardware.errors import DeviceCommandError
from rosace.hardware_indi.adapters.mount import MountAdapter


class TestMountAdapter:
    async def test_connect_calls_indi_mount(self):
        indi_mount = MagicMock()
        adapter = MountAdapter(indi_mount)

        await adapter.connect()

        indi_mount.connect.assert_called_once()

    async def test_disconnect_calls_indi_mount(self):
        indi_mount = MagicMock()
        adapter = MountAdapter(indi_mount)

        await adapter.disconnect()

        indi_mount.disconnect.assert_called_once()

    async def test_slew_to_calls_indi_mount_with_correct_coord(self):
        indi_mount = MagicMock()
        adapter = MountAdapter(indi_mount)

        await adapter.slew_to(ra=279.23, dec=38.78)

        indi_mount.slew_to_coord_and_track.assert_called_once()
        coord = indi_mount.slew_to_coord_and_track.call_args[0][0]
        assert isinstance(coord, SkyCoord)
        assert coord.ra.deg == pytest.approx(279.23)
        assert coord.dec.deg == pytest.approx(38.78)

    async def test_slew_to_wraps_underlying_error(self):
        indi_mount = MagicMock()
        indi_mount.slew_to_coord_and_track.side_effect = RuntimeError("indi boom")
        adapter = MountAdapter(indi_mount)

        with pytest.raises(DeviceCommandError, match="indi boom"):
            await adapter.slew_to(ra=0.0, dec=0.0)

    async def test_get_position_returns_ra_dec_from_indi_mount(self):
        indi_mount = MagicMock()
        indi_mount.get_current_coordinates.return_value = SkyCoord(ra=279.23, dec=38.78, unit="deg", frame="icrs")
        adapter = MountAdapter(indi_mount)

        ra, dec = await adapter.get_position()

        indi_mount.get_current_coordinates.assert_called_once()
        assert ra == pytest.approx(279.23)
        assert dec == pytest.approx(38.78)

    async def test_get_position_wraps_underlying_error(self):
        indi_mount = MagicMock()
        indi_mount.get_current_coordinates.side_effect = RuntimeError("indi boom")
        adapter = MountAdapter(indi_mount)

        with pytest.raises(DeviceCommandError, match="indi boom"):
            await adapter.get_position()

    async def test_park_calls_indi_mount(self):
        indi_mount = MagicMock()
        adapter = MountAdapter(indi_mount)

        await adapter.park()

        indi_mount.park.assert_called_once()

    async def test_park_wraps_underlying_error(self):
        indi_mount = MagicMock()
        indi_mount.park.side_effect = RuntimeError("indi boom")
        adapter = MountAdapter(indi_mount)

        with pytest.raises(DeviceCommandError, match="indi boom"):
            await adapter.park()

    async def test_unpark_calls_indi_mount(self):
        indi_mount = MagicMock()
        adapter = MountAdapter(indi_mount)

        await adapter.unpark()

        indi_mount.unpark.assert_called_once()

    async def test_unpark_wraps_underlying_error(self):
        indi_mount = MagicMock()
        indi_mount.unpark.side_effect = RuntimeError("indi boom")
        adapter = MountAdapter(indi_mount)

        with pytest.raises(DeviceCommandError, match="indi boom"):
            await adapter.unpark()

    async def test_sync_to_coordinates_calls_indi_mount_with_correct_coord(self):
        indi_mount = MagicMock()
        adapter = MountAdapter(indi_mount)

        await adapter.sync_to_coordinates(ra=279.23, dec=38.78)

        indi_mount.sync_to_coord.assert_called_once()
        coord = indi_mount.sync_to_coord.call_args[0][0]
        assert isinstance(coord, SkyCoord)
        assert coord.ra.deg == pytest.approx(279.23)
        assert coord.dec.deg == pytest.approx(38.78)

    async def test_sync_to_coordinates_wraps_underlying_error(self):
        indi_mount = MagicMock()
        indi_mount.sync_to_coord.side_effect = RuntimeError("indi boom")
        adapter = MountAdapter(indi_mount)

        with pytest.raises(DeviceCommandError, match="indi boom"):
            await adapter.sync_to_coordinates(ra=0.0, dec=0.0)

    async def test_get_pier_side_east(self):
        indi_mount = MagicMock()
        indi_mount.get_pier_side.return_value = {"PIER_EAST": True, "PIER_WEST": False}
        adapter = MountAdapter(indi_mount)

        assert await adapter.get_pier_side() == "east"

    async def test_get_pier_side_west(self):
        indi_mount = MagicMock()
        indi_mount.get_pier_side.return_value = {"PIER_EAST": False, "PIER_WEST": True}
        adapter = MountAdapter(indi_mount)

        assert await adapter.get_pier_side() == "west"

    async def test_get_pier_side_none_when_no_switch_on(self):
        indi_mount = MagicMock()
        indi_mount.get_pier_side.return_value = {"PIER_EAST": False, "PIER_WEST": False}
        adapter = MountAdapter(indi_mount)

        assert await adapter.get_pier_side() is None

    async def test_get_pier_side_wraps_underlying_error(self):
        indi_mount = MagicMock()
        indi_mount.get_pier_side.side_effect = RuntimeError("indi boom")
        adapter = MountAdapter(indi_mount)

        with pytest.raises(DeviceCommandError, match="indi boom"):
            await adapter.get_pier_side()

    async def test_get_home_position_returns_ra_dec_from_indi_mount(self):
        indi_mount = MagicMock()
        indi_mount.get_home_position_icrs.return_value = SkyCoord(ra=100.0, dec=45.0, unit="deg", frame="icrs")
        adapter = MountAdapter(indi_mount)

        ra, dec = await adapter.get_home_position(longitude_deg=5.855)

        indi_mount.get_home_position_icrs.assert_called_once_with(5.855)
        assert ra == pytest.approx(100.0)
        assert dec == pytest.approx(45.0)

    async def test_get_home_position_wraps_underlying_error(self):
        indi_mount = MagicMock()
        indi_mount.get_home_position_icrs.side_effect = RuntimeError("indi boom")
        adapter = MountAdapter(indi_mount)

        with pytest.raises(DeviceCommandError, match="indi boom"):
            await adapter.get_home_position(longitude_deg=5.855)


class TestParkedAndAbort:
    @pytest.mark.parametrize("parked", [True, False])
    async def test_is_parked(self, parked):
        indi_mount = MagicMock()
        indi_mount.is_parked = parked

        assert await MountAdapter(indi_mount).is_parked() is parked

    async def test_is_parked_wraps_underlying_error(self):
        class Broken:
            @property
            def is_parked(self):
                raise RuntimeError("indi boom")

        with pytest.raises(DeviceCommandError, match="indi boom"):
            await MountAdapter(Broken()).is_parked()

    async def test_abort(self):
        indi_mount = MagicMock()

        await MountAdapter(indi_mount).abort()

        indi_mount.abort_motion.assert_called_once()

    async def test_abort_wraps_underlying_error(self):
        indi_mount = MagicMock()
        indi_mount.abort_motion.side_effect = RuntimeError("indi boom")

        with pytest.raises(DeviceCommandError, match="indi boom"):
            await MountAdapter(indi_mount).abort()
