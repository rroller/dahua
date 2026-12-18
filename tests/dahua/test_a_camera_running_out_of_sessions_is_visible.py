"""A camera running out of login sessions can be seen before it locks up (#1182).

On #1182 a camera held three sessions for 38 hours and then climbed to twelve
in twenty minutes. It was closing the event stream every 30 to 40 seconds and
refusing some reads while the regular update still succeeded. At Home
Assistant's default log level there was no line about any of it, and the
diagnostics counts went back to zero once it recovered.

So: the warning is a warning, it names the motion poll only where that is
running, and the file keeps how many short streams and refused logins there
have been.
"""

import asyncio
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import custom_components.dahua as dahua
from custom_components.dahua import host as host_module
from custom_components.dahua import request_tally
from custom_components.dahua.client import DahuaClient
from custom_components.dahua.diagnostics import _stream_block
from custom_components.dahua.host import (
    EVENT_STREAM_SHORT_WARNING_REPEAT_SECONDS,
    DahuaHostEventStream,
)

ADDRESS = "10.0.0.5"
DEVICE = "10.0.0.5:80"
T0 = 6000.0
HOURS_2 = 7200
SHORT = 30


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class _Attaches:
    """Each attach talks for a scripted time, then the device hangs up."""

    def __init__(self, clock, script):
        self.clock = clock
        self.script = list(script)

    async def stream_events(self, on_receive, events, channel):
        if not self.script:
            raise asyncio.CancelledError
        on_receive(b"Heartbeat", 0)
        self.clock.now += self.script.pop(0)
        raise ConnectionResetError("the peer hung up")


async def _nothing():
    return None


@pytest.fixture
def run(monkeypatch, caplog):
    """Run the real loop over stream lifetimes; return it and what it said."""
    caplog.set_level(logging.DEBUG, logger="custom_components.dahua")

    async def _run(*lifetimes, polling=False, events=("VideoMotion",)):
        clock = _Clock()
        monkeypatch.setattr(host_module, "time", clock)
        monkeypatch.setattr(host_module, "event_stream_retry_delay", lambda *a: 0)
        stream = object.__new__(DahuaHostEventStream)
        stream._address = ADDRESS
        stream._events = frozenset(events)
        stream._received_data = False
        stream._failing = False
        stream._consecutive_failures = 0
        stream._by_channel = {
            0: [SimpleNamespace(poll_video_motion=polling, events=[])]
        }
        stream._owner = SimpleNamespace(client=_Attaches(clock, lifetimes))
        stream._dispatch_events = lambda *a, **k: None
        stream._async_reconcile_latched_events = _nothing
        stream._async_reconcile_alarm_inputs = _nothing
        with pytest.raises(asyncio.CancelledError):
            await stream._async_run()
        said = [r for r in caplog.records if "waiting longer between" in r.getMessage()]
        return stream, said

    return _run


# --- the log line -------------------------------------------------------------


async def test_it_is_a_warning_and_says_what_it_can_mean(run):
    _, said = await run(HOURS_2, *[SHORT] * 6)

    assert [r.levelno for r in said] == [logging.WARNING]
    assert ADDRESS in said[0].getMessage()
    assert "running out of login sessions" in said[0].getMessage()


async def test_three_short_streams_are_not_worth_a_line(run):
    """The neighbour of the case above: the fourth is what says it."""
    _, said = await run(HOURS_2, *[SHORT] * 3)

    assert said == []


async def test_the_motion_poll_is_named_where_it_is_running(run):
    _, said = await run(HOURS_2, *[SHORT] * 4, polling=True)

    assert "'Poll ordinary motion state' is on" in said[0].getMessage()


@pytest.mark.parametrize(
    "polling, events",
    [(False, ("VideoMotion",)), (True, ("CrossLineDetection",))],
    ids=["option off", "option on but nothing to poll for"],
)
async def test_the_motion_poll_is_not_named_where_it_is_not(run, polling, events):
    _, said = await run(HOURS_2, *[SHORT] * 4, polling=polling, events=events)

    assert len(said) == 1
    assert "motion" not in said[0].getMessage()


async def test_a_camera_that_flaps_warns_once_a_day(run):
    """The second run the same day is at info. One a day later warns again."""
    flap = [HOURS_2, *[SHORT] * 4]
    _, said = await run(*flap, *flap, EVENT_STREAM_SHORT_WARNING_REPEAT_SECONDS, *flap)

    assert [r.levelno for r in said] == [logging.WARNING, logging.INFO, logging.WARNING]


