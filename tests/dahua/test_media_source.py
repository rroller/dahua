"""Browsing and playing a recorder's recordings (#472).

The tree is camera -> day -> clip; resolving a clip builds the RTSP cam/playback
url and hands it to Home Assistant's stream component for HLS. The device calls
are faked, and create_stream is patched, so these exercise the platform's own
decisions: the tree it builds, the identifier it round-trips, the channel it
plays, and that the credentialled url never reaches a title or identifier.
"""

import dataclasses
import types

import pytest
from homeassistant.components.media_player import BrowseError
from homeassistant.components.stream import ATTR_SETTINGS, STREAM_OPTIONS_SCHEMA
from homeassistant.components.stream import DOMAIN as STREAM_DOMAIN
from homeassistant.components.stream.core import STREAM_SETTINGS_NON_LL_HLS

from custom_components.dahua import media_source as ms
from custom_components.dahua.media_source import (
    DAYS_LISTED,
    DahuaMediaSource,
    _clip_title,
    _to_underscore,
)

from custom_components.dahua.rpc2 import Rpc2MethodRefused

R1 = {
    "StartTime": "2026-10-04 12:00:00",
    "EndTime": "2026-10-04 13:00:00",
    "FilePath": "/mnt/dvr/a.dav",
    "Flags": ["Timing"],
}
R2 = {
    "StartTime": "2026-10-04 13:00:00",
    "EndTime": "2026-10-04 14:00:00",
    "FilePath": "/mnt/dvr/b.dav",
    "Flags": ["Event"],
}

SECRET = "SECRETPASS"


class _Client:
    def __init__(self, records, channel_number):
        self._records = records
        self._channel_number = channel_number
        self.find_calls = []

    async def async_find_recordings(self, channel, start, end, max_results=200):
        self.find_calls.append((channel, start, end))
        self.asked_for = max_results
        return self._records

    def get_rtsp_playback_url(self, channel_number, start, end):
        return "rtsp://u:%s@h:554/cam/playback?channel=%s&starttime=%s&endtime=%s" % (
            SECRET,
            channel_number,
            start,
            end,
        )


class _Coord:
    def __init__(
        self,
        channel=0,
        name="Front Door",
        no_video=False,
        records=None,
        channel_number=None,
    ):
        self._channel = channel
        self._name = name
        self._no_video = no_video
        # Default to something other than channel+1 so a test can prove the
        # resolve plays get_channel_number(), not a blind +1.
        self._channel_number = 1 if channel_number is None else channel_number
        self.client = _Client(records or [], self._channel_number)

    def is_indoor_monitor_without_video(self):
        return self._no_video

    def get_channel(self):
        return self._channel

    def get_device_name(self):
        return self._name

    def get_channel_number(self):
        return self._channel_number


class _Entry:
    def __init__(self, entry_id, coords):
        self.entry_id = entry_id
        self.runtime_data = {c.get_channel(): c for c in coords}


class _ConfigEntries:
    def __init__(self, entries):
        self._entries = {e.entry_id: e for e in entries}

    def async_loaded_entries(self, domain):
        return list(self._entries.values())

    def async_get_entry(self, entry_id):
        return self._entries.get(entry_id)


class _Hass:
    def __init__(self, *entries, ll_hls=True):
        self.config_entries = _ConfigEntries(entries)
        # What Home Assistant holds once `stream:` is set up, with `ll_hls` as given.
        self.data = {
            STREAM_DOMAIN: {
                ATTR_SETTINGS: dataclasses.replace(
                    STREAM_SETTINGS_NON_LL_HLS, ll_hls=ll_hls
                )
            }
        }


def _item(identifier):
    return types.SimpleNamespace(identifier=identifier)


# --- pure helpers -----------------------------------------------------------


def test_to_underscore_is_the_cam_playback_time_form():
    assert _to_underscore("2026-10-04 12:00:00") == "2026_10_04_12_00_00"


def test_clip_title_names_the_span_and_the_kind():
    assert _clip_title(R1) == "12:00:00 - 13:00:00  Continuous"
    assert _clip_title(R2) == "13:00:00 - 14:00:00  Event"
    assert _clip_title({"StartTime": "d 01:00:00", "EndTime": "d 02:00:00"}) == (
        "01:00:00 - 02:00:00"
    )


