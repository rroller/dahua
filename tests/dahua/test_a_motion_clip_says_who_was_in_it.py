"""A clip the recorder calls "motion" is named for the person or vehicle in it (#1316).

On a DHI-NVR5216-16P-4KS2E the media browser is reported to say only "motion" for them,
though the recorder's web page has an SMD search that tells people from vehicles.
`SmdDataFinder` over RPC2 is the list behind that page on a DHI-NVR5464.

The answers here are the ones the DHI-NVR5464 gave: a day with none is a count of 0 and
an empty page, and a page asked for past the end is refused with 268959743.
"""

import asyncio
import copy
import logging

import pytest

from custom_components.dahua import client as client_module
from custom_components.dahua import rpc2 as rpc2_module
from custom_components.dahua.client import DahuaClient
from custom_components.dahua.dahua_utils import name_motion_clips, smart_motion_window
from custom_components.dahua.media_source import _clip_title, _plays_from
from custom_components.dahua.rpc2 import DahuaRpc2Client, Rpc2MethodRefused

from .test_rpc2_find_recordings import _client as _rpc2_client

PAST_THE_END = {"result": False, "error": {"code": 268959743, "message": "Unknown"}}
EMPTY_PAGE = {"result": True, "params": {"SmdInfo": []}}
HUMAN, VEHICLE = "SmartMotionHuman", "SmartMotionVehicle"


def _at(clock):
    return "2026-12-28 " + clock


def _clip(start, end, *events):
    return {
        "StartTime": _at(start),
        "EndTime": _at(end),
        "Flags": ["Event"],
        "Events": list(events or ("VideoMotion",)),
    }


def _seen(start, end, kind="smdTypeHuman", channel=3):
    return {
        "Channel": channel,
        "StartTime": _at(start),
        "EndTime": _at(end),
        "Type": kind,
    }


# --- which clip a detection belongs to ---------------------------------------------


@pytest.mark.parametrize(
    ("detections", "events"),
    [
        ([_seen("12:00:10", "12:00:20")], [HUMAN]),
        ([_seen("12:00:10", "12:00:20", "smdTypeVehicle")], [VEHICLE]),
        # Vehicle first in time, person first in the title.
        (
            [
                _seen("12:00:02", "12:00:09", "smdTypeVehicle"),
                _seen("12:00:10", "12:00:20"),
            ],
            [HUMAN, VEHICLE],
        ),
        # Begun before the clip, or running on past it.
        ([_seen("11:59:50", "12:00:01")], [HUMAN]),
        ([_seen("12:00:29", "12:00:50")], [HUMAN]),
        ([_seen("11:00:00", "13:00:00")], [HUMAN]),
        # Over within the second the clip starts.
        ([_seen("12:00:00", "12:00:00")], [HUMAN]),
        # Only touching it: that one is the neighbour's.
        ([_seen("11:59:50", "12:00:00")], ["VideoMotion"]),
        ([_seen("12:00:30", "12:00:40")], ["VideoMotion"]),
        ([_seen("11:59:40", "11:59:50")], ["VideoMotion"]),
        ([], ["VideoMotion"]),
        # Something this does not know, or cannot read.
        ([_seen("12:00:10", "12:00:20", "smdTypeAnimal")], ["VideoMotion"]),
        ([{"Type": "smdTypeHuman"}], ["VideoMotion"]),
        ([{**_seen("12:00:10", "12:00:20"), "EndTime": "soon"}], ["VideoMotion"]),
    ],
)
def test_a_detection_names_the_clip_it_happened_in(detections, events):
    clip = _clip("12:00:00", "12:00:30")

    name_motion_clips([clip], detections)

    assert clip["Events"] == events


def test_each_clip_of_a_day_gets_its_own_name():
    # Newest first, both of them, as the recorder's lists arrive here.
    clips = [
        _clip("15:00:00", "15:00:30"),
        _clip("14:00:00", "14:00:30"),
        _clip("13:00:00", "13:00:30"),
        _clip("12:00:00", "12:00:30"),
    ]
    detections = [
        _seen("15:00:05", "15:00:10"),
        _seen("13:00:20", "14:00:05", "smdTypeVehicle"),
        _seen("12:00:05", "12:00:10"),
        _seen("08:00:00", "08:00:10"),
    ]

    name_motion_clips(clips, detections)

    assert [clip["Events"] for clip in clips] == [
        [HUMAN],
        [VEHICLE],
        [VEHICLE],
        [HUMAN],
    ]


