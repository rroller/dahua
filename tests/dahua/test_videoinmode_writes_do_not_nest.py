"""A VideoInMode write goes back in the scope it was read in (#1275).

Both writers read the host-wide table, then sent that list with `channel`, which
is how one channel's value is written. A DH-IPC-HFW5849T1-ASE-LED filed the list
inside the channel, ended up reporting `VideoInMode[0][0][0].Mode` and stopped
applying profile changes until it was rebooted. The readback looked through the
wrappers, so every one of those writes was reported as a success.

The device here is a model of that reading of `channel`, not a recording of the
camera. The RPC2 client is the real one, so the params are those that are sent.
"""

from copy import deepcopy
from datetime import time

import pytest

from custom_components.dahua.client import _HOST_VIDEO_IN_MODE_LOCKS, DahuaClient
from custom_components.dahua.profile import profile_management_table_with_option
from custom_components.dahua.rpc2 import DahuaRpc2Client


@pytest.fixture(autouse=True)
def clear_video_in_mode_locks():
    _HOST_VIDEO_IN_MODE_LOCKS.clear()
    yield
    _HOST_VIDEO_IN_MODE_LOCKS.clear()


def _row(mode=0, config=(1,), interval="1 06:25:00-17:47:00"):
    return {"Mode": mode, "Config": list(config), "TimeSection": [[interval]]}


class _Device:
    """Holds VideoInMode; a `setConfig` naming a channel replaces that row."""

    def __init__(self, table):
        self.table = table
        self.sent = []

    async def request(self, method, params=None, **kwargs):
        if method == "configManager.getConfig":
            assert params == {"name": "VideoInMode"}
            return {"result": True, "params": {"table": deepcopy(self.table)}}
        assert method == "configManager.setConfig"
        self.sent.append(deepcopy(params))
        if "channel" in params:
            self.table[params["channel"]] = deepcopy(params["table"])
        else:
            self.table = deepcopy(params["table"])
        return {"result": True}


def _client(device):
    rpc = DahuaRpc2Client("u", "p", "nesting-camera", 80, 554, object())
    rpc.request = device.request
    client = DahuaClient("u", "p", "nesting-camera", 80, 554, object())

    async def call(operation):
        return await operation(rpc)

    client._rpc2_shared_call = call
    return client


async def test_day_then_night_leaves_the_table_flat():
    device = _Device([_row()])
    client = _client(device)

    await client.async_set_profile_management(0, "full_time_day")
    assert device.table == [_row(config=(0,))]
    await client.async_set_profile_management(0, "full_time_night")

    assert device.sent == [
        {"name": "VideoInMode", "table": [_row(config=(0,))], "options": []},
        {"name": "VideoInMode", "table": [_row(config=(1,))], "options": []},
    ]
    assert device.table == [_row(config=(1,))]


async def test_setting_the_day_start_leaves_the_table_flat():
    device = _Device([_row(mode=1, config=(0, 1))])

    await _client(device).async_set_profile_schedule_times(0, day_start=time(7, 15))

    wanted = [_row(mode=1, config=(0, 1), interval="1 07:15:00-17:47:00")]
    assert device.sent == [{"name": "VideoInMode", "table": wanted, "options": []}]
    assert device.table == wanted


async def test_a_second_channel_is_written_without_disturbing_the_first():
    device = _Device([_row(), _row()])

    await _client(device).async_set_profile_management(1, "full_time_day")

    wanted = [_row(), _row(config=(0,))]
    assert device.sent == [{"name": "VideoInMode", "table": wanted, "options": []}]
    assert device.table == wanted


async def test_a_row_that_was_already_nested_keeps_its_depth():
    """Not repaired: nobody has shown every wrapper is damage. Only the field moves."""
    device = _Device([[[_row()]], [[_row()]]])

    await _client(device).async_set_profile_management(0, "full_time_day")

    assert device.table == [[[_row(config=(0,))]], [[_row()]]]
    assert device.sent[0]["table"] == device.table
    assert "channel" not in device.sent[0]


async def test_a_write_to_another_channel_leaves_a_nested_row_as_it_was():
    device = _Device([[[_row()]], _row()])

    await _client(device).async_set_profile_management(1, "full_time_day")

    assert device.table == [[[_row()]], _row(config=(0,))]


class _WrappedDevice(_Device):
    """Reports every row inside one list, whatever was written."""

    async def request(self, method, params=None, **kwargs):
        response = await super().request(method, params, **kwargs)
        if method == "configManager.setConfig":
            self.table = [
                [row[0] if isinstance(row, list) else row] for row in params["table"]
            ]
        return response


async def test_a_camera_that_reports_its_rows_wrapped_is_not_failed():
    device = _WrappedDevice([[_row()]])

    assert (
        await _client(device).async_set_profile_management(0, "full_time_day")
        == "full_time_day"
    )


class _NestingDevice(_Device):
    """Files the table under the channel however the write was addressed."""

    async def request(self, method, params=None, **kwargs):
        response = await super().request(method, params, **kwargs)
        if method == "configManager.setConfig":
            self.table = [deepcopy(params["table"])]
        return response


async def test_a_management_write_that_comes_back_nested_is_not_success():
    client = _client(_NestingDevice([_row()]))

    with pytest.raises(ConnectionError, match="nested"):
        await client.async_set_profile_management(0, "full_time_day")


async def test_a_schedule_write_that_comes_back_nested_is_not_success():
    client = _client(_NestingDevice([_row(mode=1, config=(0, 1))]))

    with pytest.raises(RuntimeError, match="nested"):
        await client.async_set_profile_schedule_times(0, day_start=time(7, 15))


@pytest.mark.parametrize("other", [{}, [], [_row(), _row()], None])
def test_a_row_that_cannot_be_resolved_goes_back_as_it_was(other):
    table = [_row(), other]

    assert profile_management_table_with_option(table, 0, "full_time_day") == [
        _row(config=(0,)),
        other,
    ]
