"""One NVR holds one event stream, not one per channel."""

import asyncio

import pytest

from custom_components import dahua as dahua_module
from custom_components.dahua import (
    DahuaHostEventStream,
    _host_stream,
    _release_host_stream,
)

ADDRESS = "10.0.0.1"

MOTION_CH2 = (
    b"--myboundary\n"
    b"Content-Type: text/plain\n"
    b"Content-Length: 40\n"
    b"\n"
    b"Code=VideoMotion;action=Start;index=2\n"
)


@pytest.fixture(autouse=True)
def _clean_streams():
    dahua_module._HOST_STREAMS.clear()
    yield
    dahua_module._HOST_STREAMS.clear()


@pytest.fixture(autouse=True)
async def _stop_host_streams(hass):
    """Cancel and await each host stream's task before Home Assistant looks.

    Two things make this necessary. cancel() only schedules the cancellation,
    so a merely-cancelled task is still pending, and Home Assistant fails a
    test that leaves one behind. And asking for `hass` is what gets the timing
    right: a fixture that requests another is torn down before it, so this runs
    while there is still a loop to finish the task on.
    """
    yield
    from custom_components import dahua as dahua_module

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
    """Holds the stream open so the task stays alive, and records the attach."""

    def __init__(self):
        self.attached_with = []
        self.attach_count = 0
        self.closed = False
        self.motion_indexes = []

    async def stream_events(self, on_receive, events, channel):
        self.attach_count += 1
        self.attached_with.append(list(events))
        if self.closed:
            raise RuntimeError("session is closed")
        await asyncio.Event().wait()

    async def async_get_event_indexes_cgi(self, code):
        assert code == "VideoMotion"
        if self.motion_indexes:
            return set(self.motion_indexes.pop(0))
        await asyncio.Event().wait()


class _Coordinator:
    def __init__(self, channel, events, client=None, poll_video_motion=False):
        self._channel = channel
        self.events = events
        self.client = client or _Client()
        self.handled = []
        self.poll_video_motion = poll_video_motion

    def get_channel(self):
        return self._channel

    def get_address(self):
        return ADDRESS

    def handle_event(self, event):
        self.handled.append(event)


async def _settle():
    """Let the freshly created stream task reach its first await."""
    await asyncio.sleep(0)
    await asyncio.sleep(0)


# --- one stream, not eleven -------------------------------------------------


async def test_eleven_channels_share_one_stream(hass):
    stream = _host_stream(hass, ADDRESS)
    coordinators = [_Coordinator(i, ["VideoMotion"]) for i in range(11)]
    for coordinator in coordinators:
        stream.register(coordinator)
    await _settle()

    attaches = sum(c.client.attach_count for c in coordinators)
    assert attaches == 1, "the device is still seeing one stream per channel"
    assert len(dahua_module._HOST_STREAMS) == 1


async def test_two_hosts_keep_their_own_streams(hass):
    a = _host_stream(hass, ADDRESS)
    b = _host_stream(hass, "10.0.0.2")
    assert a is not b


async def test_a_trailing_slash_is_the_same_host(hass):
    assert _host_stream(hass, ADDRESS) is _host_stream(hass, ADDRESS + "/")


# --- the refcount case that would break an NVR -----------------------------


async def test_unloading_one_channel_leaves_the_others_streaming(hass):
    """Reloading a single channel calls unload then setup on that entry only.

    If that tore down the shared stream, the other ten channels would go deaf.
    """
    stream = _host_stream(hass, ADDRESS)
    kept = [_Coordinator(i, ["VideoMotion"]) for i in range(10)]
    leaving = _Coordinator(10, ["VideoMotion"])
    for coordinator in [*kept, leaving]:
        stream.register(coordinator)
    await _settle()

    emptied = await stream.unregister(leaving)
    await _settle()

    assert emptied is False
    assert stream._task is not None and not stream._task.done()
    stream.on_receive(MOTION_CH2, 0)
    assert kept[2].handled, "the survivors stopped receiving events"


async def test_the_last_channel_leaving_stops_the_stream(hass):
    stream = _host_stream(hass, ADDRESS)
    only = _Coordinator(0, ["VideoMotion"])
    stream.register(only)
    await _settle()
    task = stream._task

    await _release_host_stream(only)
    await _settle()

    assert task.cancelled() or task.done()
    assert ADDRESS not in dahua_module._HOST_STREAMS


