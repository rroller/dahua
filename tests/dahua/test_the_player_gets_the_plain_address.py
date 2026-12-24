"""Home Assistant's own player opens the address without go2rtc's note (#1327).

`#backchannel=0` tells go2rtc to leave the talk channel alone. HLS and
`camera.record` open the same address with FFmpeg, which sends the fragment to
the device as part of the address: a VTO2211G answered 404, so the stream never
opened and `camera.record` never returned.

go2rtc still has to be given the note, or the doorbell shows a call in progress
for as long as somebody watches (#595). So both halves are asserted here.
"""

import asyncio
import sys
import threading
from types import ModuleType, SimpleNamespace

import pytest
from homeassistant.components import camera as ha_camera
from homeassistant.components.stream import ATTR_SETTINGS, ATTR_STREAMS, Stream
from homeassistant.components.stream.core import (
    STREAM_SETTINGS_NON_LL_HLS,
    Orientation,
)
from homeassistant.exceptions import HomeAssistantError

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua.camera import DahuaCamera

ADDRESS = "rtsp://10.0.0.5:554/cam/realmonitor?channel=1&subtype=%s"
NOTE = "#backchannel=0"


class _Client:
    @staticmethod
    def to_stream_name(subtype):
        return {0: "Main", 1: "Sub"}[subtype]

    @staticmethod
    def get_rtsp_stream_url(channel, subtype):
        return ADDRESS % subtype


class _Coordinator:
    client = _Client()
    channel_option = DahuaDataUpdateCoordinator.channel_option
    _max_streams = 2

    def __init__(self, options):
        self.config_entry = SimpleNamespace(title="Door", data={}, options=options)
        self._channel_config = {}

    def get_channel(self):
        return 0

    def get_channel_number(self):
        return 1

    def get_serial_number(self):
        return "SERIAL"


@pytest.fixture
def streams(hass, monkeypatch):
    """Enough of the stream integration to build real Stream objects.

    Nothing is started, so nothing here needs FFmpeg or a camera.
    """
    settings = ha_camera.DynamicStreamSettings(
        orientation=Orientation.NO_TRANSFORM, preload_stream=False
    )

    async def _settings(_hass, _entity_id):
        await asyncio.sleep(0)  # the real one reads storage, so others may run
        return settings

    # Patched where the base method looks it up: Home Assistant 2026.12 moved
    # that method to a module of its own.
    monkeypatch.setitem(
        ha_camera.Camera.async_create_stream.__globals__,
        "get_dynamic_camera_stream_settings",
        _settings,
    )
    hass.config.components.add("stream")
    built = []
    hass.data["stream"] = {
        ATTR_STREAMS: built,
        ATTR_SETTINGS: STREAM_SETTINGS_NON_LL_HLS,
    }
    return built


def _camera(hass, stream_index=0, **options):
    coordinator = _Coordinator(options)
    camera = DahuaCamera(coordinator, stream_index, coordinator.config_entry)
    camera.hass = hass
    camera.entity_id = "camera.door_main"
    return camera


@pytest.mark.parametrize(
    "options", [{"backchannel_stream": "sub"}, {"disable_backchannel": True}]
)
async def test_the_player_is_not_given_the_note_and_go2rtc_is(hass, streams, options):
    camera = _camera(hass, **options)

    stream = await camera.async_create_stream()

    assert isinstance(stream, Stream)
    assert stream.source == ADDRESS % 0
    assert await camera.stream_source() == ADDRESS % 0 + NOTE


@pytest.mark.parametrize("options", [{}, {"backchannel_stream": "main"}])
async def test_a_stream_that_never_had_the_note_is_unchanged(hass, streams, options):
    camera = _camera(hass, **options)

    stream = await camera.async_create_stream()

    assert stream.source == ADDRESS % 0 == await camera.stream_source()


async def test_go2rtc_asking_at_the_same_moment_still_gets_the_note(hass, streams):
    """A dashboard can start both at once, and only the player loses the note."""
    camera = _camera(hass, disable_backchannel=True)
    seen = []

    async def _go2rtc():
        for _ in range(5):
            seen.append(await camera.stream_source())
            await asyncio.sleep(0)

    stream, _ = await asyncio.gather(camera.async_create_stream(), _go2rtc())

    assert stream.source == ADDRESS % 0
    assert set(seen) == {ADDRESS % 0 + NOTE}


async def test_the_note_is_back_after_the_player_could_not_be_built(hass):
    """The stream integration is not set up here, so building it raises."""
    camera = _camera(hass, disable_backchannel=True)

    with pytest.raises(HomeAssistantError):
        await camera.async_create_stream()

    assert await camera.stream_source() == ADDRESS % 0 + NOTE


# --- starting and stopping --------------------------------------------------


@pytest.fixture
def worker_runs(monkeypatch):
    """Home Assistant's worker thread, with the part that opens the camera replaced.

    The stand-in waits to be told to quit, as a live feed does. It ends a second
    run itself: that is the fault being looked for, and left alone it would hold
    `stop` for ever rather than fail the test.
    """
    runs = []

    def _worker(source, *args, **kwargs):
        runs.append(str(source))
        quit_event = next(a for a in args if isinstance(a, threading.Event))
        if len(runs) > 1:
            quit_event.set()
        quit_event.wait(5)

    module = ModuleType("homeassistant.components.stream.worker")
    module.stream_worker = _worker
    module.StreamState = lambda *args: SimpleNamespace(discontinuity=lambda: None)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return runs


@pytest.mark.parametrize(
    "options", [{}, {"backchannel_stream": "sub"}, {"disable_backchannel": True}]
)
async def test_one_start_and_stop_opens_the_camera_once(
    hass, streams, worker_runs, options
):
    """Changing the address of a finished stream asks it to restart.

    On Home Assistant 2026.9 that request outlives the first start, so `stop`
    opened the camera a second time and waited on it (the review of #1329).
    """
    camera = _camera(hass, **options)
    camera.async_write_ha_state = lambda: None
    stream = await camera.async_create_stream()

    await stream.start()
    while not worker_runs:
        await asyncio.sleep(0.01)
    await stream.stop()
    await hass.async_block_till_done()

    assert worker_runs == [ADDRESS % 0]


async def test_each_stream_keeps_its_own_address(hass, streams):
    """Sub carries the talk channel here, so only Main has a note to lose."""
    main = _camera(hass, 0, backchannel_stream="sub")
    sub = _camera(hass, 1, backchannel_stream="sub")

    assert (await main.async_create_stream()).source == ADDRESS % 0
    assert (await sub.async_create_stream()).source == ADDRESS % 1
    assert await sub.stream_source() == ADDRESS % 1


async def test_the_next_viewer_gets_the_same_stream(hass, streams):
    camera = _camera(hass, disable_backchannel=True)
    first = await camera.async_create_stream()

    assert await camera.async_create_stream() is first
    assert len(streams) == 1


async def test_no_stream_is_still_no_stream(hass, streams):
    camera = _camera(hass, disable_backchannel=True)
    camera._stream_source = camera._player_source = None

    assert await camera.async_create_stream() is None