@pytest.mark.parametrize(
    "events,shown",
    [
        # The two a DHI-NVR5464 was seen to give.
        (["CrossLineDetection"], "Event: line crossing"),
        (["CrossRegionDetection"], "Event: region crossing"),
        (["SmartMotionHuman"], "Event: person"),
        (["SmartMotionVehicle"], "Event: vehicle"),
        (["VideoMotion"], "Event: motion"),
        # A code nobody has named is still worth more than "Event" alone.
        (["LeftDetection"], "Event: left detection"),
        (["_DoorFace_"], "Event: door face"),
        # More than one, and the same one twice.
        (["SmartMotionHuman", "VideoMotion"], "Event: person, motion"),
        (["VideoMotion", "VideoMotion"], "Event: motion"),
        # Nothing usable leaves the title as it was.
        ([], "Event"),
        (None, "Event"),
        ([""], "Event"),
        ([None, 3], "Event"),
        ("VideoMotion", "Event"),
    ],
)
def test_an_event_clip_says_what_it_was_for(events, shown):
    """#1316: a day of clips all called "Event" does not say which to open."""
    assert _clip_title({**R2, "Events": events}) == "13:00:00 - 14:00:00  " + shown


def test_the_event_is_shown_where_no_kind_was_given():
    record = {**R2, "Flags": [], "Events": ["SmartMotionHuman"]}

    assert _clip_title(record) == "13:00:00 - 14:00:00  person"


def test_a_continuous_clip_keeps_its_name():
    assert _clip_title({**R1, "Events": []}) == "12:00:00 - 13:00:00  Continuous"


# --- browse -----------------------------------------------------------------


async def test_root_lists_cameras_and_skips_an_indoor_monitor():
    entry = _Entry(
        "e1",
        [
            _Coord(channel=0, name="Front Door"),
            _Coord(channel=1, name="VTH", no_video=True),
        ],
    )
    source = DahuaMediaSource(_Hass(entry))

    root = await source.async_browse_media(_item(None))

    assert [child.title for child in root.children] == ["Front Door"]
    assert root.children[0].identifier == "CAM|e1|0"
    assert root.children[0].can_expand is True
    assert root.children[0].can_play is False


async def test_a_camera_lists_the_last_days_newest_first_without_querying():
    coord = _Coord(channel=0)
    source = DahuaMediaSource(_Hass(_Entry("e1", [coord])))

    days = await source.async_browse_media(_item("CAM|e1|0"))

    assert len(days.children) == DAYS_LISTED
    # Listed blind: not a single find was made to build the day list.
    assert coord.client.find_calls == []
    titles = [child.title for child in days.children]
    assert titles == sorted(titles, reverse=True)  # newest day first
    assert days.children[0].identifier == "DAY|e1|0|%s" % titles[0]


async def test_a_day_lists_clips_from_the_finder():
    coord = _Coord(channel=0, records=[R1, R2])
    source = DahuaMediaSource(_Hass(_Entry("e1", [coord])))

    clips = await source.async_browse_media(_item("DAY|e1|0|2026-10-04"))

    assert coord.client.find_calls == [
        (0, "2026-10-04 00:00:00", "2026-10-04 23:59:59")
    ]
    # The whole day, not the finder's default of 200 files (#1265).
    assert coord.client.asked_for == 3000
    assert [child.title for child in clips.children] == [
        "12:00:00 - 13:00:00  Continuous",
        "13:00:00 - 14:00:00  Event",
    ]
    first = clips.children[0]
    assert first.identifier == "FILE|e1|0|2026_10_04_12_00_00|2026_10_04_13_00_00"
    assert first.can_play is True
    assert first.can_expand is False


async def test_a_day_lists_each_playable_clip_once():
    """#1324: two files can give the browser the same clip identifier."""
    other_file = {**R2, "FilePath": "/mnt/dvr/c.dav"}
    shorter = {**R2, "EndTime": "2026-10-04 13:59:59"}
    earlier = {**R2, "StartTime": "2026-10-04 12:59:59"}
    joined = {**R2, "FilePath": "/mnt/dvr/d.dav", "SeenFrom": earlier["StartTime"]}
    coord = _Coord(records=[R2, shorter, other_file, joined, earlier])
    source = DahuaMediaSource(_Hass(_Entry("e1", [coord])))

    clips = await source.async_browse_media(_item("DAY|e1|0|2026-10-04"))

    assert [child.identifier for child in clips.children] == [
        "FILE|e1|0|2026_10_04_13_00_00|2026_10_04_14_00_00",
        "FILE|e1|0|2026_10_04_13_00_00|2026_10_04_13_59_59",
        "FILE|e1|0|2026_10_04_12_59_59|2026_10_04_14_00_00|JOIN",
        "FILE|e1|0|2026_10_04_12_59_59|2026_10_04_14_00_00",
    ]