async def test_the_stream_moves_off_a_departing_owner(hass):
    """The stream borrows a client, and unloading an entry closes its session."""
    stream = _host_stream(hass, ADDRESS)
    owner = _Coordinator(0, ["VideoMotion"])
    other = _Coordinator(1, ["VideoMotion"])
    stream.register(owner)
    stream.register(other)
    await _settle()

    owner.client.closed = True
    await stream.unregister(owner)
    await _settle()

    assert stream._owner is other
    assert other.client.attach_count >= 1, "did not re-attach on a live client"


# --- dispatch ---------------------------------------------------------------


async def test_an_event_reaches_only_its_own_channel(hass):
    stream = _host_stream(hass, ADDRESS)
    channels = [_Coordinator(i, ["VideoMotion"]) for i in range(4)]
    for coordinator in channels:
        stream.register(coordinator)
    await _settle()

    stream.on_receive(MOTION_CH2, 0)

    assert len(channels[2].handled) == 1
    assert channels[2].handled[0]["Code"] == "VideoMotion"
    for i in (0, 1, 3):
        assert (
            channels[i].handled == []
        ), f"channel {i} received another channel's event"


async def test_an_unconfigured_channel_stays_silent(hass):
    """Every coordinator used to discard these, so nothing fired. Keep it that way."""
    stream = _host_stream(hass, ADDRESS)
    only = _Coordinator(0, ["VideoMotion"])
    stream.register(only)
    await _settle()

    stream.on_receive(MOTION_CH2, 0)  # index 2, and nobody is on channel 2

    assert only.handled == []


async def test_two_entries_on_one_channel_both_get_it(hass):
    stream = _host_stream(hass, ADDRESS)
    a, b = _Coordinator(2, ["VideoMotion"]), _Coordinator(2, ["VideoMotion"])
    stream.register(a)
    stream.register(b)
    await _settle()

    stream.on_receive(MOTION_CH2, 0)

    assert len(a.handled) == 1 and len(b.handled) == 1


async def test_one_video_motion_poll_covers_every_recorder_channel(hass, monkeypatch):
    """One host request emits edges to the matching channel coordinators."""
    monkeypatch.setattr("custom_components.dahua.host.VIDEO_MOTION_POLL_SECONDS", 0.01)
    client = _Client()
    client.motion_indexes = [{1, 6}, {6}, set()]
    stream = _host_stream(hass, ADDRESS)
    channels = [
        _Coordinator(i, ["VideoMotion"], client, poll_video_motion=True)
        for i in range(8)
    ]
    for coordinator in channels:
        stream.register(coordinator)

    for _ in range(20):
        if len(channels[6].handled) == 2:
            break
        await asyncio.sleep(0.01)

    assert [(event["action"], event["index"]) for event in channels[1].handled] == [
        ("Start", "1"),
        ("Stop", "1"),
    ]
    assert [(event["action"], event["index"]) for event in channels[6].handled] == [
        ("Start", "6"),
        ("Stop", "6"),
    ]
    assert all(
        not channel.handled for i, channel in enumerate(channels) if i not in {1, 6}
    )


async def test_video_motion_poller_is_opt_in(hass):
    stream = _host_stream(hass, ADDRESS)
    stream.register(_Coordinator(0, ["VideoMotion"]))
    await _settle()

    assert stream._video_motion_poll_task is None


async def test_polled_video_motion_is_authoritative_for_opted_in_channels(hass):
    """A partial pushed event cannot leave a polling-backed sensor stuck on."""
    stream = _host_stream(hass, ADDRESS)
    polled = _Coordinator(0, ["VideoMotion"], poll_video_motion=True)
    streamed = _Coordinator(0, ["VideoMotion"])
    stream.register(polled)
    stream.register(streamed)
    await _settle()

    stream.on_receive(b"Code=VideoMotion;action=Start;index=0\r\n", 0)
    stream._dispatch_events(
        b"Code=VideoMotion;action=Start;index=0\r\n",
        video_motion_source="poll",
    )
    stream._dispatch_events(
        b"Code=VideoMotion;action=Stop;index=0\r\n",
        video_motion_source="poll",
    )

    assert [event["action"] for event in polled.handled] == ["Start", "Stop"]
    assert [event["action"] for event in streamed.handled] == ["Start"]


def test_a_bare_stream_keeps_the_optional_poller_default():
    stream = DahuaHostEventStream.__new__(DahuaHostEventStream)

    assert stream._video_motion_poll_task is None


# --- AlarmLocal: index is a terminal, not a channel (#231) ------------------

ALARM_CH1 = (
    b"--myboundary\n"
    b"Content-Type: text/plain\n"
    b"Content-Length: 39\n"
    b"\n"
    b"Code=AlarmLocal;action=Start;index=1\n"
)