@pytest.mark.parametrize(
    "events", [[HUMAN, "VideoMotion"], ["CrossRegionDetection"], [], None]
)
def test_a_clip_that_is_not_plain_motion_keeps_what_it_says(events):
    clip = {**_clip("12:00:00", "12:00:30"), "Events": events}
    before = copy.deepcopy(clip)

    name_motion_clips([clip], [_seen("12:00:10", "12:00:20", "smdTypeVehicle")])

    assert clip == before


def test_another_event_on_the_clip_is_kept():
    clip = _clip("12:00:00", "12:00:30", "VideoMotion", "CrossLineDetection")

    name_motion_clips([clip], [_seen("12:00:10", "12:00:20")])

    assert _clip_title(clip) == "12:00:00 - 12:00:30  Event: person, line crossing"


@pytest.mark.parametrize("events", [["CrossRegionDetection"], [], None])
def test_a_clip_of_something_else_is_not_asked_about(events):
    assert smart_motion_window([{"Events": events, **_clip_times()}]) is None


def _clip_times():
    return {"StartTime": _at("12:00:00"), "EndTime": _at("12:00:30")}


def test_the_window_covers_the_motion_clips_and_the_minutes_before():
    clips = [
        _clip("18:00:00", "18:00:30", "CrossLineDetection"),
        _clip("14:00:00", "14:00:30"),
        _clip("12:00:00", "12:00:30"),
        _clip("09:00:00", "09:00:30", HUMAN),
        {"Events": ["VideoMotion"], "StartTime": "?", "EndTime": "?"},
    ]

    assert smart_motion_window(clips) == (_at("08:55:00"), _at("14:00:30"))


# --- when they came into view ------------------------------------------------------


@pytest.mark.parametrize("events", [("VideoMotion",), (HUMAN,), (HUMAN, "VideoMotion")])
def test_a_clip_starts_when_the_person_came_into_view(events):
    # The times are the ones a DHI-NVR5216 is reported to give.
    clip = _clip("09:15:12", "09:15:53", *events)

    name_motion_clips([clip], [_seen("09:15:01", "09:15:23")])

    assert clip["SeenFrom"] == _at("09:15:01")
    assert clip["StartTime"] == _at("09:15:12")
    assert _clip_title(clip).startswith("09:15:01 - 09:15:53  Event: person")


@pytest.mark.parametrize(
    ("detections", "seen_from"),
    [
        # Seen first by the earliest of them.
        ([_seen("11:59:55", "12:00:09"), _seen("11:59:50", "12:00:05")], "11:59:50"),
        ([_seen("11:59:45", "12:00:05")], "11:59:45"),
        # In view long before, so the clip did not open late on them.
        ([_seen("11:59:44", "12:00:05")], None),
        # A later one still counts.
        ([_seen("11:30:00", "12:00:05"), _seen("11:59:52", "12:00:09")], "11:59:52"),
        # Not before the clip, or not in it.
        ([_seen("12:00:00", "12:00:05")], None),
        ([_seen("12:00:03", "12:00:05")], None),
        ([_seen("11:59:50", "12:00:00")], None),
        ([_seen("11:59:50", "11:59:58")], None),
        # Something else than the clip says it is of.
        ([_seen("11:59:50", "12:00:05", "smdTypeVehicle")], None),
        ([], None),
    ],
)
def test_how_early_a_clip_starts(detections, seen_from):
    clip = _clip("12:00:00", "12:00:30", HUMAN)

    name_motion_clips([clip], detections)

    assert clip.get("SeenFrom") == (seen_from and _at(seen_from))


