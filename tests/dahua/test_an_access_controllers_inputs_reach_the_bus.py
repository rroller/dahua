"""An access controller's input events reach Home Assistant (#1121).

A DHI-ASI7214S-W reports its exit button and its door contact as
`_AlarmLocal_`, underscores included, with the input's number as the index:

    Code=_AlarmLocal_;action=Start;index=3;data={ "RealUTC" : 1796085241 }
    Code=_AlarmLocal_;action=Stop;index=4;data={ "RealUTC" : 1796085242 }

The shared stream delivers an event to the channel its index names, and this
device has one channel, 0. `AlarmLocal` was already exempt from that on a
single channel host, because its index is an input (#231); the underscored
spelling was not, so these met no channel and were dropped before the event
bus. Everything the reporter did receive had index 0.
"""

import asyncio

import pytest

from custom_components import dahua as dahua_module
from custom_components.dahua import _host_stream
from custom_components.dahua.host import ALARM_INPUT_EVENT_CODES

ADDRESS = "10.0.0.7"


def _frame(line: str) -> bytes:
    return (
        "--myboundary\nContent-Type: text/plain\nContent-Length: %d\n\n%s\n"
        % (len(line) + 1, line)
    ).encode()


# The reporter's capture, as sent.
EXIT_BUTTON = _frame(
    'Code=_AlarmLocal_;action=Start;index=3;data={ "RealUTC" : 1796085241 }'
)
DOOR_OPENED = _frame(
    'Code=_AlarmLocal_;action=Stop;index=4;data={ "RealUTC" : 1796085242 }'
)
DOOR_STATUS = _frame(
    'Code=DoorStatus;action=Pulse;index=0;data={ "RealUTC" : 1796085241, "Status" : "Open" }'
)


@pytest.fixture(autouse=True)
async def _streams(hass):
    dahua_module._HOST_STREAMS.clear()
    yield
    pending = []
    for stream in list(dahua_module._HOST_STREAMS.values()):
        for attribute in ("_task", "_video_motion_poll_task"):
            task = getattr(stream, attribute, None)
            if task is not None and not task.done():
                task.cancel()
                pending.append(task)
    dahua_module._HOST_STREAMS.clear()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


class _Client:
    async def stream_events(self, on_receive, events, channel):
        await asyncio.Event().wait()


class _Coordinator:
    def __init__(self, channel, events):
        self._channel = channel
        self.events = events
        self.client = _Client()
        self.handled = []
        self.poll_video_motion = False

    def get_channel(self):
        return self._channel

    def get_address(self):
        return ADDRESS

    def handle_event(self, event):
        self.handled.append(event)


async def _controller(hass, *channels):
    stream = _host_stream(hass, ADDRESS)
    coordinators = [_Coordinator(channel, ["All"]) for channel in channels]
    for coordinator in coordinators:
        stream.register(coordinator)
    await asyncio.sleep(0)
    return stream, coordinators


def test_both_spellings_are_inputs():
    assert ALARM_INPUT_EVENT_CODES == {"AlarmLocal", "_AlarmLocal_"}


@pytest.mark.parametrize(
    "frame, action, index",
    [(EXIT_BUTTON, "Start", "3"), (DOOR_OPENED, "Stop", "4")],
)
async def test_an_input_event_reaches_the_controllers_one_channel(
    hass, frame, action, index
):
    stream, (only,) = await _controller(hass, 0)

    stream.on_receive(frame, 0)

    assert len(only.handled) == 1
    event = only.handled[0]
    assert event["Code"] == "_AlarmLocal_", "the code as the device spelled it"
    assert event["action"] == action
    assert event["index"] == index, "the input, kept as sent"


async def test_the_whole_capture_arrives_in_order(hass):
    stream, (only,) = await _controller(hass, 0)

    for frame in (DOOR_STATUS, EXIT_BUTTON, DOOR_OPENED):
        stream.on_receive(frame, 0)

    assert [(e["Code"], e["index"]) for e in only.handled] == [
        ("DoorStatus", "0"),
        ("_AlarmLocal_", "3"),
        ("_AlarmLocal_", "4"),
    ]


async def test_with_more_than_one_channel_the_index_still_chooses(hass):
    """The exemption is for a host with one channel, where the index cannot
    be naming a channel. Anywhere else it is left as it was."""
    stream, (zero, three) = await _controller(hass, 0, 3)

    stream.on_receive(EXIT_BUTTON, 0)

    assert zero.handled == []
    assert len(three.handled) == 1


async def test_another_code_with_an_unknown_index_is_still_dropped(hass):
    stream, (only,) = await _controller(hass, 0)

    stream.on_receive(_frame("Code=VideoMotion;action=Start;index=3"), 0)

    assert only.handled == []


async def test_a_handler_that_raises_does_not_end_the_stream(hass):
    stream, (only,) = await _controller(hass, 0)

    def _boom(event):
        only.handled.append(event)
        raise AttributeError("a malformed payload")

    only.handle_event = _boom

    stream.on_receive(EXIT_BUTTON, 0)  # must not raise

    assert len(only.handled) == 1
