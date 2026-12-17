"""The motion poll asks over the shared RPC2 login once that has proved itself (#1182).

Over CGI every request is authenticated, so a question every two seconds is
about 43,200 authentications a day. RPC2 carries it on one login, with a trap:
a device declines with one code both when nothing is moving and when it has no
such event. Measured on a DHI-NVR5464-16P-EI (nothing moving) and on a VTH5221D
(no such event). Believing that code from a device that has never answered
would leave its motion sensors off for ever, and look exactly like a quiet day.
"""

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import ClientResponseError

from custom_components.dahua import host as host_module
from custom_components.dahua.client import DahuaClient
from custom_components.dahua.host import (
    MOTION_OVER_RPC2_TRIES,
    DahuaHostEventStream,
    MotionStateReader,
)
from custom_components.dahua.rpc2 import Rpc2MethodRefused

QUIET = None


def _refused(code, method="eventManager.getEventIndexes", message="no"):
    return Rpc2MethodRefused("refused", code=code, message=message, method=method)


class _Device:
    """Scripted answers for each transport, and the order they were asked in."""

    def __init__(self, cgi=(), rpc2=()):
        self.cgi = list(cgi)
        self.rpc2 = list(rpc2)
        self.asked = []

    async def _answer(self, transport, script, code):
        assert code == "VideoMotion"
        self.asked.append(transport)
        if not script:
            raise asyncio.CancelledError()
        answer = script.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def async_get_event_indexes_cgi(self, code):
        return await self._answer("cgi", self.cgi, code)

    async def async_get_event_indexes_rpc2(self, code):
        return await self._answer("rpc2", self.rpc2, code)


async def _poll(reader, device):
    """One pass, the way the loop makes it."""
    observed = await reader.async_read(device)
    await reader.async_try_rpc2(device, observed)
    return observed


async def _proved(cgi=(), rpc2=()):
    """A reader whose device has just shown both transports agree on {3}."""
    device = _Device([{3}], [{3}])
    reader = MotionStateReader("device")
    assert await _poll(reader, device) == {3}
    device.asked.clear()
    device.cgi = list(cgi)
    device.rpc2 = list(rpc2)
    return reader, device


# --- moving over ----------------------------------------------------------------


async def test_the_same_motion_on_both_moves_the_poll():
    reader, device = await _proved(rpc2=[{3}, QUIET, {3, 5}])

    assert [await _poll(reader, device) for _ in range(3)] == [{3}, set(), {3, 5}]
    assert device.asked == ["rpc2"] * 3


async def test_a_quiet_device_is_not_asked_over_rpc2():
    """Nothing to compare, so nothing would be learnt and a login spent."""
    device = _Device([set(), set()], [])
    reader = MotionStateReader("device")

    assert [await _poll(reader, device) for _ in range(2)] == [set(), set()]
    assert device.asked == ["cgi", "cgi"]


@pytest.mark.parametrize("answer", [QUIET, set(), {4}, {3, 4}])
async def test_any_other_answer_leaves_the_poll_on_cgi(answer):
    """QUIET is the one that matters: a device with no such event says that."""
    device = _Device([{3}, {3}], [answer, {3}])
    reader = MotionStateReader("device")

    await _poll(reader, device)
    device.asked.clear()
    assert await reader.async_read(device) == {3}
    assert device.asked == ["cgi"]


async def test_a_device_that_never_agrees_is_left_alone():
    rounds = MOTION_OVER_RPC2_TRIES + 5
    device = _Device([{3}] * rounds, [QUIET] * rounds)
    reader = MotionStateReader("device")

    for _ in range(rounds):
        assert await _poll(reader, device) == {3}
    assert device.asked.count("rpc2") == MOTION_OVER_RPC2_TRIES


async def test_motion_that_ended_between_the_two_questions_is_not_final():
    device = _Device([{3}, {3}], [QUIET, {3}, {3}])
    reader = MotionStateReader("device")

    await _poll(reader, device)
    await _poll(reader, device)
    device.asked.clear()
    assert await reader.async_read(device) == {3}
    assert device.asked == ["rpc2"]


# --- what goes wrong ---------------------------------------------------------------


@pytest.mark.parametrize(
    "failure", [_refused(1), ConnectionError("gone"), TimeoutError()]
)
async def test_a_failure_afterwards_is_answered_by_cgi_in_the_same_pass(failure):
    reader, device = await _proved(cgi=[{7}, {7}], rpc2=[failure, {7}, {7}])

    assert await _poll(reader, device) == {7}
    assert device.asked == ["rpc2", "cgi", "rpc2"]
    device.asked.clear()
    assert await reader.async_read(device) == {7}
    assert device.asked == ["rpc2"]


async def test_a_quiet_answer_after_a_failure_is_not_believed():
    """Having answered once is not enough once something has gone wrong."""
    reader, device = await _proved(cgi=[set(), {3}], rpc2=[ConnectionError(), QUIET])

    assert await _poll(reader, device) == set()
    assert await _poll(reader, device) == {3}
    assert device.asked == ["rpc2", "cgi", "cgi", "rpc2"]


async def test_when_neither_answers_the_poll_hears_of_it():
    """The loop's own backoff and login budget work from this exception."""
    reader, device = await _proved(cgi=[ConnectionError("cgi")], rpc2=[TimeoutError()])

    with pytest.raises(ConnectionError, match="cgi"):
        await reader.async_read(device)


