"""Home Assistant's own player opens the address without go2rtc's note (#1327).

`#backchannel=0` tells go2rtc to leave the talk channel alone. HLS and
`camera.record` open the same address with FFmpeg, which sends the fragment to
the device as part of the address: a VTO2211G answered 404, so the stream never
opened and `camera.record` never returned.

go2rtc still has to be given the note, or the doorbell shows a call in progress
for as long as somebody watches (#595). So both halves are asserted here.
"""

from types import SimpleNamespace

import pytest
from homeassistant.components import camera as ha_camera
from homeassistant.components.stream import ATTR_SETTINGS, ATTR_STREAMS, Stream
from homeassistant.components.stream.core import (
    STREAM_SETTINGS_NON_LL_HLS,
    Orientation,
)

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
async def test_a_stream_that_never_had_the_note_is_left_alone(
    hass, streams, monkeypatch, options
):
    touched = []
    monkeypatch.setattr(Stream, "update_source", lambda *args: touched.append(args))
    camera = _camera(hass, **options)

    stream = await camera.async_create_stream()

    assert stream.source == ADDRESS % 0 == await camera.stream_source()
    assert touched == []


async def test_each_stream_keeps_its_own_address(hass, streams):
    """Sub carries the talk channel here, so only Main has a note to lose."""
    main = _camera(hass, 0, backchannel_stream="sub")
    sub = _camera(hass, 1, backchannel_stream="sub")

    assert (await main.async_create_stream()).source == ADDRESS % 0
    assert (await sub.async_create_stream()).source == ADDRESS % 1
    assert await sub.stream_source() == ADDRESS % 1


async def test_a_running_stream_is_not_restarted_by_the_next_viewer(
    hass, streams, monkeypatch
):
    """`update_source` restarts a stream that is playing, so once is enough."""
    camera = _camera(hass, disable_backchannel=True)
    first = await camera.async_create_stream()
    monkeypatch.setattr(
        Stream, "update_source", lambda *args: pytest.fail("restarted the stream")
    )

    assert await camera.async_create_stream() is first
    assert len(streams) == 1


async def test_no_stream_is_still_no_stream(hass, streams):
    camera = _camera(hass, disable_backchannel=True)
    camera._stream_source = None

    assert await camera.async_create_stream() is None