async def test_alarmlocal_reaches_the_lone_channel_regardless_of_index(hass):
    """The original #231 bug: an alarm on terminal 1 with only channel 0 set up."""
    stream = _host_stream(hass, ADDRESS)
    only = _Coordinator(0, ["AlarmLocal"])
    stream.register(only)
    await _settle()

    stream.on_receive(ALARM_CH1, 0)

    assert len(only.handled) == 1
    assert only.handled[0]["Code"] == "AlarmLocal"


async def test_alarmlocal_reaches_both_entries_sharing_the_lone_channel(hass):
    """Two entries on the same single channel must both still get it (see
    test_two_entries_on_one_channel_both_get_it) -- guarding on coordinator
    count instead of channel count would silently drop this case."""
    stream = _host_stream(hass, ADDRESS)
    a, b = _Coordinator(0, ["AlarmLocal"]), _Coordinator(0, ["AlarmLocal"])
    stream.register(a)
    stream.register(b)
    await _settle()

    stream.on_receive(ALARM_CH1, 0)

    assert len(a.handled) == 1 and len(b.handled) == 1


class _ExplodingCoordinator(_Coordinator):
    """A handler that raises, as a malformed payload can make one do."""

    def handle_event(self, event):
        self.handled.append(event)
        raise AttributeError("'str' object has no attribute 'get'")


async def test_a_failing_alarmlocal_handler_does_not_end_the_stream(hass):
    """stream_events wraps its on_receive call in try/finally with no handler.

    So anything raised while handling an event leaves the read loop -- and the
    stream is per host, so that silences every camera on the device until the
    backoff reconnects. The dispatch below is guarded for that reason (#706);
    this branch reaches handle_event through its own guard instead.
    """
    stream = _host_stream(hass, ADDRESS)
    boom = _ExplodingCoordinator(0, ["AlarmLocal"])
    stream.register(boom)
    await _settle()

    stream.on_receive(ALARM_CH1, 0)  # must not raise

    assert len(boom.handled) == 1, "the event still reached the handler"


async def test_a_non_alarmlocal_event_still_respects_the_lone_channel(hass):
    """The AlarmLocal early return must not widen what any other code does,
    even on a host with only one channel configured."""
    stream = _host_stream(hass, ADDRESS)
    only = _Coordinator(0, ["VideoMotion"])
    stream.register(only)
    await _settle()

    stream.on_receive(MOTION_CH2, 0)  # index 2, and nobody is on channel 2

    assert only.handled == []


async def test_alarmlocal_still_filtered_by_channel_on_a_multi_channel_host(hass):
    """With more than one channel configured, AlarmLocal is not exempt: this
    is what pins the len(self._by_channel) == 1 guard against a later
    refactor loosening it."""
    stream = _host_stream(hass, ADDRESS)
    ch0 = _Coordinator(0, ["AlarmLocal"])
    ch1 = _Coordinator(1, ["AlarmLocal"])
    stream.register(ch0)
    stream.register(ch1)
    await _settle()

    stream.on_receive(ALARM_CH1, 0)  # index=1

    assert len(ch1.handled) == 1
    assert (
        ch0.handled == []
    ), "AlarmLocal leaked to a channel that isn't the terminal's index"


async def test_each_channel_gets_its_own_copy(hass):
    """handle_event mutates the event, so channels must not share one dict."""
    stream = _host_stream(hass, ADDRESS)
    a, b = _Coordinator(2, ["VideoMotion"]), _Coordinator(2, ["VideoMotion"])
    stream.register(a)
    stream.register(b)
    await _settle()

    stream.on_receive(MOTION_CH2, 0)

    assert a.handled[0] is not b.handled[0]


async def test_junk_on_the_wire_is_ignored(hass):
    stream = _host_stream(hass, ADDRESS)
    only = _Coordinator(0, ["VideoMotion"])
    stream.register(only)
    await _settle()

    stream.on_receive(b"not an event at all", 0)

    assert only.handled == []


# --- the attach itself ------------------------------------------------------


async def test_expanded_shared_subscription_attaches_with_all_events(hass):
    """Use All only when sharing makes the event list broader than before #615."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(0, ["VideoMotion"])
    second = _Coordinator(1, ["CrossLineDetection", "AlarmLocal"])
    stream.register(first)
    stream.register(second)
    await _settle()

    assert first.client.attached_with[-1] == ["All"]


async def test_shared_subscription_stays_explicit_when_union_does_not_grow(hass):
    """Two channels choosing the same event do not need the All fallback."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(0, ["VideoMotion"])
    second = _Coordinator(1, ["VideoMotion"])
    stream.register(first)
    await _settle()
    before = first.client.attach_count

    stream.register(second)
    await _settle()

    assert first.client.attach_count == before
    assert first.client.attached_with[-1] == ["VideoMotion"]


