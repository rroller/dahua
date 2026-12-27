"""A camera told to stop is told now, not after the poll (#1326).

ptz.cgi turns the camera from a start until a stop. Both went into the queue
that keeps a device to two requests at a time, which is first come, first
served, and a poll puts all of its reads in that queue at once. On an
IP8M-2899EW-AI whose poll takes 8.3 seconds the reporter's debug log has the
stop written 1.2 seconds after the start and the poll finishing 7.3 seconds
later, with the camera turning about half a circle in between.

The device here is a session that holds every answer until it is let go, so a
request that has been sent and one that is still waiting its turn can be told
apart by whether the session ever saw it.
"""

import asyncio

import pytest

from custom_components.dahua import client as client_module
from custom_components.dahua.camera import PTZ_MOVE_CODES
from custom_components.dahua.client import (
    MAX_CONCURRENT_MOVES_PER_HOST,
    MAX_CONCURRENT_REQUESTS_PER_HOST,
    DahuaClient,
)

READ = "/cgi-bin/configManager.cgi?action=getConfig&name=Table{0}"
WRITE = "/cgi-bin/configManager.cgi?action=setConfig&Thing[0].Enable=true"
# More than the queue is wide, so some of it is always still waiting.
POLL_READS = MAX_CONCURRENT_REQUESTS_PER_HOST + 4


class _Answer:
    status = 200
    headers = {}

    def raise_for_status(self):
        return None

    async def text(self):
        return "OK"

    async def read(self):
        return b"OK"

    def close(self):
        return None

    def release(self):
        return None


class _Device:
    """A session that says what it was sent, and answers when it is allowed to."""

    def __init__(self, hold_moves=False):
        self.sent = []
        self.reads_go = asyncio.Event()
        self.moves_go = asyncio.Event()
        if not hold_moves:
            self.moves_go.set()
        self.in_flight = 0
        self.most_in_flight = 0
        self.moves_in_flight = 0
        self.most_moves_in_flight = 0

    async def request(self, method, url, headers=None, **kwargs):
        move = "/ptz.cgi?" in url
        self.sent.append(url.split("/cgi-bin/", 1)[1])
        self.in_flight += 1
        self.moves_in_flight += move
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        self.most_moves_in_flight = max(self.most_moves_in_flight, self.moves_in_flight)
        try:
            await (self.moves_go if move else self.reads_go).wait()
            return _Answer()
        finally:
            self.in_flight -= 1
            self.moves_in_flight -= move

    def moves(self):
        return [url for url in self.sent if url.startswith("ptz.cgi")]

    def reads(self):
        return [url for url in self.sent if "action=getConfig" in url]


def _client(device, address="10.0.0.1"):
    return DahuaClient("u", "p", address, 80, 554, device)


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def _a_poll(client, device):
    """A poll under way: the queue full, and the rest of its reads behind it."""
    reads = [
        asyncio.ensure_future(client.get(READ.format(n))) for n in range(POLL_READS)
    ]
    await _settle()
    assert len(device.reads()) == MAX_CONCURRENT_REQUESTS_PER_HOST
    return reads


async def _finish(device, tasks):
    device.reads_go.set()
    device.moves_go.set()
    await asyncio.gather(*tasks)


@pytest.mark.parametrize("code", sorted(set(PTZ_MOVE_CODES.values())))
async def test_a_move_starts_and_stops_while_a_poll_fills_the_queue(code):
    device = _Device()
    client = _client(device)
    reads = await _a_poll(client, device)

    await asyncio.wait_for(client.async_ptz_move(1, code, 4, 0.01), 2)

    assert [url.split("&")[0] for url in device.moves()] == [
        "ptz.cgi?action=start",
        "ptz.cgi?action=stop",
    ]
    assert all("&code={0}&".format(code) in url for url in device.moves())
    # And the poll was not hurried: it is where it was.
    assert len(device.reads()) == MAX_CONCURRENT_REQUESTS_PER_HOST
    await _finish(device, reads)
    assert len(device.reads()) == POLL_READS