async def test_a_day_is_cached_so_a_re_browse_does_not_re_query():
    coord = _Coord(channel=0, records=[R1])
    source = DahuaMediaSource(_Hass(_Entry("e1", [coord])))

    await source.async_browse_media(_item("DAY|e1|0|2026-10-04"))
    await source.async_browse_media(_item("DAY|e1|0|2026-10-04"))

    assert len(coord.client.find_calls) == 1


async def test_no_credential_reaches_a_browse_title_or_identifier():
    coord = _Coord(channel=0, records=[R1, R2])
    source = DahuaMediaSource(_Hass(_Entry("e1", [coord])))

    root = await source.async_browse_media(_item(None))
    days = await source.async_browse_media(_item("CAM|e1|0"))
    clips = await source.async_browse_media(_item("DAY|e1|0|2026-10-04"))

    for node in (root, days, clips):
        for child in node.children:
            assert SECRET not in (child.identifier or "")
            assert SECRET not in child.title


# --- resolve ----------------------------------------------------------------


def _patch_stream(monkeypatch):
    """Replace create_stream with a recorder and return it."""
    captured = {}

    stream = object()

    def fake_create_stream(hass, url, options, settings):
        captured["url"] = url
        captured["options"] = options
        return stream

    def fake_play_clip(hass, played):
        captured["played"] = played is stream
        return "/api/dahua/clip/TOKEN/playlist.m3u8"

    monkeypatch.setattr(ms, "create_stream", fake_create_stream)
    monkeypatch.setattr(ms, "async_play_clip", fake_play_clip)
    monkeypatch.setattr(ms, "DynamicStreamSettings", lambda: object())
    return captured


async def test_resolving_a_clip_plays_the_channel_number_over_hls(monkeypatch):
    captured = _patch_stream(monkeypatch)
    # channel index 0 but detected channel number 5: a blind +1 would play the
    # wrong camera, which is the regression the auto-detect option exists for.
    coord = _Coord(channel=0, channel_number=5)
    source = DahuaMediaSource(_Hass(_Entry("e1", [coord])))

    media = await source.async_resolve_media(
        _item("FILE|e1|0|2026_10_04_12_00_00|2026_10_04_13_00_00")
    )

    assert "channel=5" in captured["url"]
    assert "starttime=2026_10_04_12_00_00" in captured["url"]
    assert captured["url"].endswith("endtime=2026_10_04_13_00_01")
    # What becomes of it is in test_a_clip_is_played_as_a_clip.py.
    assert captured["played"] is True
    assert media.url == "/api/dahua/clip/TOKEN/playlist.m3u8"
    # The exact string the media-browser dialog matches to use its hls.js player;
    # the other HLS spelling falls back to a <video> that Chromium cannot play.
    assert media.mime_type == "application/x-mpegURL"


@pytest.mark.parametrize(
    "end,asked",
    [
        ("2026_10_04_12_00_03", "2026_10_04_12_00_04"),
        ("2026_10_04_23_59_59", "2026_10_05_00_00_00"),
        ("2026_12_31_23_59_59", "2027_01_01_00_00_00"),
        # Not a time anybody can add to, so the recorder is asked as before.
        ("2026_10_04", "2026_10_04"),
        ("", ""),
    ],
)
async def test_a_clip_is_asked_for_past_its_end(monkeypatch, end, asked):
    """#1316: Home Assistant drops what follows the last whole part."""
    captured = _patch_stream(monkeypatch)
    source = DahuaMediaSource(_Hass(_Entry("e1", [_Coord()])))

    await source.async_resolve_media(_item("FILE|e1|0|2026_10_04_12_00_00|" + end))

    assert "starttime=2026_10_04_12_00_00&" in captured["url"]
    assert captured["url"].endswith("&endtime=" + asked)


async def test_a_clip_is_asked_for_further_past_its_end_without_parts(monkeypatch):
    """With `ll_hls` off, what follows the last keyframe is dropped, not the last part."""
    captured = _patch_stream(monkeypatch)
    source = DahuaMediaSource(_Hass(_Entry("e1", [_Coord()]), ll_hls=False))

    await source.async_resolve_media(
        _item("FILE|e1|0|2026_10_04_12_00_00|2026_10_04_12_00_03")
    )

    assert captured["url"].endswith("&endtime=2026_10_04_12_00_13")


def test_the_setting_home_assistant_keeps_for_no_parts_asks_the_longer_way():
    """Home Assistant's own object for `ll_hls: false`, as its setup stores it."""
    hass = types.SimpleNamespace(
        data={STREAM_DOMAIN: {ATTR_SETTINGS: STREAM_SETTINGS_NON_LL_HLS}}
    )

    assert ms._run_on_seconds(hass) == 10