async def test_single_channel_keeps_its_explicit_event_subscription(hass):
    """Single-camera behaviour is unchanged by the NVR compatibility path."""
    stream = _host_stream(hass, ADDRESS)
    only = _Coordinator(0, ["VideoMotion", "AlarmLocal"])
    stream.register(only)
    await _settle()

    assert set(only.client.attached_with[-1]) == {"VideoMotion", "AlarmLocal"}


async def test_all_subscription_still_filters_unrequested_codes(hass):
    """codes=[All] on the wire must not broaden Home Assistant dispatch."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(0, ["VideoMotion"])
    second = _Coordinator(1, ["AlarmLocal"])
    stream.register(first)
    stream.register(second)
    await _settle()

    stream.on_receive(
        b"Code=NewFile;action=Start;index=0\r\n",
        0,
    )

    assert first.handled == []
    assert second.handled == []


async def test_derived_smart_motion_allows_raw_ivs_event_through(hass):
    """SmartMotionHuman may be selected even though the wire code is CrossRegionDetection."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(0, ["SmartMotionHuman"])
    second = _Coordinator(1, ["VideoMotion"])
    stream.register(first)
    stream.register(second)
    await _settle()

    stream.on_receive(
        (
            b"Code=CrossRegionDetection;action=Start;index=0;"
            b'data={"Object":{"ObjectType":"Human"}}\r\n'
        ),
        0,
    )

    assert len(first.handled) == 1
    assert first.handled[0]["Code"] == "CrossRegionDetection"
    assert second.handled == []


async def test_it_does_not_re_attach_when_nothing_new_is_wanted(hass):
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(0, ["VideoMotion"])
    stream.register(first)
    await _settle()
    before = first.client.attach_count

    stream.register(_Coordinator(1, ["VideoMotion"]))
    await _settle()

    assert first.client.attach_count == before, "re-attached for no reason"


async def test_it_re_attaches_with_all_when_union_expands(hass):
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(0, ["VideoMotion"])
    stream.register(first)
    await _settle()

    stream.register(_Coordinator(1, ["FaceDetection"]))
    await _settle()

    assert first.client.attached_with[-1] == ["All"]


async def test_a_channel_with_no_events_starts_nothing(hass):
    stream = DahuaHostEventStream(hass, ADDRESS)
    stream.register(_Coordinator(0, []))
    await _settle()

    assert stream._task is None


# --- what the All fallback must not cost --------------------------------------


async def test_each_channel_still_gets_its_own_codes_under_all(hass):
    """The guarantee the pre-#615 union attach used to hold, restated for `All`.

    `test_expanded_shared_subscription_attaches_with_all_events` proves the wire
    subscription broadens, and `test_all_subscription_still_filters_unrequested_codes`
    proves an unwanted code is dropped. Neither proves the thing the original test
    was for: that after all that, each channel still receives what it asked for.
    Without this, a filter that dropped everything would pass the suite.
    """
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(0, ["VideoMotion"])
    second = _Coordinator(1, ["AlarmLocal"])
    stream.register(first)
    stream.register(second)
    await _settle()

    assert first.client.attached_with[-1] == ["All"], "not the All path"

    stream.on_receive(b"Code=VideoMotion;action=Start;index=0\r\n", 0)
    stream.on_receive(b"Code=AlarmLocal;action=Start;index=1\r\n", 1)

    assert [event["Code"] for event in first.handled] == ["VideoMotion"]
    assert [event["Code"] for event in second.handled] == ["AlarmLocal"]


