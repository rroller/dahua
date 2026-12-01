"""A doorbell that stops answering is noticed, and the connection made again (#1255).

The event connection to a doorbell is held open for days. Its keepalive was
scheduled by the reply to the one before, and nothing waited for that reply.
So a doorbell that stopped answering left a connection that sent nothing more
and expected nothing: no error, no reconnect, and no events until the
integration was reloaded. A doorbell rebooting did not end it either, because
a socket that is never written to never meets the reset.

The same held for the two login steps: a doorbell that accepted the
connection and then said nothing kept the listener parked on it.

These drive the real protocol class over a transport that records, as
test_vto_handshake.py does, with the deadline shortened.
"""

import asyncio
import json
import logging

import pytest

from custom_components.dahua import vto as vto_module
from custom_components.dahua.vto import DahuaVTOClient

HOST = "10.0.0.7"
HEADER_SIZE = 32
DEADLINE = 0.02


class _Transport:
    def __init__(self):
        self.written = []
        self.closed = False

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True

    def write(self, message):
        self.written.append(json.loads(message[HEADER_SIZE:].decode("utf-8")))


def _frame(payload):
    return (
        b"\x00\x00\x00DHIP\x8c-\x96{\x08\x00\x00\x00{\x01\x00\x00\x00\x00\x00\x00"
        + json.dumps(payload).encode("utf-8")
        + b"\n"
    )


@pytest.fixture(autouse=True)
def _short_deadline(monkeypatch):
    monkeypatch.setattr(vto_module, "REPLY_DEADLINE_SECONDS", DEADLINE)


def _connected(on_event=lambda e: None):
    client = DahuaVTOClient(HOST, "admin", "not-a-real-password", False, on_event)
    client.connection_made(_Transport())
    return client


def _last(client, method):
    return [m for m in client.transport.written if m["method"] == method][-1]


def _challenge(client):
    client.data_received(
        _frame(
            {
                "id": _last(client, "global.login")["id"],
                "session": 7,
                "error": {"code": 1, "message": "Component error: login challenge!"},
                "params": {"random": "r", "realm": "Login to x"},
            }
        )
    )


def _logged_in(client, keep_alive_interval=3600):
    _challenge(client)
    client.data_received(
        _frame(
            {
                "id": _last(client, "global.login")["id"],
                "session": 7,
                "result": True,
                "params": {"keepAliveInterval": keep_alive_interval},
            }
        )
    )
    assert client.keep_alive_interval == keep_alive_interval - 5
    # The login schedules the first keepalive an hour out. These tests send
    # one by hand instead, so that timer is dropped here.
    client._keep_alive_handle.cancel()
    client._keep_alive_handle = None


async def _past_the_deadline():
    await asyncio.sleep(DEADLINE * 5)


def _quiet_warnings(caplog):
    return [
        r.getMessage() for r in caplog.records if "did not answer" in r.getMessage()
    ]


async def test_a_doorbell_that_never_answers_the_login_is_dropped(caplog):
    client = _connected()

    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert client.transport.closed
    assert client.disconnected.done(), "which is what sends the loop round again"
    warnings = _quiet_warnings(caplog)
    assert len(warnings) == 1
    assert HOST in warnings[0] and "the login" in warnings[0]


async def test_so_is_one_that_challenges_and_then_goes_quiet(caplog):
    client = _connected()
    _challenge(client)
    assert not client.transport.closed

    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert client.transport.closed and client.disconnected.done()
    assert len(_quiet_warnings(caplog)) == 1


async def test_a_doorbell_that_logs_in_is_left_alone(caplog):
    client = _connected()
    _logged_in(client)

    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert not client.transport.closed
    assert not client.disconnected.done()
    assert _quiet_warnings(caplog) == []
    client.close()


async def test_an_unanswered_keepalive_ends_the_connection(caplog):
    """The reported shape: logged in, working, then nothing."""
    client = _connected()
    _logged_in(client)

    client.keep_alive()
    assert not client.transport.closed
    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert client.transport.closed and client.disconnected.done()
    warnings = _quiet_warnings(caplog)
    assert len(warnings) == 1
    assert "a keepalive" in warnings[0]


async def test_an_answered_keepalive_does_not(caplog):
    client = _connected()
    _logged_in(client)

    client.keep_alive()
    client.data_received(
        _frame({"id": _last(client, "global.keepAlive")["id"], "result": True})
    )
    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert not client.transport.closed
    assert _quiet_warnings(caplog) == []
    assert client._keep_alive_handle is not None, "and the next one is scheduled"
    client.close()


def _door_status(client):
    """An event as the doorbell sends it: under the id of the attach request."""
    client.data_received(
        _frame(
            {
                "id": _last(client, "eventManager.attach")["id"],
                "method": "client.notifyEventStream",
                "params": {
                    "eventList": [{"Action": "Pulse", "Code": "DoorStatus", "Index": 0}]
                },
            }
        )
    )


async def test_an_event_does_not_stand_in_for_the_keepalive_reply(caplog):
    """The review of #1262: the event arrives, the reply never does.

    Only the reply sends the next keepalive. An event that cancelled the
    deadline left the connection with no keepalive coming and nothing
    watching it, which is the stuck connection this file is about.
    """
    events = []
    client = _connected(events.append)
    _logged_in(client)

    client.keep_alive()
    _door_status(client)
    assert [e["Code"] for e in events] == ["DoorStatus"], "the event is delivered"
    assert client._keep_alive_handle is None, "and no keepalive is coming"

    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert client.transport.closed and client.disconnected.done()
    warnings = _quiet_warnings(caplog)
    assert len(warnings) == 1
    assert "a keepalive" in warnings[0]


async def test_an_event_and_then_the_reply_keeps_the_connection(caplog):
    events = []
    client = _connected(events.append)
    _logged_in(client)

    client.keep_alive()
    _door_status(client)
    client.data_received(
        _frame({"id": _last(client, "global.keepAlive")["id"], "result": True})
    )
    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert len(events) == 1
    assert not client.transport.closed
    assert _quiet_warnings(caplog) == []
    assert client._keep_alive_handle is not None, "and the next one is scheduled"
    client.close()


async def test_the_answer_to_some_other_request_does_not_either(caplog):
    client = _connected()
    _logged_in(client)

    client.keep_alive()
    client.data_received(
        _frame(
            {
                "id": _last(client, "magicBox.getSoftwareVersion")["id"],
                "result": True,
                "params": {"version": {"Version": "1", "BuildDate": "2"}},
            }
        )
    )
    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert client.transport.closed and client.disconnected.done()
    assert len(_quiet_warnings(caplog)) == 1


async def test_half_a_reply_is_not_a_reply(caplog):
    """Bytes with no line end are not yet a message, so they answer nothing."""
    client = _connected()
    _logged_in(client)

    client.keep_alive()
    whole = _frame({"id": _last(client, "global.keepAlive")["id"], "result": True})
    client.data_received(whole[:-10])

    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert client.transport.closed and client.disconnected.done()
    assert len(_quiet_warnings(caplog)) == 1


async def test_closing_it_ourselves_cancels_the_deadline(caplog):
    client = _connected()

    client.close()
    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert _quiet_warnings(caplog) == []


async def test_a_connection_the_doorbell_drops_cancels_it_too(caplog):
    client = _connected()

    client.connection_lost(None)
    with caplog.at_level(logging.WARNING):
        await _past_the_deadline()

    assert _quiet_warnings(caplog) == []