@pytest.mark.parametrize("already_moved", [False, True])
@pytest.mark.parametrize(
    "no_login",
    [
        _refused(268632085, method="global.login"),
        ClientResponseError(SimpleNamespace(real_url="dhip"), (), status=401),
    ],
)
async def test_a_refused_login_is_not_repeated(already_moved, no_login):
    """Each one counts towards the device locking Home Assistant out."""
    if already_moved:
        reader, device = await _proved([{3}] * 4, [no_login, {3}])
    else:
        reader, device = MotionStateReader("device"), _Device([{3}] * 4, [no_login])

    for _ in range(4):
        assert await _poll(reader, device) == {3}
    assert device.asked.count("rpc2") == 1


async def test_a_failed_try_does_not_reach_the_poll():
    device = _Device([{3}], [ConnectionError("no rpc2 here")])

    assert await _poll(MotionStateReader("device"), device) == {3}


async def test_a_try_that_hangs_is_given_up(monkeypatch):
    monkeypatch.setattr(host_module, "MOTION_OVER_RPC2_TRY_SECONDS", 0.01)
    device = _Device([{3}])

    async def _hang(_code):
        await asyncio.Event().wait()

    device.async_get_event_indexes_rpc2 = _hang
    assert await _poll(MotionStateReader("device"), device) == {3}


async def test_another_entrys_client_proves_itself_again():
    """It is another account, and its rights are not known."""
    reader, _device = await _proved()
    other = _Device([{3}])

    assert await reader.async_read(other) == {3}
    assert other.asked == ["cgi"]


async def test_an_unload_is_not_swallowed():
    reader, device = await _proved(rpc2=[])

    with pytest.raises(asyncio.CancelledError):
        await reader.async_read(device)


# --- the loop ------------------------------------------------------------------------


async def test_the_loop_reports_the_same_edges_across_the_move(monkeypatch):
    device = _Device([set(), {3}], [{3}, {3}, QUIET, {5}])
    stream = object.__new__(DahuaHostEventStream)
    stream._address = "device"
    stream._owner = SimpleNamespace(client=device)
    events = []

    def _dispatch(data, video_motion_source=None):
        assert video_motion_source == "poll"
        events.append((data.decode().strip().split(";", 1)[1], len(device.asked)))

    stream._dispatch_events = _dispatch
    really_sleep = asyncio.sleep
    monkeypatch.setattr(host_module.asyncio, "sleep", lambda _s: really_sleep(0))

    with pytest.raises(asyncio.CancelledError):
        await stream._async_poll_video_motion()

    assert device.asked == ["cgi", "cgi"] + ["rpc2"] * 5
    # With the number of questions asked by then: the first Start went out
    # before RPC2 was tried, so a slow login cannot hold it up.
    assert events == [
        ("action=Start;index=3", 2),
        ("action=Stop;index=3", 5),
        ("action=Start;index=5", 6),
    ]


# --- what goes to the device ----------------------------------------------------------


class _Rpc2:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []
        self.logins = 0

    async def login(self):
        self.logins += 1
        return {"params": {"keepAliveInterval": 60}}

    async def request(self, method, params=None):
        self.requests.append((method, params))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


async def _client(monkeypatch, *answers):
    client = DahuaClient("u", "p", "recorder", 80, 554, object())
    rpc2 = _Rpc2(*answers)
    task = asyncio.ensure_future(rpc2.login())
    await task
    keepalive = asyncio.get_running_loop().create_future()
    holder = SimpleNamespace(client=rpc2, task=task, keepalive=keepalive, refs=1)

    async def _shared():
        return holder

    monkeypatch.setattr(client, "_shared_rpc2", _shared)
    return client, rpc2


async def test_the_question_names_the_event_and_the_answer_is_channels(monkeypatch):
    client, rpc2 = await _client(
        monkeypatch, {"result": True, "params": {"indexes": [0, 14]}}
    )

    assert await client.async_get_event_indexes_rpc2("VideoMotion") == {0, 14}
    assert rpc2.requests == [("eventManager.getEventIndexes", {"code": "VideoMotion"})]


async def test_a_state_for_every_channel_is_read_as_states(monkeypatch):
    """The shape of #1233, which this shares its reader with."""
    client, _rpc2 = await _client(
        monkeypatch, {"result": True, "params": {"indexes": [0, 0, 1, 0]}}
    )

    assert await client.async_get_event_indexes_rpc2("VideoMotion") == {2}


@pytest.mark.parametrize("params", [{}, None, {"indexes": []}])
async def test_an_empty_answer_is_an_answer(monkeypatch, params):
    """An SL300 sends this when nothing is active."""
    client, _rpc2 = await _client(monkeypatch, {"result": True, "params": params})

    assert await client.async_get_event_indexes_rpc2("VideoMotion") == set()


async def test_the_undecided_refusal_is_kept_apart_from_an_empty_answer(monkeypatch):
    client, _rpc2 = await _client(monkeypatch, _refused(268959743))

    assert await client.async_get_event_indexes_rpc2("VideoMotion") is None


@pytest.mark.parametrize("code", [268632064, 285409284, None])
async def test_every_other_refusal_is_raised(monkeypatch, code):
    client, _rpc2 = await _client(monkeypatch, _refused(code))

    with pytest.raises(Rpc2MethodRefused):
        await client.async_get_event_indexes_rpc2("VideoMotion")