async def test_a_channels_own_code_is_not_dropped_because_a_sibling_wanted_it(hass):
    """The union is what the filter checks, so a code only one channel selected
    must still reach that channel and nobody else."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(0, ["VideoMotion", "AlarmLocal"])
    second = _Coordinator(1, ["VideoMotion"])
    stream.register(first)
    stream.register(second)
    await _settle()

    stream.on_receive(b"Code=AlarmLocal;action=Start;index=0\r\n", 0)

    assert [event["Code"] for event in first.handled] == ["AlarmLocal"]
    assert second.handled == []


# --- and the coupling that keeps DERIVES_INTO honest --------------------------
#
# Both tests below ask `translate_event_code` what it does rather than holding
# a table of the answer. The table that used to be here named two raw codes and
# went stale the moment #1121 added a third doorbell spelling, and it would
# have gone stale in silence: a copy of somebody else's rule agrees with
# itself for ever.

# One payload per raw code the translation rewrites. This is the INPUT. What
# each one becomes is asked of the real function, never written down here.
TRANSLATED_PAYLOADS = (
    {"Code": "CrossLineDetection", "data": {"Object": {"ObjectType": "human"}}},
    {"Code": "CrossLineDetection", "data": {"Object": {"ObjectType": "vehicle"}}},
    {"Code": "CrossRegionDetection", "data": {"Object": {"ObjectType": "human"}}},
    {"Code": "CrossRegionDetection", "data": {"Object": {"ObjectType": "vehicle"}}},
    {"Code": "BackKeyLight", "data": {"State": 1}},
    {"Code": "PhoneCallDetect", "data": {}},
    {"Code": "_DoTalkAction_", "data": {"Action": "Invite"}},
)


def _what_each_code_becomes():
    """{raw code: the set of other codes it can turn into}."""
    from custom_components.dahua import DahuaDataUpdateCoordinator

    coordinator = object.__new__(DahuaDataUpdateCoordinator)
    coordinator._channel = 0
    coordinator._dahua_event_listeners = {}

    becomes = {}
    for payload in TRANSLATED_PAYLOADS:
        code = payload["Code"]
        derived = set(coordinator.translate_event_code(payload)) - {code}
        if derived:
            becomes.setdefault(code, set()).update(derived)
    return becomes


def test_a_translated_code_that_becomes_selectable_must_be_mapped():
    """The host filter runs before the translation, so any rewrite whose
    *target* a user can select needs its source in DERIVES_INTO, or the event
    is dropped before it can be translated.

    This used to be a dormant check: the doorbell codes were safe only because
    `DoorbellPressed` was absent from ALL_EVENTS, and the test said so and said
    it would stop being true the moment somebody made it selectable. #1121 did
    exactly that, so the check now has something to catch.
    """
    from custom_components.dahua.config_flow import ALL_EVENTS
    from custom_components.dahua import DERIVES_INTO

    becomes = _what_each_code_becomes()
    assert becomes, "nothing is translated, so this proves nothing"

    checked = 0
    for raw, derived in becomes.items():
        selectable = derived & set(ALL_EVENTS)
        if not selectable:
            continue
        checked += 1
        assert raw in DERIVES_INTO, (
            "%s is selectable and is derived from %s, which the host filter "
            "drops before translation. Add it to DERIVES_INTO." % (selectable, raw)
        )
        assert selectable <= set(DERIVES_INTO[raw])
    assert checked == len(becomes), (
        "a raw code was skipped because nothing it derives into is selectable; "
        "that is the vacuous pass this test used to be"
    )


def test_the_press_is_a_code_somebody_can_tick():
    """#1121's user-facing half. The add and options forms both hand
    `cv.multi_select` this list verbatim, so this is the box @DrSpaldo ticks
    instead of `All`. Imported from config_flow rather than const, because
    that is the module the form is built in.

    Not in DEFAULT_EVENTS, so nobody's subscription changes until they ask.
    """
    from custom_components.dahua.config_flow import ALL_EVENTS
    from custom_components.dahua.const import DEFAULT_EVENTS

    assert "DoorbellPressed" in ALL_EVENTS
    assert "DoorbellPressed" not in DEFAULT_EVENTS


def test_every_mapped_source_is_a_code_the_translation_really_rewrites():
    """A key nothing produces would rescue nothing, silently.

    This replaces an older assertion that every key was itself in ALL_EVENTS,
    which held only while the map had two keys and both happened to be IVS
    codes a user can also select in their own right. The three doorbell
    sources are not selectable and should not be: `_DoTalkAction_` is four
    events for one press and `BackKeyLight` also carries unlock results, which
    is why they are translated rather than offered. What has to hold is that
    each key is a code the translation really reads.
    """
    from custom_components.dahua import DERIVES_INTO

    becomes = _what_each_code_becomes()
    for raw, derived in DERIVES_INTO.items():
        assert raw in becomes, (
            "DERIVES_INTO maps %s, but translate_event_code does not rewrite "
            "it, so the map rescues an event nothing turns into anything" % raw
        )
        assert set(derived) & becomes[raw]


# --- and the request that actually goes to the device -------------------------
#
# The other half of the same problem, and the half #1121 was really about. The
# device filters by the list it is given: measured on a DHI-NVR5464-16P-EI,
# where two attaches held concurrently for seven minutes delivered the same
# events except that the unsubscribed InterVideoAccess was withheld from the
# explicit nine-code list and delivered to `All`.
#
# So a subscription of exactly ["DoorbellPressed"] asks for a code no device
# ever sends, and @DrSpaldo measured the consequence on a DHI-ASI7214S and a
# DHI-ASI6214S-PW: the call press reached the bus only with `All` ticked, at
# 22 to 27 events a minute of everything else the box had to say.


async def test_selecting_only_a_derived_code_asks_for_its_sources(hass):
    stream = _host_stream(hass, ADDRESS)
    coordinator = _Coordinator(0, ["DoorbellPressed"])
    stream.register(coordinator)
    await _settle()

    assert coordinator.client.attached_with == [
        ["DoorbellPressed", "BackKeyLight", "PhoneCallDetect", "_DoTalkAction_"]
    ]


async def test_selecting_smart_motion_asks_for_the_codes_it_comes_from(hass):
    """The same gap, on the pair that has been in this map all along. Somebody
    who selected SmartMotionHuman and nothing else was subscribing to a code
    their camera never sends, which is the shape of #728, #767 and #825."""
    stream = _host_stream(hass, ADDRESS)
    coordinator = _Coordinator(0, ["SmartMotionHuman"])
    stream.register(coordinator)
    await _settle()

    assert coordinator.client.attached_with == [
        ["SmartMotionHuman", "CrossLineDetection", "CrossRegionDetection"]
    ]