async def test_the_move_is_the_one_request_beyond_the_cap():
    device = _Device(hold_moves=True)
    client = _client(device)
    reads = await _a_poll(client, device)

    move = asyncio.ensure_future(client.async_ptz_move(1, "Left", 4, 0.01))
    await _settle()

    assert device.in_flight == (
        MAX_CONCURRENT_REQUESTS_PER_HOST + MAX_CONCURRENT_MOVES_PER_HOST
    )
    await _finish(device, reads + [move])
    assert device.most_in_flight == (
        MAX_CONCURRENT_REQUESTS_PER_HOST + MAX_CONCURRENT_MOVES_PER_HOST
    )


async def test_two_moves_reach_the_camera_one_request_at_a_time_in_order():
    device = _Device(hold_moves=True)
    client = _client(device)

    first = asyncio.ensure_future(client.async_ptz_move(1, "Left", 4, 0.01))
    await _settle()
    second = asyncio.ensure_future(client.async_ptz_move(1, "Right", 4, 0.01))
    await _settle()

    # The second press is waiting for the lane, not sent beside the first.
    assert [url.split("&code=")[1].split("&")[0] for url in device.moves()] == ["Left"]
    await _finish(device, [first, second])
    assert device.most_moves_in_flight == MAX_CONCURRENT_MOVES_PER_HOST
    assert len(device.moves()) == 4
    assert "action=start" in device.moves()[1] and "&code=Right&" in device.moves()[1]


async def test_a_preset_waits_its_turn_behind_the_poll():
    """Nothing has to stop a preset, so it is an ordinary write."""
    device = _Device()
    client = _client(device)
    reads = await _a_poll(client, device)

    preset = asyncio.ensure_future(client.async_goto_preset_position(1, 3))
    await _settle()

    assert device.moves() == []
    await _finish(device, reads + [preset])
    assert device.moves() == [
        "ptz.cgi?action=start&channel=1&code=GotoPreset&arg1=0&arg2=3&arg3=0"
    ]


async def test_another_write_waits_its_turn_behind_the_poll():
    device = _Device()
    client = _client(device)
    reads = await _a_poll(client, device)

    write = asyncio.ensure_future(client.get(WRITE))
    await _settle()

    assert not any("action=setConfig" in url for url in device.sent)
    await _finish(device, reads + [write])
    assert any("action=setConfig" in url for url in device.sent)


async def test_a_move_that_cannot_get_the_lane_gives_up_and_sends_nothing(
    monkeypatch,
):
    """The wait for the lane has the queue's own ceiling, not none."""
    monkeypatch.setattr(client_module, "MAX_QUEUE_WAIT_SECONDS", 0.05)
    device = _Device()
    client = _client(device)

    async with client_module._host_move_limiter("10.0.0.1"):
        with pytest.raises(Exception) as failure:
            await asyncio.wait_for(client.async_ptz_move(1, "Left", 4, 0.01), 2)

    assert not isinstance(failure.value, asyncio.CancelledError)
    assert device.moves() == []


async def test_the_lane_belongs_to_the_address():
    """Two entries for one camera share it, and two cameras do not."""
    one = client_module._host_move_limiter("10.0.0.1")

    assert client_module._host_move_limiter("10.0.0.1") is one
    assert client_module._host_move_limiter("10.0.0.2") is not one
    assert one is not client_module._host_limiter("10.0.0.1")


async def test_a_move_on_one_camera_does_not_wait_for_a_move_on_another():
    device = _Device(hold_moves=True)
    here, there = _client(device), _client(device, "10.0.0.2")

    held = asyncio.ensure_future(here.async_ptz_move(1, "Left", 4, 0.01))
    await _settle()
    other = asyncio.ensure_future(there.async_ptz_move(1, "Up", 4, 0.01))
    await _settle()

    assert [url.split("&code=")[1].split("&")[0] for url in device.moves()] == [
        "Left",
        "Up",
    ]
    await _finish(device, [held, other])