def test_the_advice_quotes_the_option_by_its_own_name():
    strings = json.loads(
        (Path(dahua.__file__).parent / "translations" / "en.json").read_text("utf-8")
    )
    label = strings["options"]["step"]["user"]["data"]["poll_video_motion"]

    assert label.startswith("Poll ordinary motion state")


# --- what the file keeps ------------------------------------------------------


@pytest.fixture
def _clean_streams():
    dahua._HOST_STREAMS.clear()
    yield
    dahua._HOST_STREAMS.clear()


async def test_the_total_outlives_the_recovery(run, _clean_streams, monkeypatch):
    stream, _ = await run(HOURS_2, *[SHORT] * 5, HOURS_2)
    dahua._HOST_STREAMS[ADDRESS] = stream
    monkeypatch.setattr(time, "monotonic", lambda: stream._last_short_stream_at + 7259)

    block = _stream_block(SimpleNamespace(_address=ADDRESS))

    assert block["short_streams_in_a_row"] == 0
    assert block["short_streams_total"] == 5
    assert block["minutes_since_last_short_stream"] == 120


async def test_a_stream_that_never_fell_short_says_never(run, _clean_streams):
    stream, _ = await run(HOURS_2, HOURS_2)
    dahua._HOST_STREAMS[ADDRESS] = stream

    block = _stream_block(SimpleNamespace(_address=ADDRESS))

    assert block["short_streams_total"] == 0
    assert block["minutes_since_last_short_stream"] == "never"


def test_refused_logins_are_counted_in_their_windows():
    request_tally.note(DEVICE, "read", now=T0)
    for minutes in (0, 49, 50, 59):
        request_tally.note_refused(DEVICE, now=T0 + minutes * 60)

    assert request_tally.summary(DEVICE, now=T0 + 59 * 60)["refused_logins"] == {
        "total_since_start": 4,
        "last_10_minutes": 2,
        "last_60_minutes": 4,
    }
    assert request_tally.summary(DEVICE, now=T0 + 60 * 60)["refused_logins"] == {
        "total_since_start": 4,
        "last_10_minutes": 1,
        "last_60_minutes": 3,
    }


def test_old_minutes_are_let_go():
    request_tally.note(DEVICE, "read", now=T0)
    for minute in range(200):
        request_tally.note_refused(DEVICE, now=T0 + minute * 60)

    assert len(request_tally._TALLY[DEVICE]["refused_minutes"]) == 60


class _Answers:
    """A session that answers each request with the next status."""

    def __init__(self, *statuses):
        self.statuses = list(statuses)
        self.nonce = 0

    async def request(self, method, url, headers=None, **kwargs):
        status = self.statuses.pop(0)
        self.nonce += 1
        challenge = 'Digest realm="r", nonce="n%s", qop="auth"' % self.nonce

        def raise_for_status():
            if status >= 400:
                raise ConnectionError(status)

        async def read():
            return b"ok"

        return SimpleNamespace(
            status=status,
            headers={"www-authenticate": challenge} if status == 401 else {},
            raise_for_status=raise_for_status,
            read=read,
            close=lambda: None,
        )


def _refused_after(client):
    return request_tally.summary(client._device)["refused_logins"]["total_since_start"]


def _client(*statuses):
    return DahuaClient("admin", "x", ADDRESS, 80, 554, _Answers(*statuses))


async def test_a_refused_read_is_counted_once():
    """However many challenges it took, it is one refused request."""
    client = _client(*[401] * 10)

    with pytest.raises(ConnectionError):
        await client.get_bytes("/cgi-bin/magicBox.cgi?action=getSystemInfo")

    assert _refused_after(client) == 1


async def test_an_ordinary_login_is_not_a_refusal():
    """Every digest exchange opens with a 401. Counting that would count them all."""
    client = _client(401, 200)

    await client.get_bytes("/cgi-bin/magicBox.cgi?action=getSystemInfo")

    assert _refused_after(client) == 0


async def test_another_error_is_not_a_refusal():
    client = _client(401, 500)

    with pytest.raises(ConnectionError):
        await client.get_bytes("/cgi-bin/magicBox.cgi?action=getSystemInfo")

    assert _refused_after(client) == 0


# --- the words beside the switch ----------------------------------------------


@pytest.mark.parametrize("language", ["en", "es"])
def test_both_places_that_offer_the_poll_carry_the_caution(language):
    strings = json.loads(
        (Path(dahua.__file__).parent / "translations" / f"{language}.json").read_text(
            "utf-8"
        )
    )
    caution = {"en": "On one camera, logins", "es": "En una cámara, los inicios"}
    form = strings["options"]["step"]["user"]

    assert caution[language] in form["data_description"]["poll_video_motion"]
    assert caution[language] in strings["issues"]["motion_not_pushed"]["description"]