async def test_a_selection_with_no_derived_code_is_sent_unchanged(hass):
    """The control. Widening must not happen to everybody."""
    stream = _host_stream(hass, ADDRESS)
    coordinator = _Coordinator(0, ["VideoMotion", "AlarmLocal"])
    stream.register(coordinator)
    await _settle()

    assert coordinator.client.attached_with == [["VideoMotion", "AlarmLocal"]]


# --- in the order the list holds them (#1299) ---------------------------------
#
# 0.9.87 sent a camera its codes as its list had them. 0.9.88 sorted them, and
# an IPC-HDBW2831E-S-S2 on 2020 firmware stopped delivering motion at exactly
# that version. Asked by hand with the same nine codes, it sent VideoMotion for
# the first order and nothing but heartbeats for the second.


async def test_the_default_list_is_asked_for_in_its_own_order(hass):
    """The whole list, because the two codes SmartMotion comes from are already
    in it and must keep their places rather than move to the end."""
    from custom_components.dahua.const import DEFAULT_EVENTS

    stream = _host_stream(hass, ADDRESS)
    coordinator = _Coordinator(0, list(DEFAULT_EVENTS))
    stream.register(coordinator)
    await _settle()

    assert coordinator.client.attached_with == [
        [
            "VideoMotion",
            "CrossLineDetection",
            "AlarmLocal",
            "VideoLoss",
            "VideoBlind",
            "AudioMutation",
            "CrossRegionDetection",
            "SmartMotionHuman",
            "SmartMotionVehicle",
        ]
    ]


async def test_the_order_does_not_depend_on_which_channel_registered_first(hass):
    """Channels of one recorder set up side by side. The request has to come out
    the same whichever finishes first, so the lowest channel leads. The third
    list holds both codes of the other two, so the union is no wider than it and
    the request stays an explicit list."""
    stream = _host_stream(hass, ADDRESS)
    stream._by_channel = {
        5: [_Coordinator(5, ["AlarmLocal", "VideoMotion"])],
        2: [_Coordinator(2, ["VideoMotion", "AlarmLocal", "VideoLoss"])],
        0: [_Coordinator(0, ["VideoLoss"])],
    }
    stream._events = stream._union()

    assert stream._wants_all_events(stream._events) is False
    assert stream._wire_codes() == ["VideoLoss", "VideoMotion", "AlarmLocal"]


# A recorder's channels set up side by side, so the stream is often attached
# before the lowest channel is there to decide the order (the review of #1300).