@pytest.mark.parametrize(
    ("ended", "seen_from"),
    [("11:59:40", "11:59:50"), ("11:59:55", "11:59:55"), ("12:00:00", None)],
)
def test_a_clip_does_not_start_inside_the_one_before(ended, seen_from):
    clip = _clip("12:00:00", "12:00:30")
    earlier = _clip("11:59:20", ended)

    name_motion_clips([clip, earlier], [_seen("11:59:50", "12:00:05")])

    assert clip.get("SeenFrom") == (seen_from and _at(seen_from))
    assert "SeenFrom" not in earlier


@pytest.mark.parametrize(
    ("known_from", "seen_from"),
    [
        ("11:59:40", "11:59:50"),
        ("11:59:55", "11:59:55"),
        ("12:00:00", None),
        ("12:00:10", None),
    ],
)
def test_a_clip_does_not_start_before_the_list_does(known_from, seen_from):
    clip = _clip("12:00:00", "12:00:30")

    name_motion_clips([clip], [_seen("11:59:50", "12:00:05")], _at(known_from))

    assert clip.get("SeenFrom") == (seen_from and _at(seen_from))


# --- the recorder's list, over RPC2 ------------------------------------------------


def _finder(*pages, start=None):
    answers = iter(pages)
    return _rpc2_client(
        {
            "SmdDataFinder.startFind": start
            or {"result": True, "params": {"Count": 9, "Token": 11}},
            "SmdDataFinder.doFind": lambda: next(answers),
            "SmdDataFinder.stopFind": {"result": True},
        }
    )


def _page(*infos):
    return {"result": True, "params": {"SmdInfo": list(infos)}}


async def test_the_list_is_read_a_page_at_a_time_to_its_end():
    one, two, three = (_seen("12:00:0%d" % n, "12:00:09") for n in (1, 2, 3))
    rpc2 = _finder(_page(one, two), _page(three), PAST_THE_END)

    found = await rpc2.async_find_smart_motion(3, "from", "to")

    assert found == [one, two, three]
    ask = {"Token": 11, "Count": 100}
    assert rpc2._session.calls == [
        (
            "SmdDataFinder.startFind",
            None,
            {
                "Condition": {
                    "StartTime": "from",
                    "EndTime": "to",
                    "Order": "descOrder",
                    "SmdType": ["smdTypeHuman", "smdTypeVehicle"],
                    "Channels": [3],
                }
            },
        ),
        ("SmdDataFinder.doFind", None, {**ask, "Offset": 0}),
        ("SmdDataFinder.doFind", None, {**ask, "Offset": 2}),
        ("SmdDataFinder.doFind", None, {**ask, "Offset": 3}),
        ("SmdDataFinder.stopFind", None, {"Token": 11}),
    ]


async def test_a_day_with_nobody_is_an_empty_list():
    rpc2 = _finder(EMPTY_PAGE)

    assert await rpc2.async_find_smart_motion(3, "from", "to") == []
    assert rpc2._session.methods[-1] == "SmdDataFinder.stopFind"


async def test_a_refused_first_page_is_raised_and_the_search_is_ended():
    rpc2 = _finder(PAST_THE_END)

    with pytest.raises(Rpc2MethodRefused):
        await rpc2.async_find_smart_motion(3, "from", "to")
    assert rpc2._session.methods[-1] == "SmdDataFinder.stopFind"


async def test_a_device_without_the_list_is_asked_once():
    rpc2 = _finder(start={"result": False, "error": {"code": 285278249}})

    with pytest.raises(Rpc2MethodRefused):
        await rpc2.async_find_smart_motion(3, "from", "to")
    assert rpc2._session.methods == ["SmdDataFinder.startFind"]


async def test_an_answer_with_no_token_is_not_searched():
    rpc2 = _finder(start={"result": True})

    with pytest.raises(ConnectionError, match="gave no token"):
        await rpc2.async_find_smart_motion(3, "from", "to")
    assert rpc2._session.methods == ["SmdDataFinder.startFind"]


async def test_another_channels_entries_are_left_out():
    mine, other = _seen("12:00:01", "12:00:02"), _seen(
        "12:00:01", "12:00:02", channel=2
    )
    rpc2 = _finder(_page(other, mine, "junk"), EMPTY_PAGE)

    assert await rpc2.async_find_smart_motion(3, "from", "to") == [mine]


