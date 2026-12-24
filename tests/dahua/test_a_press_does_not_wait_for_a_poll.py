"""Steering a camera costs the commands and one small read, not a poll (#1326).

Every `ptz_move` and preset ended in a full refresh that the press waited for.
A CGI write also forgets every shared read of the device, so that refresh asked
for everything again: 8 seconds on the reporter's two IP8M-2899EW-AI. Presses
run one at a time, so each one queued behind the last one's refresh and the
camera answered them 30 seconds late.

The one thing a movement changes in what the poll holds is the preset the
camera is at, so that is the one thing asked for.
"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.dahua import client as client_module
from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua.camera import DahuaCamera
from custom_components.dahua.client import DahuaClient
from custom_components.dahua.coordinator import PTZ_POSITION_DELAY_SECONDS
from custom_components.dahua.select import DahuaCameraPresetPositionSelect

POSITION = "async_get_ptz_position"


class _Client:
    def __init__(self):
        self.calls = []
        self.preset = "0"
        self.error = None
        self.hold = None

    async def async_get_ptz_position(self, fresh=False):
        self.calls.append(POSITION)
        self.fresh = fresh
        answer = {"status.PresetID": self.preset} if self.preset is not None else {}
        if self.hold is not None:
            await self.hold.wait()
        if self.error is not None:
            raise self.error
        return answer

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            self.calls.append(name)
            return {}

        return call


def _coordinator(hass, *, supported=True, options=None):
    """The real coordinator on a camera that serves the position and little else."""
    c = object.__new__(DahuaDataUpdateCoordinator)
    c.hass = hass
    c.client = _Client()
    c.model = "IP8M-2899EW-AI"
    c.config_entry = SimpleNamespace(data={}, options=options or {}, entry_id="e1")
    c.data = {"status.PresetID": "0", "table.Other": "kept"}
    c._supports_ptz_position = supported
    c._preset_position = "0"
    c._listeners = {}
    c.told = 0

    def _heard():
        c.told += 1

    c._listeners[1] = (_heard, None)
    c.get_model = lambda: c.model
    c.get_channel_number = lambda: 1
    return c


def _camera(coordinator):
    camera = object.__new__(DahuaCamera)
    camera._coordinator = coordinator
    camera._channel_number = 1
    return camera


def _select(coordinator):
    select = object.__new__(DahuaCameraPresetPositionSelect)
    select._coordinator = coordinator
    select._rpc2_channel = None
    select._attr_options = ["Manual", "1", "2", "3"]
    return select


async def _wait(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


# --- moving -----------------------------------------------------------------


async def test_a_move_returns_with_only_the_move_sent(hass):
    c = _coordinator(hass)

    await _camera(c).async_ptz_move("left", 2, 0.3)

    assert c.client.calls == ["async_ptz_move"]
    c._cancel_ptz_position_timer()


async def test_a_run_of_moves_is_followed_by_one_read(hass):
    c = _coordinator(hass)
    camera = _camera(c)

    for direction in ("left", "left", "up"):
        await camera.async_ptz_move(direction, 2, 0.3)
    c.client.preset = "3"
    await _wait(hass, PTZ_POSITION_DELAY_SECONDS + 1)

    assert c.client.calls == ["async_ptz_move"] * 3 + [POSITION]
    assert c.data == {"status.PresetID": "3", "table.Other": "kept"}
    assert c.told == 1, "the select was not told"


async def test_each_move_puts_the_read_off_again(hass, freezer):
    c = _coordinator(hass)
    camera = _camera(c)

    for _ in range(4):
        await camera.async_ptz_move("left", 2, 0.3)
        freezer.tick(PTZ_POSITION_DELAY_SECONDS * 0.5)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert POSITION not in c.client.calls, "read in the middle of the presses"

    freezer.tick(PTZ_POSITION_DELAY_SECONDS)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert c.client.calls.count(POSITION) == 1


@pytest.mark.parametrize("case", ["no readback", "select switched off"])
async def test_nothing_is_asked_where_nothing_shows_the_position(hass, case):
    c = _coordinator(
        hass,
        supported=case != "no readback",
        options={"select": False} if case == "select switched off" else None,
    )

    await _camera(c).async_ptz_move("left", 2, 0.3)
    await _camera(c).async_goto_preset_position(2)
    await _wait(hass, PTZ_POSITION_DELAY_SECONDS + 1)

    assert c.client.calls == ["async_ptz_move", "async_goto_preset_position"]


async def test_a_refused_move_is_still_reported_and_reads_nothing(hass):
    c = _coordinator(hass)

    async def _refuse(*args):
        raise RuntimeError("refused")

    c.client.async_ptz_move = _refuse
    with pytest.raises(RuntimeError):
        await _camera(c).async_ptz_move("left", 2, 0.3)
    await _wait(hass, PTZ_POSITION_DELAY_SECONDS + 1)

    assert c.client.calls == []


# --- presets ----------------------------------------------------------------


async def test_the_select_shows_the_new_preset_when_the_press_returns(hass):
    """An automation may read the select straight after setting it."""
    c = _coordinator(hass)
    c.client.preset = "2"
    select = _select(c)

    await select.async_select_option("2")

    assert c.client.calls == ["async_goto_preset_position", POSITION]
    assert select.current_option == "2"
    assert c.client.fresh, "handed the shared read, which can predate the press"


async def test_the_preset_service_reads_the_same_way(hass):
    c = _coordinator(hass)
    c.client.preset = "2"

    await _camera(c).async_goto_preset_position(2)

    assert c.client.calls == ["async_goto_preset_position", POSITION]
    assert c.data["status.PresetID"] == "2"


async def test_a_preset_after_a_move_leaves_no_second_read(hass):
    c = _coordinator(hass)
    camera = _camera(c)

    await camera.async_ptz_move("left", 2, 0.3)
    await camera.async_goto_preset_position(2)
    await _wait(hass, PTZ_POSITION_DELAY_SECONDS + 1)

    assert c.client.calls.count(POSITION) == 1


async def test_a_refused_read_neither_fails_the_press_nor_changes_the_answer(hass):
    c = _coordinator(hass)
    c.data["status.PresetID"] = "1"
    c.client.error = RuntimeError("400")

    await _camera(c).async_goto_preset_position(2)

    assert c.data["status.PresetID"] == "1"
    assert c.told == 0


async def test_an_answer_with_no_preset_reads_as_manual(hass):
    """The poll reads a missing key that way, so the two cannot disagree."""
    c = _coordinator(hass)
    c.data["status.PresetID"] = "1"
    c.client.preset = None

    await _camera(c).async_goto_preset_position(2)

    assert _select(c).current_option == "Manual"


# --- unloading --------------------------------------------------------------


async def test_unloading_drops_the_read_that_was_waiting(hass, monkeypatch):
    c = _coordinator(hass)

    async def _nothing(*args):
        return None

    monkeypatch.setattr(
        "custom_components.dahua.coordinator._release_host_stream", _nothing
    )
    c._vto_task = None
    c._close_session = _nothing

    await _camera(c).async_ptz_move("left", 2, 0.3)
    await c.async_stop()
    await _wait(hass, PTZ_POSITION_DELAY_SECONDS + 1)

    assert POSITION not in c.client.calls


async def test_a_move_that_ends_after_the_unload_asks_nothing(hass):
    c = _coordinator(hass)
    c.retired = True

    await _camera(c).async_ptz_move("left", 2, 0.3)
    await _camera(c).async_goto_preset_position(2)
    await _wait(hass, PTZ_POSITION_DELAY_SECONDS + 1)

    assert POSITION not in c.client.calls


# --- a poll that was already running ----------------------------------------


async def test_a_poll_that_started_before_the_press_does_not_undo_it(monkeypatch):
    """The poll takes seconds, so its answer can predate the press."""
    from tests.dahua.test_poll_skips_unused import _coordinator as polling

    c = polling()
    c._listeners = {}
    c.data = {}
    asked = _Client()
    asked.preset = "1"
    asked.hold = asyncio.Event()
    c.client = asked

    poll = asyncio.ensure_future(c._async_update_data())
    while POSITION not in asked.calls:
        await asyncio.sleep(0)
    hold, asked.hold, asked.preset = asked.hold, None, "3"
    await c.async_read_ptz_position()
    hold.set()
    data = await poll

    assert data["status.PresetID"] == "3", "the older answer won"
    assert c._preset_position == "3"


async def test_a_poll_with_no_press_keeps_its_own_answer():
    from tests.dahua.test_poll_skips_unused import _coordinator as polling

    c = polling()
    c._listeners = {}
    c.data = {}
    c.client = _Client()
    c.client.preset = "1"
    await c.async_read_ptz_position()
    c.client.preset = "2"

    data = await c._async_update_data()

    assert data["status.PresetID"] == "2"


# --- the read itself --------------------------------------------------------


async def test_the_read_goes_to_the_device_not_to_the_shared_answer(monkeypatch):
    """A preset sent over RPC2 does not clear the shared read, so without this
    the select would be handed the position from before the press."""
    client_module._HOST_CACHE.clear()
    client = DahuaClient("u", "p", "10.0.0.9", 80, 554, None)
    sent = []

    async def _request(url, verify_ok=False, **kwargs):
        sent.append(url)
        return {"status.PresetID": str(len(sent))}

    monkeypatch.setattr(client, "_request", _request)
    try:
        assert (await client.async_get_ptz_position())["status.PresetID"] == "1"
        assert (await client.async_get_ptz_position())["status.PresetID"] == "1"
        fresh = await client.async_get_ptz_position(fresh=True)
        assert fresh["status.PresetID"] == "2"
        assert sent == ["/cgi-bin/ptz.cgi?action=getStatus"] * 2
    finally:
        client_module._HOST_CACHE.clear()