async def test_a_lower_channel_joining_late_changes_the_order_asked_for(hass):
    """The codes are the same set, and the request still has to be made again."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(5, ["AlarmLocal", "VideoMotion"])
    stream.register(first)
    await _settle()
    assert first.client.attached_with == [["AlarmLocal", "VideoMotion"]]

    stream.register(_Coordinator(0, ["VideoMotion", "AlarmLocal"]))
    await _settle()

    assert first.client.attached_with == [
        ["AlarmLocal", "VideoMotion"],
        ["VideoMotion", "AlarmLocal"],
    ]


async def test_a_higher_channel_joining_late_changes_nothing(hass):
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(0, ["VideoMotion", "AlarmLocal"])
    stream.register(first)
    await _settle()
    stream.register(_Coordinator(5, ["AlarmLocal", "VideoMotion"]))
    await _settle()

    assert first.client.attached_with == [["VideoMotion", "AlarmLocal"]]


async def test_channels_with_one_list_attach_once_in_any_order(hass):
    """Nearly every recorder. Twelve channels joining from the top down must not
    cost it eleven reconnects."""
    from custom_components.dahua.const import DEFAULT_EVENTS

    stream = _host_stream(hass, ADDRESS)
    coordinators = [_Coordinator(i, list(DEFAULT_EVENTS)) for i in range(11, -1, -1)]
    for coordinator in coordinators:
        stream.register(coordinator)
        await _settle()

    assert sum(c.client.attach_count for c in coordinators) == 1


async def test_the_lowest_channel_leaving_hands_the_order_to_the_next(hass):
    stream = _host_stream(hass, ADDRESS)
    stays = _Coordinator(5, ["AlarmLocal", "VideoMotion"])
    leaves = _Coordinator(0, ["VideoMotion", "AlarmLocal"])
    stream.register(stays)
    stream.register(leaves)
    await _settle()
    assert stays.client.attached_with == [["VideoMotion", "AlarmLocal"]]

    await stream.unregister(leaves)
    await _settle()

    assert stays.client.attached_with[1:] == [["AlarmLocal", "VideoMotion"]]


async def test_a_stream_on_all_is_not_restarted_for_an_order(hass):
    """[All] names no codes, so there is no order in it to correct."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(5, ["AlarmLocal", "VideoLoss"])
    stream.register(first)
    stream.register(_Coordinator(6, ["VideoMotion"]))
    await _settle()
    assert first.client.attached_with == [["All"]]

    before = stream._wire_codes()
    stream.register(_Coordinator(0, ["VideoMotion", "AlarmLocal"]))
    await _settle()

    assert stream._wire_codes() != before
    assert first.client.attached_with == [["All"]]


async def test_all_selected_by_hand_is_not_restarted_for_an_order(hass):
    """A user who picked All alongside other codes. stream_events sends
    codes=[All] for either list, so a new order changes nothing on the wire
    (the second review of #1300)."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(5, ["All", "VideoMotion"])
    stream.register(first)
    await _settle()
    assert first.client.attached_with == [["All", "VideoMotion"]]
    assert stream._using_all_events is False

    stream.register(_Coordinator(0, ["VideoMotion", "All"]))
    await _settle()

    assert stream._wire_codes() == ["VideoMotion", "All"]
    assert first.client.attach_count == 1


async def test_a_new_code_is_still_taken_up_with_all_selected(hass):
    """The neighbour: All in a list stops an order from mattering, not a change
    in the codes. The stream is on [All] before and after, so only the
    selection it keeps can show that the new code arrived."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(5, ["All", "VideoMotion"])
    stream.register(first)
    stream.register(_Coordinator(6, ["VideoLoss"]))
    await _settle()
    assert stream._using_all_events is True

    stream.register(_Coordinator(0, ["AlarmLocal"]))
    await _settle()

    assert stream._events == {"All", "VideoMotion", "VideoLoss", "AlarmLocal"}


async def test_a_stream_waiting_to_sign_in_is_not_restarted_by_every_channel(hass):
    """Its task has not attached, so the order has to be known without one."""
    stream = _host_stream(hass, ADDRESS)
    waiting = asyncio.Event()
    stream._refused_since = 1.0
    stream._async_wait_for_accepted_credentials = waiting.wait
    stream.register(_Coordinator(1, ["VideoMotion"]))
    await _settle()
    task = stream._task

    stream.register(_Coordinator(0, ["VideoMotion"]))
    await _settle()

    assert stream._task is task


async def test_back_on_the_list_after_all_the_order_is_the_one_in_use(hass):
    """The order changed while [All] was up, and the stream went back to the
    list by itself. The next channel must be compared with what it asked then."""
    stream = _host_stream(hass, ADDRESS)
    first = _Coordinator(5, ["AlarmLocal", "VideoMotion"])
    stream._all_events_for_unpushed_motion = "active"
    stream.register(first)
    await _settle()
    stream.register(_Coordinator(0, ["VideoMotion", "AlarmLocal"]))
    stream._all_events_for_unpushed_motion = "failed"
    stream._using_all_events = False
    stream._task.cancel()
    stream._task = asyncio.create_task(stream._async_run())
    await _settle()
    assert first.client.attached_with == [["All"], ["VideoMotion", "AlarmLocal"]]

    stream.register(_Coordinator(6, ["VideoMotion"]))
    await _settle()

    assert first.client.attach_count == 2


