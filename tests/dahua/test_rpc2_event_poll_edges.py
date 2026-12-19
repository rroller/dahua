"""Three edges of the RPC2 event poll that no test reached.

A Start left under a code the poll no longer asks about, an index the device sends
that is not a number, and a transport failure in the middle of a cycle. The first
two decide whether a binary sensor can stick on; the third decides whether the
host's reconnect and backoff ever hear about a dead poll.
"""

import aiohttp
import pytest

from custom_components.dahua import client as client_module
from custom_components.dahua.client import EventStreamClosed
from custom_components.dahua.dahua_utils import parse_event
from tests.dahua.test_rpc2_event_poll import (
    _FakeRpc2Client,
    _StopPoll,
    _client,
    _collect,
)


def _events(received):
    return [
        (e["Code"], e["action"], e["index"])
        for data, _ in received
        for e in parse_event(data.decode())
    ]


async def test_a_start_under_a_code_no_longer_polled_is_stopped_first(monkeypatch):
    """The selection changed while CrossLineDetection was active. It will never
    be asked about again, so nothing else would ever turn it off."""
    client_module._HOST_RPC2_EVENT_STATE["cam"] = {
        ("CrossLineDetection", 0),
        ("CrossLineDetection", 2),
        ("VideoMotion", 1),
    }
    fake = _FakeRpc2Client([{"VideoMotion": [1]}])
    received, on_receive = _collect()

    with pytest.raises(_StopPoll):
        await _client(monkeypatch, fake)._stream_events_rpc2(
            on_receive, ["VideoMotion"], 0
        )

    assert _events(received) == [
        ("CrossLineDetection", "Stop", "0"),
        ("CrossLineDetection", "Stop", "2"),
    ]
    assert client_module._HOST_RPC2_EVENT_STATE["cam"] == {("VideoMotion", 1)}


async def test_a_code_still_polled_keeps_its_start(monkeypatch):
    client_module._HOST_RPC2_EVENT_STATE["cam"] = {("VideoMotion", 1)}
    fake = _FakeRpc2Client([{"VideoMotion": [1]}])
    received, on_receive = _collect()

    with pytest.raises(_StopPoll):
        await _client(monkeypatch, fake)._stream_events_rpc2(
            on_receive, ["VideoMotion"], 0
        )

    assert _events(received) == []


async def test_an_index_that_is_not_a_number_is_skipped_and_the_rest_kept(
    monkeypatch,
):
    fake = _FakeRpc2Client([{"VideoMotion": ["x", None, "2", [1], 3.0, 0]}])
    received, on_receive = _collect()

    with pytest.raises(_StopPoll):
        await _client(monkeypatch, fake)._stream_events_rpc2(
            on_receive, ["VideoMotion"], 0
        )

    assert _events(received) == [
        ("VideoMotion", "Start", "0"),
        ("VideoMotion", "Start", "2"),
        ("VideoMotion", "Start", "3"),
    ]


class _Failing(_FakeRpc2Client):
    def __init__(self, error):
        super().__init__([{}])
        self.error = error

    async def request(self, method, params=None, object_id=None, **kwargs):
        if method == "eventManager.getEventIndexes":
            raise self.error
        return await super().request(method, params, object_id, **kwargs)


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        aiohttp.ServerDisconnectedError(),
        aiohttp.ClientConnectionError("reset"),
        ConnectionResetError("reset"),
        OSError("unreachable"),
    ],
)
async def test_a_transport_failure_is_handed_back_as_a_closed_stream(
    monkeypatch, error
):
    received, on_receive = _collect()

    with pytest.raises(EventStreamClosed, match="RPC2 event poll on cam failed") as e:
        await _client(monkeypatch, _Failing(error))._stream_events_rpc2(
            on_receive, ["VideoMotion"], 0
        )

    assert e.value.__cause__ is error
    assert received == []


async def test_anything_else_is_not_dressed_up_as_a_closed_stream(monkeypatch):
    """Only the transport errors mean "reconnect". A bug is left to be a bug."""
    with pytest.raises(KeyError):
        await _client(monkeypatch, _Failing(KeyError("x")))._stream_events_rpc2(
            _collect()[1], ["VideoMotion"], 0
        )