async def test_a_list_that_never_ends_is_stopped(monkeypatch):
    monkeypatch.setattr(rpc2_module, "FIND_DETECTIONS_MAX", 3)
    page = _page(_seen("12:00:01", "12:00:02"), _seen("12:00:03", "12:00:04"))
    rpc2 = _finder(page, page, page)

    assert len(await rpc2.async_find_smart_motion(3, "from", "to")) == 4
    assert rpc2._session.methods.count("SmdDataFinder.doFind") == 2


# --- the clips a user browses ------------------------------------------------------


class _Recorder:
    """The RPC2 login the client makes: its clips, and its list or an error."""

    def __init__(self, clips, detections):
        self.clips = clips
        self.detections = detections
        self.calls = []

    async def async_find_recordings(self, *args):
        self.calls.append("clips")
        return self.clips

    async def async_find_smart_motion(self, *args):
        self.calls.append(("smart motion",) + args)
        if isinstance(self.detections, Exception):
            raise self.detections
        if self.detections is None:
            await asyncio.Event().wait()
        return self.detections

    async def logout(self):
        self.calls.append("logout")


async def _browse(monkeypatch, recorder):
    logins = []
    monkeypatch.setattr(
        client_module, "DahuaRpc2Client", lambda *a, **k: logins.append(1) or recorder
    )
    monkeypatch.setattr(DahuaClient, "_rpc2_session", lambda self: object())
    client = DahuaClient("u", "p", "nvr", 80, 554, object())
    records = await client.async_find_recordings(3, "s", "e")
    assert logins == [1]
    return [_clip_title(record) for record in records]


async def test_a_motion_clip_is_listed_as_a_person_on_the_same_login(monkeypatch):
    recorder = _Recorder(
        [_clip("12:00:00", "12:00:30")], [_seen("12:00:05", "12:00:15")]
    )

    assert await _browse(monkeypatch, recorder) == [
        "12:00:00 - 12:00:30  Event: person"
    ]
    assert recorder.calls == [
        "clips",
        ("smart motion", 3, _at("11:55:00"), _at("12:00:30")),
        "logout",
    ]


class _TwoDays(_Recorder):
    """A recorder that lists what lies in the times it is asked about."""

    async def async_find_recordings(self, channel, start, end, max_results):
        found = [c for c in self.clips if start <= c["StartTime"] <= end]
        return copy.deepcopy(found[-max_results:])


def _between(record, start, end):
    return {**record, "StartTime": start, "EndTime": end}


async def _list(monkeypatch, recorder, day, **limit):
    monkeypatch.setattr(client_module, "DahuaRpc2Client", lambda *a, **k: recorder)
    monkeypatch.setattr(DahuaClient, "_rpc2_session", lambda self: object())
    client = DahuaClient("u", "p", "nvr", 80, 554, object())
    records = await client.async_find_recordings(
        3, day + " 00:00:00", day + " 23:59:59", **limit
    )
    return [_plays_from(record) for record in records]


async def test_a_day_does_not_begin_with_the_end_of_the_day_before(monkeypatch):
    first, second = "2026-12-28", "2026-12-29"
    recorder = _TwoDays(
        [
            _between(_clip("", ""), first + " 23:59:20", first + " 23:59:59"),
            _between(_clip("", ""), second + " 00:00:05", second + " 00:00:30"),
        ],
        [_between(_seen("", ""), first + " 23:59:55", second + " 00:00:12")],
    )

    assert await _list(monkeypatch, recorder, first) == [first + " 23:59:20"]
    assert await _list(monkeypatch, recorder, second) == [second + " 00:00:00"]


@pytest.mark.parametrize(
    ("limit", "starts"),
    [
        # All three listed: the second is held back by the first, the third is not.
        (4, ["12:00:00", "12:00:30", "12:01:10"]),
        # Cut: the clip before the first one left is not in the list.
        (2, ["12:00:35", "12:01:10"]),
        (1, ["12:01:20"]),
    ],
)
async def test_the_first_clip_of_a_cut_list_starts_where_it_did(
    monkeypatch, limit, starts
):
    recorder = _TwoDays(
        [
            _clip("12:00:00", "12:00:30"),
            _clip("12:00:35", "12:00:50"),
            _clip("12:01:20", "12:01:40"),
        ],
        [_seen("12:00:25", "12:00:40"), _seen("12:01:10", "12:01:30")],
    )

    played = await _list(monkeypatch, recorder, "2026-12-28", max_results=limit)

    assert played == [_at(start) for start in starts]