def test_a_clip_is_asked_for_the_longer_way_when_the_setting_cannot_be_read():
    """Too much is a few seconds of extra video. Too little is an empty player."""
    assert ms._run_on_seconds(types.SimpleNamespace(data={})) == 10


async def test_the_list_still_shows_when_the_clip_really_ended():
    record = {**R2, "EndTime": "2026-10-04 13:00:03"}
    source = DahuaMediaSource(_Hass(_Entry("e1", [_Coord(records=[record])])))

    day = await source.async_browse_media(_item("DAY|e1|0|2026-10-04"))

    assert day.children[0].title == "13:00:00 - 13:00:03  Event"
    assert day.children[0].identifier.endswith("|2026_10_04_13_00_03")


@pytest.mark.parametrize(
    "seen_from,ending,options",
    [
        # From the recording before, so across the join between the two.
        (
            "2026-10-04 12:59:50",
            "|2026_10_04_12_59_50|2026_10_04_14_00_00|JOIN",
            {"use_wallclock_as_timestamps": True},
        ),
        # In view from the very start of the clip, so there is no join.
        ("2026-10-04 13:00:00", "|2026_10_04_13_00_00|2026_10_04_14_00_00", {}),
        (None, "|2026_10_04_13_00_00|2026_10_04_14_00_00", {}),
    ],
)
async def test_only_a_clip_that_crosses_a_join_is_timed_as_it_arrives(
    monkeypatch, seen_from, ending, options
):
    """#1316: a recorder's times step back at a join, and a second was skipped."""
    captured = _patch_stream(monkeypatch)
    record = {**R2, "SeenFrom": seen_from} if seen_from else R2
    source = DahuaMediaSource(_Hass(_Entry("e1", [_Coord(records=[record])])))

    day = await source.async_browse_media(_item("DAY|e1|0|2026-10-04"))
    chosen = day.children[0].identifier
    await source.async_resolve_media(_item(chosen))

    assert chosen == "FILE|e1|0" + ending
    assert captured["options"] == options
    # Home Assistant refuses a setting it does not know, and the clip with it.
    STREAM_OPTIONS_SCHEMA(captured["options"])
    start = (seen_from or "2026-10-04 13:00:00").translate(str.maketrans("- :", "___"))
    assert "starttime={0}&".format(start) in captured["url"]
    assert captured["url"].endswith("&endtime=2026_10_04_14_00_01")


@pytest.mark.parametrize("extra", ["|", "|OTHER", "|JOIN|", "|JOIN|JOIN"])
async def test_a_clip_with_anything_else_after_it_is_not_known(monkeypatch, extra):
    captured = _patch_stream(monkeypatch)
    source = DahuaMediaSource(_Hass(_Entry("e1", [_Coord()])))

    from homeassistant.components.media_source import Unresolvable

    with pytest.raises(Unresolvable):
        await source.async_resolve_media(
            _item("FILE|e1|0|2026_10_04_12_00_00|2026_10_04_13_00_00" + extra)
        )
    assert captured == {}


async def test_resolve_rejects_a_non_file_identifier(monkeypatch):
    _patch_stream(monkeypatch)
    source = DahuaMediaSource(_Hass(_Entry("e1", [_Coord()])))

    from homeassistant.components.media_source import Unresolvable

    with pytest.raises(Unresolvable):
        await source.async_resolve_media(_item("DAY|e1|0|2026-10-04"))


async def test_resolve_on_an_unloaded_device_is_unresolvable(monkeypatch):
    _patch_stream(monkeypatch)
    source = DahuaMediaSource(_Hass())  # no entries loaded

    from homeassistant.components.media_source import Unresolvable

    with pytest.raises(Unresolvable):
        await source.async_resolve_media(
            _item("FILE|gone|0|2026_10_04_12_00_00|2026_10_04_13_00_00")
        )


async def test_a_refusal_is_said_in_the_browser_and_not_remembered():
    """Any other error is "Unknown error" in the browser (#1283)."""
    coord = _Coord(records=[R1])
    listed = coord.client.async_find_recordings

    async def refused(*_args, **_kwargs):
        raise Rpc2MethodRefused("findNextFile returned result=false (code=7)", code=7)

    source = DahuaMediaSource(_Hass(_Entry("e1", [coord])))
    coord.client.async_find_recordings = refused
    with pytest.raises(BrowseError, match="would not list its recordings.*code=7"):
        await source.async_browse_media(_item("DAY|e1|0|2026-10-04"))

    coord.client.async_find_recordings = listed
    day = await source.async_browse_media(_item("DAY|e1|0|2026-10-04"))
    assert len(day.children) == 1