def test_a_code_no_registered_channel_holds_is_still_asked_for(hass):
    """The selection is what the request is built from; the lists only order
    it. A code must never be dropped for having no place in them."""
    stream = _host_stream(hass, ADDRESS)
    stream._by_channel = {0: [_Coordinator(0, ["VideoMotion", "VideoLoss"])]}
    stream._events = frozenset({"VideoMotion", "VideoBlind", "AlarmLocal"})

    assert stream._wire_codes() == ["VideoMotion", "AlarmLocal", "VideoBlind"]


async def test_widening_the_request_does_not_broaden_it_to_all(hass):
    """`use_all_events` compares the union against the largest single channel's
    list. Widening the union itself would make one camera with one derived code
    selected look like a host whose sharing grew the request, and it would
    attach with ["All"] -- the exact thing this change exists to stop needing.
    """
    stream = _host_stream(hass, ADDRESS)
    coordinator = _Coordinator(0, ["DoorbellPressed"])
    stream.register(coordinator)
    await _settle()

    assert stream._using_all_events is False
    assert stream._events == frozenset({"DoorbellPressed"})


# --- the flag has to survive an incompletely built stream ---------------------


def test_the_broadened_flag_has_a_class_level_default():
    """Both `_async_run` and `on_receive` read `_using_all_events`, and several
    test files build this object with `object.__new__` and set only what they are
    about: `test_one_bad_event.py` sets three attributes, `test_refused_
    credentials.py` six, and neither is about the subscription shape.

    Assigning it only in `__init__` was a real CI failure rather than a
    hypothetical one. `test_the_event_stream_stops_once_the_budget_is_gone` calls
    `_async_run` directly on a bare instance, and the AttributeError landed inside
    that method's retry loop, so it reported a nine second timeout rather than an
    error and said nothing about the cause.
    """
    bare = DahuaHostEventStream.__new__(DahuaHostEventStream)

    assert bare._using_all_events is False


def test_a_bare_stream_dispatches_as_it_did_before(hass):
    """The consequence of that default, stated as behaviour rather than as an
    attribute: a stream with no `_events` at all still delivers, because it was
    never broadened and so is not filtered."""
    bare = DahuaHostEventStream.__new__(DahuaHostEventStream)
    bare._address = ADDRESS
    bare._received_data = False
    only = _Coordinator(0, ["VideoMotion"])
    bare._by_channel = {0: [only]}

    bare.on_receive(b"Code=VideoMotion;action=Start;index=0\r\n", 0)

    assert [event["Code"] for event in only.handled] == ["VideoMotion"]


# --- an index the device did not send as a number ----------------------------

MOTION_BAD_INDEX = (
    b"--myboundary\n"
    b"Content-Type: text/plain\n"
    b"Content-Length: 44\n"
    b"\n"
    b"Code=VideoMotion;action=Start;index=Channel1\n"
)


async def test_an_index_that_is_not_a_number_falls_back_to_channel_zero(hass):
    """A device that puts something other than a number in `index` must not take the
    dispatch down with it. Everything on that stream shares this one call, so one
    malformed event would cost every channel of the host its events for that read.

    Zero rather than dropped, because an event with an index nobody can read is still an
    event, and channel 0 is the one every host has.
    """
    stream = _host_stream(hass, ADDRESS)
    on_zero = _Coordinator(0, ["VideoMotion"])
    stream.register(on_zero)
    await _settle()

    stream.on_receive(MOTION_BAD_INDEX, 0)

    assert on_zero.handled, "a non-numeric index cost channel 0 its event"


# One read can carry several events, so the fallback has to be per event rather
# than per read: the bad one must not take its neighbours with it.
BAD_INDEX_THEN_GOOD = MOTION_BAD_INDEX + (
    b"--myboundary\n"
    b"Content-Type: text/plain\n"
    b"Content-Length: 39\n"
    b"\n"
    b"Code=CrossLineDetection;action=Start;index=0\n"
)


async def test_a_malformed_index_does_not_cost_the_next_event_in_the_same_read(hass):
    """One frame, two events, the first unreadable.

    The parse is shared across the whole host, so a per-read failure would be a
    host-wide outage triggered by whichever device sends the odd index.
    """
    stream = _host_stream(hass, ADDRESS)
    on_zero = _Coordinator(0, ["VideoMotion", "CrossLineDetection"])
    stream.register(on_zero)
    await _settle()

    stream.on_receive(BAD_INDEX_THEN_GOOD, 0)

    codes = [event["Code"] for event in on_zero.handled]
    assert codes == ["VideoMotion", "CrossLineDetection"], codes