async def test_a_recorder_with_no_motion_clips_is_asked_nothing_new(monkeypatch):
    recorder = _Recorder([_clip("12:00:00", "12:00:30", "CrossLineDetection")], [])

    await _browse(monkeypatch, recorder)

    assert recorder.calls == ["clips", "logout"]


@pytest.mark.parametrize(
    "trouble",
    [
        Rpc2MethodRefused("no such list", code=285278249, message="", method="x"),
        ConnectionError("gone"),
        None,  # never answers
    ],
)
async def test_the_clips_are_listed_whatever_becomes_of_the_names(
    monkeypatch, caplog, trouble
):
    monkeypatch.setattr(client_module, "SMART_MOTION_TIMEOUT_SECONDS", 0.05)
    recorder = _Recorder([_clip("12:00:00", "12:00:30")], trouble)

    with caplog.at_level(logging.DEBUG, logger=client_module.__name__):
        assert await _browse(monkeypatch, recorder) == [
            "12:00:00 - 12:00:30  Event: motion"
        ]
    assert recorder.calls[-1] == "logout"
    (line,) = [r for r in caplog.records if "keep that name" in r.getMessage()]
    assert line.levelno == logging.DEBUG


class _Stalling(DahuaRpc2Client):
    """The real search, on a recorder that lists its clips and then goes quiet."""

    def __init__(self):
        super().__init__("u", "p", "nvr", 80, 554, None)
        self._session_id = "s1"
        self.methods = []
        self.stopping = asyncio.Event()

    async def request(self, method, **kwargs):
        self.methods.append(method)
        if method == "SmdDataFinder.startFind":
            return {"result": True, "params": {"Token": 11}}
        if method == "SmdDataFinder.stopFind":
            self.stopping.set()
        await asyncio.Event().wait()

    async def async_find_recordings(self, *args):
        return [_clip("12:00:00", "12:00:30")]

    async def logout(self):
        self.methods.append("logout")


ASKED = ["SmdDataFinder.startFind", "SmdDataFinder.doFind", "SmdDataFinder.stopFind"]


async def test_a_recorder_that_goes_quiet_does_not_hold_up_the_clips(monkeypatch):
    # The lookup's own limit is spent by the time the search is ended, so ending
    # it needs one too.
    monkeypatch.setattr(client_module, "SMART_MOTION_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(rpc2_module, "STOP_DETECTIONS_TIMEOUT_SECONDS", 0.05)
    recorder = _Stalling()

    async with asyncio.timeout(3):
        titles = await _browse(monkeypatch, recorder)

    assert titles == ["12:00:00 - 12:00:30  Event: motion"]
    assert recorder.methods == [*ASKED, "logout"]


async def test_a_browse_that_is_called_off_stays_called_off(monkeypatch):
    monkeypatch.setattr(client_module, "SMART_MOTION_TIMEOUT_SECONDS", 0.05)
    recorder = _Stalling()
    browse = asyncio.create_task(_browse(monkeypatch, recorder))
    async with asyncio.timeout(3):
        await recorder.stopping.wait()

        browse.cancel()

        with pytest.raises(asyncio.CancelledError):
            await browse
    assert recorder.methods == [*ASKED, "logout"]


async def test_calling_off_the_end_of_a_finished_search_is_not_lost():
    recorder = _Stalling()

    async def answers(method, **kwargs):
        if method == "SmdDataFinder.doFind":
            return EMPTY_PAGE
        return await _Stalling.request(recorder, method, **kwargs)

    recorder.request = answers
    search = asyncio.create_task(recorder.async_find_smart_motion(3, "from", "to"))
    async with asyncio.timeout(3):
        await recorder.stopping.wait()

        search.cancel()

        with pytest.raises(asyncio.CancelledError):
            await search
