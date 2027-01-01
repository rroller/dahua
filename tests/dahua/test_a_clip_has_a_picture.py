"""A recorded clip is listed with a picture of what it holds (#1316).

Measured on a DHI-NVR5464: the finder that lists a day's clips lists a still
picture for every second of them when asked for `jpg`, and `RPC_Loadfile` hands
one over. So a clip's thumbnail is the first picture at or after its start, made
small, and a device that keeps no pictures gets no thumbnails rather than a day
of empty tiles.

Three layers, each with the device faked at its own edge: the browser decides
whether a clip gets a picture and what path serves it, the view finds, fetches
and shrinks one, and the client shares one login among the lookups a screen of
clips makes at once.
"""

import asyncio
import io
import types

import aiohttp
import pytest
from homeassistant.setup import async_setup_component
from PIL import Image
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dahua import client as client_module
from custom_components.dahua import clip_thumbnail as ct
from custom_components.dahua.client import (
    CLIP_STILLS_PER_LOOKUP,
    DahuaClient,
    ResponseTooLarge,
)
from custom_components.dahua.clip_thumbnail import (
    DATA_THUMBNAILS,
    STILLS_TRIED,
    THUMBNAIL_PIXELS,
    scaled_jpeg,
    still_window,
    stills_in_order,
    thumbnail_url,
)
from custom_components.dahua.const import DOMAIN
from custom_components.dahua.media_source import DahuaMediaSource
from custom_components.dahua.rpc2 import Rpc2MethodRefused

from .test_media_source import _Coord, _Entry, _Hass, _item
from .test_rpc2_find_recordings import _client as _rpc2_client

# As the recorder lists them: the name carries the time, and the brackets are
# what has to survive the trip back to it.
P40 = "/mnt/dvr/2026-12-27/3/dav/07/0/2/62756/07.02.40-07.02.40[R][0@0][0].jpg"
P41 = "/mnt/dvr/2026-12-27/3/dav/07/0/2/62756/07.02.41-07.02.41[R][0@0][0].jpg"
P42 = "/mnt/dvr/2026-12-27/3/dav/07/0/2/62756/07.02.42-07.02.42[R][0@0][0].jpg"
P43 = "/mnt/dvr/2026-12-27/3/dav/07/0/2/62756/07.02.43-07.02.43[R][0@0][0].jpg"


def _still(path, second):
    stamp = "2026-12-27 07:02:{0}".format(second)
    return {"FilePath": path, "StartTime": stamp, "EndTime": stamp, "Type": "jpg"}


S40, S41, S42, S43 = (
    _still(P40, "40"),
    _still(P41, "41"),
    _still(P42, "42"),
    _still(P43, "43"),
)

CLIP_NEW = {
    "StartTime": "2026-12-27 07:02:40",
    "EndTime": "2026-12-27 07:02:52",
    "Flags": ["Event"],
    "Events": ["CrossLineDetection"],
}
CLIP_OLD = {
    "StartTime": "2026-12-27 06:00:00",
    "EndTime": "2026-12-27 07:00:00",
    "Flags": ["Timing"],
}


def _jpeg(width=2688, height=1520, colour=(40, 120, 200)):
    out = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(out, "JPEG", quality=90)
    return out.getvalue()


def _size(body):
    with Image.open(io.BytesIO(body)) as image:
        image.load()
        return image.size


def _colour(body):
    with Image.open(io.BytesIO(body)) as image:
        return image.convert("RGB").getpixel((5, 5))


def _near(colour, wanted):
    return all(abs(a - b) < 12 for a, b in zip(colour, wanted))


# --- the times looked between ------------------------------------------------


def test_a_clip_is_looked_at_from_its_start():
    assert still_window("2026_12_27_07_02_40", "2026_12_27_07_02_52") == (
        "2026-12-27 07:02:40",
        "2026-12-27 07:02:52",
    )


def test_an_hour_of_recording_is_not_an_hour_of_pictures():
    assert still_window("2026_12_27_06_00_00", "2026_12_27_07_00_00") == (
        "2026-12-27 06:00:00",
        "2026-12-27 06:00:15",
    )


def test_a_clip_of_exactly_the_limit_is_looked_at_whole():
    assert still_window("2026_12_27_06_00_00", "2026_12_27_06_00_15") == (
        "2026-12-27 06:00:00",
        "2026-12-27 06:00:15",
    )


def test_what_goes_to_the_device_is_written_out_again_not_passed_on():
    """A time with its zeros left off is still that time, in the device's form."""
    assert still_window("2026_12_27_7_2_40", "2026_12_27_7_2_52") == (
        "2026-12-27 07:02:40",
        "2026-12-27 07:02:52",
    )


def test_a_clip_that_crosses_midnight_keeps_its_dates():
    assert still_window("2026_12_31_23_59_55", "2027_01_01_00_00_30") == (
        "2026-12-31 23:59:55",
        "2027-01-01 00:00:10",
    )


@pytest.mark.parametrize(
    "start,end",
    [
        # Not times.
        ("", ""),
        ("now", "2026_12_27_07_02_52"),
        ("2026_12_27_07_02_40", "later"),
        # The device's own form, which a path would have to escape.
        ("2026-12-27 07:02:40", "2026-12-27 07:02:52"),
        # Shaped like a time and not one.
        ("2026_13_27_07_02_40", "2026_13_27_07_02_52"),
        ("2026_12_27_25_02_40", "2026_12_27_25_02_52"),
        # More than a time.
        ("2026_12_27_07_02_40x", "2026_12_27_07_02_52"),
        ("2026_12_27_07_02_40", "2026_12_27_07_02_52/../x"),
        # The end before the start.
        ("2026_12_27_07_02_52", "2026_12_27_07_02_40"),
    ],
)
def test_what_is_not_two_times_in_order_is_not_looked_for(start, end):
    assert still_window(start, end) is None


# --- which picture -----------------------------------------------------------


def test_the_earliest_picture_comes_first_whatever_order_they_were_listed_in():
    # The finder hands them over newest first.
    assert stills_in_order([S42, S41, S40]) == [P40, P41, P42]


def test_a_picture_listed_twice_is_tried_once():
    assert stills_in_order([S41, S40, S41]) == [P40, P41]


@pytest.mark.parametrize(
    "junk",
    [
        None,
        "a path",
        {},
        {"StartTime": "2026-12-27 07:02:40"},
        {"FilePath": None, "StartTime": "2026-12-27 07:02:40"},
        {"FilePath": 7, "StartTime": "2026-12-27 07:02:40"},
        {"FilePath": "", "StartTime": "2026-12-27 07:02:40"},
        # Something that is not a path on the device.
        {"FilePath": "http://elsewhere/x.jpg", "StartTime": "2026-12-27 07:02:40"},
        {"FilePath": "mnt/dvr/x.jpg", "StartTime": "2026-12-27 07:02:40"},
    ],
)
def test_a_record_with_no_path_on_the_device_is_left_out(junk):
    assert stills_in_order([junk, S40]) == [P40]
    assert stills_in_order([junk]) == []


def test_a_record_with_no_time_is_still_a_picture():
    assert stills_in_order([{"FilePath": P40}]) == [P40]


# --- making it small ---------------------------------------------------------


def test_a_main_stream_picture_is_made_small():
    big = _jpeg()

    small = scaled_jpeg(big)

    assert _size(small) == (480, 271)
    assert len(small) < len(big) / 4
    assert _near(_colour(small), (40, 120, 200))


def test_a_tall_picture_is_bounded_by_its_height():
    assert _size(scaled_jpeg(_jpeg(1520, 2688))) == (271, 480)


def test_a_picture_already_small_is_not_made_larger():
    assert _size(scaled_jpeg(_jpeg(352, 288))) == (352, 288)


def test_a_picture_in_another_format_is_still_served_as_a_jpeg():
    out = io.BytesIO()
    Image.new("RGBA", (800, 600), (200, 30, 30, 255)).save(out, "PNG")

    small = scaled_jpeg(out.getvalue())

    assert small[:2] == b"\xff\xd8"
    assert _size(small) == (480, 360)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"Error\r\n",
        b"\xff\xd8\xff\xe0 not really",
        # Cut short, as one in a handful of a recorder's pictures was seen to be.
        _jpeg()[:4000],
        _jpeg()[: len(_jpeg()) // 2],
    ],
)
def test_what_cannot_be_read_to_its_end_is_no_picture(data):
    assert scaled_jpeg(data) is None


# --- the browser -------------------------------------------------------------


class _Http:
    def __init__(self):
        self.views = []

    def register_view(self, view):
        self.views.append(view)


SOUND = _jpeg(320, 180)


def _browser(records, stills, channel=3, fails=None, get=None):
    coord = _Coord(channel=channel, records=records)
    asked = []

    async def hands_over(path):
        return SOUND

    async def in_executor(job, *args):
        return job(*args)

    async def find(channel_asked, start, end):
        asked.append((channel_asked, start, end))
        if fails is not None:
            raise fails
        return stills

    async def recordings(channel_asked, start, end, max_results=200):
        # A list of its own each time, as the device's answer is.
        return list(records)

    coord.client.async_find_clip_stills = find
    coord.client.async_find_recordings = recordings
    coord.client.async_get_clip_still = get or hands_over
    hass = _Hass(_Entry("E", [coord]))
    hass.async_add_executor_job = in_executor
    hass.http = _Http()
    return DahuaMediaSource(hass), hass, asked


async def _clips(source, channel=3, day="2026-12-27"):
    out = await source.async_browse_media(_item("DAY|E|{0}|{1}".format(channel, day)))
    return out.children


async def test_each_clip_is_given_the_path_that_serves_its_picture():
    source, hass, _asked = _browser([CLIP_NEW, CLIP_OLD], [S40])

    clips = await _clips(source)

    assert [clip.thumbnail for clip in clips] == [
        "/api/dahua/clip_thumbnail/E/3/2026_12_27_07_02_40/2026_12_27_07_02_52",
        "/api/dahua/clip_thumbnail/E/3/2026_12_27_06_00_00/2026_12_27_07_00_00",
    ]
    # And something is there to answer it.
    assert [view.url for view in hass.http.views] == [
        "/api/dahua/clip_thumbnail/{entry_id}/{channel}/{start}/{end}"
    ]


async def test_a_clip_that_starts_early_keeps_the_picture_of_its_own_start():
    # Played from when they came into view, and pictured where the event was.
    seen = {**CLIP_NEW, "SeenFrom": "2026-12-27 07:02:30"}
    source, _hass, asked = _browser([seen, CLIP_OLD], [S40])

    clips = await _clips(source)

    assert (
        clips[0].identifier == "FILE|E|3|2026_12_27_07_02_30|2026_12_27_07_02_52|JOIN"
    )
    assert clips[0].title.startswith("07:02:30 - 07:02:52")
    assert clips[0].thumbnail == (
        "/api/dahua/clip_thumbnail/E/3/2026_12_27_07_02_40/2026_12_27_07_02_52"
    )
    assert asked == [(3, "2026-12-27 07:02:40", "2026-12-27 07:02:52")]


async def test_the_path_handed_out_is_the_path_the_view_serves():
    made = thumbnail_url("E", 3, "2026_12_27_07_02_40", "2026_12_27_07_02_52")
    pattern = ct.DahuaClipThumbnailView.url

    for name, value in (
        ("entry_id", "E"),
        ("channel", "3"),
        ("start", "2026_12_27_07_02_40"),
        ("end", "2026_12_27_07_02_52"),
    ):
        pattern = pattern.replace("{" + name + "}", value)
    assert made == pattern


async def test_the_device_is_asked_about_the_newest_clip_on_its_own_channel():
    source, _hass, asked = _browser([CLIP_NEW, CLIP_OLD], [S40])

    await _clips(source)

    assert asked == [(3, "2026-12-27 07:02:40", "2026-12-27 07:02:52")]


async def test_a_long_newest_clip_is_asked_about_at_its_start_only():
    source, _hass, asked = _browser([CLIP_OLD], [S40])

    await _clips(source)

    assert asked == [(3, "2026-12-27 06:00:00", "2026-12-27 06:00:15")]


@pytest.mark.parametrize(
    "stills",
    [
        [],
        # Records, and none of them a picture on the device.
        [{"StartTime": "2026-12-27 07:02:40"}],
        [{"FilePath": "http://elsewhere/x.jpg"}],
    ],
)
async def test_a_device_that_keeps_no_pictures_gets_no_thumbnails(stills):
    source, hass, asked = _browser([CLIP_NEW, CLIP_OLD], stills)

    clips = await _clips(source)

    assert len(asked) == 1
    assert [clip.thumbnail for clip in clips] == [None, None]
    assert [clip.title for clip in clips] == [
        "07:02:40 - 07:02:52  Event: line crossing",
        "06:00:00 - 07:00:00  Continuous",
    ]
    # Nothing was offered, so nothing is served.
    assert hass.http.views == []


@pytest.mark.parametrize(
    "failure",
    [
        Rpc2MethodRefused("refused", code=268632079),
        TimeoutError(),
        ConnectionError("gone"),
        AttributeError("a client with no such method"),
    ],
)
async def test_a_device_that_fails_the_question_still_lists_its_clips(failure):
    source, _hass, asked = _browser([CLIP_NEW, CLIP_OLD], [S40], fails=failure)

    clips = await _clips(source)

    assert len(asked) == 1
    assert [clip.thumbnail for clip in clips] == [None, None]
    assert [clip.identifier for clip in clips] == [
        "FILE|E|3|2026_12_27_07_02_40|2026_12_27_07_02_52",
        "FILE|E|3|2026_12_27_06_00_00|2026_12_27_07_00_00",
    ]


@pytest.mark.parametrize(
    "answer",
    [
        # The connection closed with nothing sent.
        aiohttp.ClientPayloadError("Response payload is not completed"),
        ResponseTooLarge("675 MB"),
        TimeoutError(),
        # Handed over, and nothing a decoder can read.
        b"Error",
        SOUND[: len(SOUND) // 2],
    ],
)
async def test_pictures_listed_and_not_handed_over_are_not_offered(answer):
    got = []

    async def get(path):
        got.append(path)
        if isinstance(answer, Exception):
            raise answer
        return answer

    source, hass, asked = _browser([CLIP_NEW, CLIP_OLD], [S40], get=get)

    clips = await _clips(source)

    assert got == [P40]
    assert len(asked) == 1
    assert [clip.thumbnail for clip in clips] == [None, None]
    assert [clip.identifier for clip in clips] == [
        "FILE|E|3|2026_12_27_07_02_40|2026_12_27_07_02_52",
        "FILE|E|3|2026_12_27_06_00_00|2026_12_27_07_00_00",
    ]
    assert hass.http.views == []


async def test_one_broken_picture_does_not_cost_a_day_its_pictures():
    got = []

    async def get(path):
        got.append(path)
        return b"Error" if path == P40 else SOUND

    source, _hass, _asked = _browser([CLIP_NEW], [S40, S41], get=get)

    clips = await _clips(source)

    assert got == [P40, P41]
    assert clips[0].thumbnail is not None


async def test_a_picture_that_never_comes_does_not_hold_up_the_day(monkeypatch):
    from custom_components.dahua import media_source as ms

    monkeypatch.setattr(ms, "_PICTURE_CHECK_SECONDS", 0.01)

    async def get(path):
        await asyncio.Event().wait()

    source, _hass, _asked = _browser([CLIP_NEW], [S40], get=get)

    clips = await asyncio.wait_for(_clips(source), 5)

    assert [clip.thumbnail for clip in clips] == [None]


async def test_the_picture_is_fetched_once_for_one_list_of_clips():
    got = []

    async def get(path):
        got.append(path)
        return SOUND

    source, _hass, _asked = _browser([CLIP_NEW, CLIP_OLD], [S40], get=get)

    await _clips(source)
    await _clips(source)

    assert got == [P40]


async def test_a_day_with_no_clips_asks_nothing():
    source, _hass, asked = _browser([], [S40])

    assert await _clips(source) == []
    assert asked == []


async def test_a_clip_with_no_times_is_neither_listed_nor_asked_about():
    source, _hass, asked = _browser([{"FilePath": "/x.dav"}, CLIP_OLD], [S40])

    clips = await _clips(source)

    assert len(clips) == 1
    assert asked == [(3, "2026-12-27 06:00:00", "2026-12-27 06:00:15")]


async def test_the_question_is_asked_once_for_one_list_of_clips(monkeypatch):
    source, _hass, asked = _browser([CLIP_NEW], [S40])

    first = await _clips(source)
    second = await _clips(source)

    assert len(asked) == 1
    assert first[0].thumbnail == second[0].thumbnail is not None


async def test_a_fresh_list_of_clips_is_asked_about_again(monkeypatch):
    from custom_components.dahua import media_source as ms

    clock = {"now": 1000.0}
    monkeypatch.setattr(ms.time, "monotonic", lambda: clock["now"])
    source, _hass, asked = _browser([CLIP_NEW], [S40])

    await _clips(source)
    clock["now"] += ms._CLIP_CACHE_TTL + 1
    await _clips(source)

    assert len(asked) == 2


async def test_a_no_is_remembered_for_that_list_too():
    source, _hass, asked = _browser([CLIP_NEW], [])

    await _clips(source)
    clips = await _clips(source)

    assert len(asked) == 1
    assert clips[0].thumbnail is None


async def test_one_day_having_pictures_says_nothing_of_another():
    source, _hass, asked = _browser([CLIP_NEW], [S40])

    await _clips(source, day="2026-12-27")
    await _clips(source, day="2026-12-20")

    assert len(asked) == 2


# --- the view ----------------------------------------------------------------


class _Device:
    """A client that lists and hands over what it was given."""

    def __init__(self, stills=(), pictures=None, find_fails=None, get_fails=None):
        self.stills = list(stills)
        self.pictures = pictures or {}
        self.find_fails = find_fails
        self.get_fails = get_fails
        self.finds = []
        self.gets = []

    async def async_find_clip_stills(self, channel, start, end):
        self.finds.append((channel, start, end))
        if self.find_fails is not None:
            raise self.find_fails
        return self.stills

    async def async_get_clip_still(self, path):
        self.gets.append(path)
        if self.get_fails is not None:
            raise self.get_fails
        return self.pictures[path]


@pytest.fixture
async def http(hass):
    assert await async_setup_component(hass, "http", {})


def _entry(hass, device, channel=3, domain=DOMAIN):
    entry = MockConfigEntry(domain=domain, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = {channel: types.SimpleNamespace(client=device)}
    return entry


def _path(entry, channel="3", start="2026_12_27_07_02_40", end="2026_12_27_07_02_52"):
    return thumbnail_url(entry.entry_id, channel, start, end)


@pytest.fixture
def served(hass, http):
    """Register the view before a client is made: one made first may not see it."""
    ct.async_thumbnail_url(hass, "any", 0, "s", "e")


BLUE, RED, GREEN = (40, 120, 200), (200, 40, 40), (40, 160, 60)


async def test_the_picture_is_served_small(hass, served, hass_client):
    big = _jpeg()
    device = _Device([S40], {P40: big})
    entry = _entry(hass, device)
    client = await hass_client()

    answer = await client.get(_path(entry))

    assert answer.status == 200
    assert answer.content_type == "image/jpeg"
    body = await answer.read()
    assert _size(body) == (480, 271)
    assert len(body) < len(big) / 4


async def test_the_device_is_asked_for_that_clip_on_that_channel(
    hass, served, hass_client
):
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device)
    client = await hass_client()

    await client.get(_path(entry))

    # The channel as a number, the times in the device's own form.
    assert device.finds == [(3, "2026-12-27 07:02:40", "2026-12-27 07:02:52")]
    assert device.gets == [P40]


async def test_an_hours_clip_is_looked_at_for_its_first_seconds(
    hass, served, hass_client
):
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device)
    client = await hass_client()

    await client.get(
        _path(entry, start="2026_12_27_06_00_00", end="2026_12_27_07_00_00")
    )

    assert device.finds == [(3, "2026-12-27 06:00:00", "2026-12-27 06:00:15")]


async def test_it_is_the_first_picture_of_the_clip_that_is_shown(
    hass, served, hass_client
):
    # Listed newest first, as the finder does.
    device = _Device(
        [S42, S41, S40],
        {P40: _jpeg(colour=BLUE), P41: _jpeg(colour=RED), P42: _jpeg(colour=GREEN)},
    )
    entry = _entry(hass, device)
    client = await hass_client()

    answer = await client.get(_path(entry))

    assert device.gets == [P40]
    assert _near(_colour(await answer.read()), BLUE)


async def test_a_picture_cut_short_gives_way_to_the_next(hass, served, hass_client):
    device = _Device(
        [S40, S41, S42],
        {P40: _jpeg(colour=BLUE)[:5000], P41: _jpeg(colour=RED), P42: _jpeg()},
    )
    entry = _entry(hass, device)
    client = await hass_client()

    answer = await client.get(_path(entry))

    assert answer.status == 200
    assert device.gets == [P40, P41]
    assert _near(_colour(await answer.read()), RED)


async def test_only_so_many_pictures_are_tried(hass, served, hass_client):
    broken = _jpeg()[:5000]
    device = _Device(
        [S40, S41, S42, S43], {P40: broken, P41: broken, P42: broken, P43: _jpeg()}
    )
    entry = _entry(hass, device)
    client = await hass_client()

    answer = await client.get(_path(entry))

    assert STILLS_TRIED == 3
    assert answer.status == 404
    assert device.gets == [P40, P41, P42]


async def test_a_clip_with_no_picture_is_not_found(hass, served, hass_client):
    device = _Device([])
    entry = _entry(hass, device)
    client = await hass_client()

    assert (await client.get(_path(entry))).status == 404
    assert len(device.finds) == 1 and device.gets == []


@pytest.mark.parametrize(
    "how",
    [
        {"find_fails": Rpc2MethodRefused("refused", code=268632079)},
        {"find_fails": TimeoutError()},
        {"get_fails": ConnectionError("gone")},
        {"get_fails": TimeoutError()},
    ],
)
async def test_a_device_that_fails_is_not_found_and_not_an_error(
    hass, served, hass_client, how
):
    device = _Device([S40], {P40: _jpeg()}, **how)
    entry = _entry(hass, device)
    client = await hass_client()

    assert (await client.get(_path(entry))).status == 404


@pytest.mark.parametrize(
    "channel,start,end",
    [
        # A channel this entry does not have.
        ("4", "2026_12_27_07_02_40", "2026_12_27_07_02_52"),
        # Not a channel.
        ("x", "2026_12_27_07_02_40", "2026_12_27_07_02_52"),
        ("-3", "2026_12_27_07_02_40", "2026_12_27_07_02_52"),
        ("3.0", "2026_12_27_07_02_40", "2026_12_27_07_02_52"),
        # Not two times in order.
        ("3", "2026_12_27_07_02_40", "then"),
        ("3", "2026_13_27_07_02_40", "2026_13_27_07_02_52"),
        ("3", "2026_12_27_07_02_52", "2026_12_27_07_02_40"),
    ],
)
async def test_what_names_no_clip_is_not_found_and_the_device_not_asked(
    hass, served, hass_client, channel, start, end
):
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device)
    client = await hass_client()

    answer = await client.get(thumbnail_url(entry.entry_id, channel, start, end))

    assert answer.status == 404
    assert device.finds == [] and device.gets == []


async def test_an_entry_that_is_not_there_is_not_found(hass, served, hass_client):
    client = await hass_client()

    answer = await client.get(
        thumbnail_url("nobody", 3, "2026_12_27_07_02_40", "2026_12_27_07_02_52")
    )

    assert answer.status == 404


async def test_another_integrations_entry_is_not_asked(hass, served, hass_client):
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device, domain="another")
    client = await hass_client()

    assert (await client.get(_path(entry))).status == 404
    assert device.finds == []


async def test_an_entry_that_is_not_loaded_is_not_found(hass, served, hass_client):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    client = await hass_client()

    assert (await client.get(_path(entry))).status == 404


async def test_the_device_is_asked_once_for_a_picture_shown_twice(
    hass, served, hass_client
):
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device)
    client = await hass_client()

    first = await (await client.get(_path(entry))).read()
    second = await client.get(_path(entry))

    assert second.status == 200
    assert await second.read() == first
    assert len(device.finds) == 1 and device.gets == [P40]


async def test_a_clip_with_no_picture_is_asked_about_again(hass, served, hass_client):
    """A no is not kept: the picture of a clip just recorded may not be written yet."""
    device = _Device([])
    entry = _entry(hass, device)
    client = await hass_client()

    await client.get(_path(entry))
    device.stills, device.pictures = [S40], {P40: _jpeg()}

    assert (await client.get(_path(entry))).status == 200


async def test_a_clip_still_being_recorded_keeps_its_picture_as_its_end_moves(
    hass, served, hass_client
):
    """Its end is later each time the day is listed, and its picture is the same."""
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device)
    client = await hass_client()

    first = await client.get(_path(entry, end="2026_12_27_07_30_00"))
    later = await client.get(_path(entry, end="2026_12_27_07_31_00"))

    assert (first.status, later.status) == (200, 200)
    assert await later.read() == await first.read()
    assert len(device.finds) == 1 and device.gets == [P40]


async def test_two_cameras_recording_at_one_moment_each_keep_their_own(
    hass, served, hass_client
):
    red, blue = (200, 40, 40), (40, 40, 200)
    front = _Device([S40], {P40: _jpeg(colour=red)})
    back = _Device([S40], {P40: _jpeg(colour=blue)})
    entry = _entry(hass, front)
    entry.runtime_data[4] = types.SimpleNamespace(client=back)
    client = await hass_client()

    for _ in range(2):
        first = await (await client.get(_path(entry, channel="3"))).read()
        second = await (await client.get(_path(entry, channel="4"))).read()
        assert _near(_colour(first), red)
        assert _near(_colour(second), blue)
    assert len(front.finds) == 1 and len(back.finds) == 1


async def test_two_devices_recording_at_one_moment_each_keep_their_own(
    hass, served, hass_client
):
    red, blue = (200, 40, 40), (40, 40, 200)
    one = _Device([S40], {P40: _jpeg(colour=red)})
    other = _Device([S40], {P40: _jpeg(colour=blue)})
    first_entry, second_entry = _entry(hass, one), _entry(hass, other)
    client = await hass_client()

    for _ in range(2):
        first = await (await client.get(_path(first_entry))).read()
        second = await (await client.get(_path(second_entry))).read()
        assert _near(_colour(first), red)
        assert _near(_colour(second), blue)
    assert len(one.finds) == 1 and len(other.finds) == 1


async def test_two_clips_do_not_share_a_picture(hass, served, hass_client):
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device)
    client = await hass_client()

    await client.get(_path(entry))
    await client.get(_path(entry, start="2026_12_27_07_02_41"))

    assert len(device.finds) == 2


async def test_only_so_many_pictures_are_kept(hass, served, hass_client, monkeypatch):
    monkeypatch.setattr(ct, "THUMBNAILS_KEPT", 2)
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device)
    client = await hass_client()
    starts = ["2026_12_27_07_02_4{0}".format(n) for n in range(3)]

    for start in starts:
        await client.get(_path(entry, start=start))
    # The first is the one that went.
    await client.get(_path(entry, start=starts[2]))
    await client.get(_path(entry, start=starts[1]))
    assert len(device.finds) == 3
    await client.get(_path(entry, start=starts[0]))

    assert len(device.finds) == 4
    assert len(hass.data[DATA_THUMBNAILS]) == 2


async def test_a_picture_looked_at_again_is_the_last_to_go(
    hass, served, hass_client, monkeypatch
):
    monkeypatch.setattr(ct, "THUMBNAILS_KEPT", 2)
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device)
    client = await hass_client()
    starts = ["2026_12_27_07_02_4{0}".format(n) for n in range(3)]

    await client.get(_path(entry, start=starts[0]))
    await client.get(_path(entry, start=starts[1]))
    await client.get(_path(entry, start=starts[0]))
    await client.get(_path(entry, start=starts[2]))
    # The second went, not the first.
    await client.get(_path(entry, start=starts[0]))

    assert len(device.finds) == 3


# --- a kept picture belongs to the camera it came from -----------------------
# The review of #1337: kept by entry and channel alone, a picture outlived the
# camera behind them, here and in the browser. Each of these starts with the
# picture already kept, because a first request always asked the device.

START = "2026_12_27_07_02_40"


def _channel(device):
    return types.SimpleNamespace(client=device)


async def _warm(hass, hass_client, colour=BLUE):
    """An entry whose picture has been served once, and so is kept."""
    device = _Device([S40], {P40: _jpeg(colour=colour)})
    entry = _entry(hass, device)
    client = await hass_client()
    answer = await client.get(_path(entry))
    assert answer.status == 200
    assert list(hass.data[DATA_THUMBNAILS]) == [(entry.entry_id, 3, START)]
    return entry, device, client, answer


async def test_a_kept_picture_is_not_served_once_its_entry_has_unloaded(
    hass, served, hass_client
):
    entry, device, client, _ = await _warm(hass, hass_client)

    # What Home Assistant does to an entry as it unloads.
    del entry.runtime_data

    assert (await client.get(_path(entry))).status == 404
    assert not hass.data[DATA_THUMBNAILS]
    assert len(device.finds) == 1


async def test_a_kept_picture_is_not_served_for_a_camera_put_in_its_place(
    hass, served, hass_client
):
    """The same entry and channel after a reload, on a device with no pictures."""
    entry, old, client, _ = await _warm(hass, hass_client)
    bare = _Device([])
    entry.runtime_data = {3: _channel(bare)}

    assert (await client.get(_path(entry))).status == 404
    assert not hass.data[DATA_THUMBNAILS]
    assert len(bare.finds) == 1 and len(old.finds) == 1


async def test_the_camera_put_in_its_place_shows_its_own_picture(
    hass, served, hass_client
):
    entry, old, client, _ = await _warm(hass, hass_client, colour=BLUE)
    new = _Device([S40], {P40: _jpeg(colour=RED)})
    entry.runtime_data = {3: _channel(new)}

    answer = await client.get(_path(entry))

    assert answer.status == 200
    assert _near(_colour(await answer.read()), RED)
    assert new.gets == [P40] and old.gets == [P40]


async def test_a_channel_that_is_being_unloaded_is_not_served(
    hass, served, hass_client
):
    """Retired is set as the unload begins, while the entry still holds it."""
    entry, device, client, _ = await _warm(hass, hass_client)
    entry.runtime_data[3].retired = True

    assert (await client.get(_path(entry))).status == 404
    assert not hass.data[DATA_THUMBNAILS]
    assert len(device.finds) == 1


async def test_a_lookup_that_comes_back_after_a_reload_is_not_shown_or_kept(
    hass, served, hass_client
):
    asked, release = asyncio.Event(), asyncio.Event()

    class _Slow(_Device):
        async def async_get_clip_still(self, path):
            asked.set()
            await release.wait()
            return await super().async_get_clip_still(path)

    old = _Slow([S40], {P40: _jpeg(colour=BLUE)})
    entry = _entry(hass, old)
    client = await hass_client()
    waiting = asyncio.ensure_future(client.get(_path(entry)))
    await asked.wait()

    new = _Device([S40], {P40: _jpeg(colour=RED)})
    entry.runtime_data = {3: _channel(new)}
    release.set()

    assert (await waiting).status == 404
    assert old.gets == [P40]
    assert not hass.data[DATA_THUMBNAILS]
    after = await client.get(_path(entry))
    assert _near(_colour(await after.read()), RED)


async def test_forgetting_an_entry_drops_its_pictures_and_no_others(
    hass, served, hass_client
):
    entry, _, client, _ = await _warm(hass, hass_client)
    other = _entry(hass, _Device([S40], {P40: _jpeg()}))
    assert (await client.get(_path(other))).status == 200

    ct.async_forget_entry(hass, entry.entry_id)

    assert list(hass.data[DATA_THUMBNAILS]) == [(other.entry_id, 3, START)]


async def test_an_entrys_pictures_are_dropped_when_it_unloads(
    hass, served, hass_client, monkeypatch
):
    """Listened for once however many pictures are kept, and again once reloaded."""
    entry = _entry(hass, _Device([S40], {P40: _jpeg()}))
    heard = []
    monkeypatch.setattr(entry, "async_on_unload", heard.append)
    client = await hass_client()
    for start in (START, "2026_12_27_07_02_41"):
        assert (await client.get(_path(entry, start=start))).status == 200
    assert len(hass.data[DATA_THUMBNAILS]) == 2
    assert len(heard) == 1

    heard[0]()

    assert not hass.data[DATA_THUMBNAILS]
    assert (await client.get(_path(entry))).status == 200
    assert len(heard) == 2


async def test_the_browser_is_made_to_ask_every_time(hass, served, hass_client):
    """A copy it may use without asking cannot be taken back when the camera goes."""
    _, _, _, answer = await _warm(hass, hass_client)

    assert answer.headers["Cache-Control"] == "private, no-cache"
    assert answer.headers["ETag"] == '"{0}"'.format(ct.picture_tag(await answer.read()))


def test_two_pictures_do_not_share_a_tag():
    assert ct.picture_tag(_jpeg(colour=BLUE)) != ct.picture_tag(_jpeg(colour=RED))


async def test_a_browser_that_has_the_picture_is_told_so_and_sent_nothing(
    hass, served, hass_client
):
    entry, device, client, answer = await _warm(hass, hass_client)
    theirs = {"If-None-Match": answer.headers["ETag"]}

    again = await client.get(_path(entry), headers=theirs)

    assert again.status == 304
    assert await again.read() == b""
    assert again.headers["ETag"] == answer.headers["ETag"]
    assert again.headers["Cache-Control"] == "private, no-cache"
    assert len(device.finds) == 1


async def test_a_browser_holding_the_old_cameras_picture_is_sent_the_new_one(
    hass, served, hass_client
):
    entry, _, client, answer = await _warm(hass, hass_client, colour=BLUE)
    theirs = {"If-None-Match": answer.headers["ETag"]}
    entry.runtime_data = {3: _channel(_Device([S40], {P40: _jpeg(colour=RED)}))}

    again = await client.get(_path(entry), headers=theirs)

    assert again.status == 200
    assert _near(_colour(await again.read()), RED)
    assert again.headers["ETag"] != answer.headers["ETag"]


@pytest.mark.parametrize("gone", ["unloaded", "replaced"])
async def test_a_browser_holding_the_old_cameras_picture_is_told_there_is_none(
    hass, served, hass_client, gone
):
    entry, _, client, answer = await _warm(hass, hass_client)
    theirs = {"If-None-Match": answer.headers["ETag"]}
    if gone == "unloaded":
        del entry.runtime_data
    else:
        entry.runtime_data = {3: _channel(_Device([]))}

    assert (await client.get(_path(entry), headers=theirs)).status == 404


async def test_it_is_not_served_to_somebody_not_logged_in(
    hass, served, hass_client_no_auth
):
    device = _Device([S40], {P40: _jpeg()})
    entry = _entry(hass, device)
    client = await hass_client_no_auth()

    answer = await client.get(_path(entry))

    assert answer.status == 401
    assert device.finds == []


async def test_the_view_is_registered_once(hass, http):
    views = []
    hass.http.register_view = views.append

    for _ in range(3):
        ct.async_thumbnail_url(hass, "E", 3, "s", "e")

    assert len(views) == 1


# --- the client: one login for a screen of clips ------------------------------


class _Rpc2:
    """Stands in for the RPC2 client: counts what a device would log.

    `next_gates` and `next_fails` are taken by the next one made. A find waits
    on the first gate left, so a test can hold one find at the device while the
    others queue behind it.
    """

    made = []
    next_gates = ()
    next_fails = None

    def __init__(self, *args):
        self.args = args
        self.finds = []
        self.logouts = 0
        self.gates = list(_Rpc2.next_gates)
        self.fails = _Rpc2.next_fails
        _Rpc2.next_gates, _Rpc2.next_fails = (), None
        _Rpc2.made.append(self)

    async def async_find_recordings(
        self, channel, start, end, max_results=200, types=("dav",)
    ):
        self.finds.append((channel, start, end, max_results, types))
        if self.gates:
            await self.gates.pop(0).wait()
        if self.fails is not None:
            raise self.fails
        return [S40]

    async def logout(self):
        self.logouts += 1


@pytest.fixture
def camera(monkeypatch):
    _Rpc2.made = []
    _Rpc2.next_gates, _Rpc2.next_fails = (), None
    monkeypatch.setattr(client_module, "DahuaRpc2Client", _Rpc2)
    client = object.__new__(DahuaClient)
    client._username, client._password = "u", "p"
    client._address, client._port, client._rtsp_port = "10.0.0.1", 80, 554
    client._use_https = False
    client._rpc2_session = lambda: "the session"
    return client


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def _look(camera, start):
    return asyncio.ensure_future(camera.async_find_clip_stills(3, start, "end"))


async def test_pictures_are_asked_for_as_jpg_between_the_two_times(camera):
    found = await camera.async_find_clip_stills(
        3, "2026-12-27 07:02:40", "2026-12-27 07:02:52"
    )

    assert found == [S40]
    (rpc2,) = _Rpc2.made
    assert rpc2.args == ("u", "p", "10.0.0.1", 80, 554, "the session", False)
    assert rpc2.finds == [
        (
            3,
            "2026-12-27 07:02:40",
            "2026-12-27 07:02:52",
            CLIP_STILLS_PER_LOOKUP,
            ("jpg",),
        )
    ]


def test_more_pictures_are_read_than_the_seconds_looked_at():
    """The finder's cap drops the oldest, and the oldest is the one wanted."""
    assert CLIP_STILLS_PER_LOOKUP >= 4 * ct.STILL_WINDOW_SECONDS


async def test_a_lookup_on_its_own_logs_off_when_it_is_done(camera):
    await camera.async_find_clip_stills(3, "a", "b")

    assert [rpc2.logouts for rpc2 in _Rpc2.made] == [1]
    assert camera._clip_stills_rpc2 is None
    assert camera._clip_stills_waiting == 0


async def test_lookups_made_together_share_one_login(camera):
    gate = asyncio.Event()
    _Rpc2.next_gates = [gate]
    lookups = [_look(camera, str(n)) for n in range(12)]
    await _settle()
    # One is with the device; the others have not been sent, and wait.
    (rpc2,) = _Rpc2.made
    assert len(rpc2.finds) == 1
    assert rpc2.logouts == 0

    gate.set()
    results = await asyncio.gather(*lookups)

    assert results == [[S40]] * 12
    assert len(_Rpc2.made) == 1
    assert [find[1] for find in rpc2.finds] == [str(n) for n in range(12)]
    assert rpc2.logouts == 1
    assert camera._clip_stills_rpc2 is None


async def test_the_login_is_not_dropped_while_a_lookup_is_waiting(camera):
    first_gate, second_gate = asyncio.Event(), asyncio.Event()
    _Rpc2.next_gates = [first_gate, second_gate]
    first, second = _look(camera, "a"), _look(camera, "b")
    await _settle()
    (rpc2,) = _Rpc2.made

    first_gate.set()
    await first
    await _settle()
    # The first is done and the second is with the device: still logged in.
    assert len(rpc2.finds) == 2 and not second.done()
    assert rpc2.logouts == 0

    second_gate.set()
    await second
    assert rpc2.logouts == 1
    assert len(_Rpc2.made) == 1


async def test_a_later_screen_of_clips_logs_in_again(camera):
    await camera.async_find_clip_stills(3, "a", "b")
    await camera.async_find_clip_stills(3, "c", "d")

    assert [rpc2.logouts for rpc2 in _Rpc2.made] == [1, 1]


@pytest.mark.parametrize(
    "failure",
    [Rpc2MethodRefused("refused", code=268632079), TimeoutError(), ConnectionError()],
)
async def test_a_lookup_that_fails_says_so_and_logs_off(camera, failure):
    _Rpc2.next_fails = failure

    with pytest.raises(type(failure)):
        await camera.async_find_clip_stills(3, "a", "b")

    assert [rpc2.logouts for rpc2 in _Rpc2.made] == [1]
    assert camera._clip_stills_rpc2 is None
    assert camera._clip_stills_waiting == 0


async def test_the_lookup_behind_a_failed_one_starts_a_login_of_its_own(camera):
    gate = asyncio.Event()
    _Rpc2.next_gates, _Rpc2.next_fails = [gate], ConnectionError("the session went")
    first, second = _look(camera, "a"), _look(camera, "b")
    await _settle()
    gate.set()

    with pytest.raises(ConnectionError):
        await first
    assert await second == [S40]

    broken, fresh = _Rpc2.made
    assert [find[1] for find in broken.finds] == ["a"]
    assert [find[1] for find in fresh.finds] == ["b"]
    assert [broken.logouts, fresh.logouts] == [1, 1]
    assert camera._clip_stills_rpc2 is None


async def test_lookups_given_up_on_log_off(camera):
    """The page moved on: one lookup was with the device, one was waiting its turn."""
    _Rpc2.next_gates = [asyncio.Event()]
    with_the_device, waiting = _look(camera, "a"), _look(camera, "b")
    await _settle()
    (rpc2,) = _Rpc2.made
    assert len(rpc2.finds) == 1

    with_the_device.cancel()
    waiting.cancel()
    results = await asyncio.gather(with_the_device, waiting, return_exceptions=True)

    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    assert camera._clip_stills_waiting == 0
    assert camera._clip_stills_rpc2 is None
    assert [made.logouts for made in _Rpc2.made] == [1]


async def test_a_logout_that_fails_is_not_the_lookups_failure(camera, monkeypatch):
    async def refuses(self):
        raise ConnectionError("already gone")

    monkeypatch.setattr(_Rpc2, "logout", refuses)

    assert await camera.async_find_clip_stills(3, "a", "b") == [S40]
    assert camera._clip_stills_rpc2 is None


async def test_a_client_built_without_its_constructor_can_still_look(camera):
    """Much of the suite builds clients with `object.__new__`."""
    assert DahuaClient._clip_stills_rpc2 is None
    assert DahuaClient._clip_stills_waiting == 0
    assert DahuaClient._clip_stills_lock is None
    assert "_clip_stills_lock" not in vars(camera)

    await camera.async_find_clip_stills(3, "a", "b")

    assert isinstance(camera._clip_stills_lock, asyncio.Lock)


async def test_the_picture_is_fetched_by_its_path_with_the_brackets_escaped(camera):
    asked = []

    async def get_bytes(url, **kwargs):
        asked.append((url, kwargs))
        return b"JPEG"

    camera.get_bytes = get_bytes

    assert await camera.async_get_clip_still(P40) == b"JPEG"
    assert asked == [
        (
            "/cgi-bin/RPC_Loadfile/mnt/dvr/2026-12-27/3/dav/07/0/2/62756/"
            "07.02.40-07.02.40%5BR%5D%5B0@0%5D%5B0%5D.jpg",
            {"max_bytes": 20_000_000},
        )
    ]


class _Body:
    """An answer that hands over its parts one by one, and counts them."""

    status = 200
    headers = {}

    def __init__(self, length, parts):
        self.content_length = length
        self.parts = parts
        self.handed = 0
        self.closed = False
        self.content = self

    def raise_for_status(self):
        pass

    async def iter_chunked(self, _size):
        for part in self.parts:
            self.handed += 1
            yield part

    async def read(self):
        return b"".join(self.parts)

    def close(self):
        self.closed = True


def _answered(monkeypatch, body):
    """A client whose device gives this answer, held to ten bytes a picture."""

    async def request(*args, **kwargs):
        return body

    monkeypatch.setattr(client_module, "CLIP_STILL_MAX_BYTES", 10)
    session = types.SimpleNamespace(request=request)
    return DahuaClient("u", "p", "10.0.0.1", 80, 554, session)


@pytest.mark.parametrize("parts", [[b"DHII", b"5"], [b"D"], [b"\xff", b"\xd9"]])
async def test_an_answer_too_long_and_no_picture_is_dropped_at_its_start(
    monkeypatch, parts
):
    # A device that means the size it gives is sending a recording.
    body = _Body(674627584, [*parts, b"never asked for"])
    client = _answered(monkeypatch, body)

    with pytest.raises(ResponseTooLarge) as raised:
        await client.async_get_clip_still(P40)

    told_at = 2 if parts[0] == b"\xff" else 1
    assert (body.handed, body.closed) == (told_at, True)
    # Which file it was is the first thing to ask, so the log has to say.
    assert "07.02.40-07.02.40%5BR%5D" in str(raised.value)
    assert "674627584" in str(raised.value)


async def test_a_picture_announced_too_long_is_still_held_to_the_limit(monkeypatch):
    body = _Body(674627584, [b"\xff\xd812345", b"6789", b"never asked for"])
    client = _answered(monkeypatch, body)

    with pytest.raises(ResponseTooLarge):
        await client.async_get_clip_still(P40)

    assert (body.handed, body.closed) == (2, True)


async def test_a_picture_whose_first_byte_comes_alone_is_read(monkeypatch):
    body = _Body(674627584, [b"\xff", b"\xd8", b"345"])
    client = _answered(monkeypatch, body)

    assert await client.async_get_clip_still(P40) == b"\xff\xd8345"


async def test_an_answer_of_a_believable_size_need_not_be_a_picture(monkeypatch):
    """It is returned, so the decoder passes over it for the next second's."""
    body = _Body(5, [b"Error"])
    client = _answered(monkeypatch, body)

    assert await client.async_get_clip_still(P40) == b"Error"


async def test_an_answer_of_no_stated_length_is_dropped_on_passing_the_limit(
    monkeypatch,
):
    body = _Body(None, [b"12345", b"67890", b"1", b"never asked for"])
    client = _answered(monkeypatch, body)

    with pytest.raises(ResponseTooLarge):
        await client.async_get_clip_still(P40)

    assert (body.handed, body.closed) == (3, True)


@pytest.mark.parametrize("length", [10, None])
async def test_a_picture_of_exactly_the_limit_is_read_whole(monkeypatch, length):
    body = _Body(length, [b"12345", b"67890"])
    client = _answered(monkeypatch, body)

    assert await client.async_get_clip_still(P40) == b"1234567890"
    assert body.closed


async def test_nothing_else_is_held_to_the_limit(monkeypatch):
    body = _Body(12, [b"123456789012"])
    client = _answered(monkeypatch, body)

    assert await client.get_bytes("/cgi-bin/snapshot.cgi?channel=1") == b"123456789012"


async def _picture_from(hass, sent, announced=133103616):
    """Make a clip's picture from a real connection that ends after `sent`.

    `sent` is one answer a request, the last repeated. Returns the picture and
    how many were asked for.
    """
    asked = []

    async def answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        body = sent[min(len(asked), len(sent) - 1)]
        asked.append(body)
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % announced + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server, aiohttp.ClientSession() as session:
        device = DahuaClient("u", "p", "127.0.0.1", port, 554, session)

        async def find(channel, start, end):
            return [S40, S41, S42]

        device.async_find_clip_stills = find
        coordinator = types.SimpleNamespace(client=device)
        window = ("2026-12-27 07:02:40", "2026-12-27 07:02:52")
        made = await ct.async_make_picture(hass, coordinator, 3, window)
    return made, len(asked)


@pytest.mark.parametrize(
    "announced",
    [
        133103616,
        # Wrong, and small enough to be believed.
        15_000_000,
    ],
)
async def test_a_recorder_that_announces_the_wrong_size_for_a_picture(
    hass, socket_enabled, announced
):
    """A DHI-NVR5216-16P-4KS2E: 133 MB announced, the whole picture sent."""
    made, asked = await _picture_from(hass, [SOUND], announced)

    assert made == ct.scaled_jpeg(SOUND)
    assert made is not None
    assert asked == 1


async def test_a_picture_cut_off_is_passed_over_for_the_next(hass, socket_enabled):
    made, asked = await _picture_from(hass, [SOUND[: len(SOUND) // 2], SOUND])

    assert made == ct.scaled_jpeg(SOUND)
    assert asked == 2


async def test_a_picture_cut_off_every_time_is_never_shown(hass, socket_enabled):
    made, asked = await _picture_from(hass, [SOUND[: len(SOUND) // 2]])

    assert (made, asked) == (None, ct.STILLS_TRIED)


async def test_a_recorder_that_announces_a_picture_and_sends_nothing(
    hass, socket_enabled, caplog
):
    with caplog.at_level("DEBUG", logger="custom_components.dahua"):
        made, asked = await _picture_from(hass, [b""])

    assert made is None
    # Given up on once, and not asked for the next second's as well.
    assert asked == 1
    assert "No picture for a clip on channel 3" in caplog.text


async def test_nothing_else_is_returned_cut_short(socket_enabled):
    """Only a picture has a decoder after it to say that it is whole."""

    async def answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nhalf")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server, aiohttp.ClientSession() as session:
        device = DahuaClient("u", "p", "127.0.0.1", port, 554, session)
        with pytest.raises(aiohttp.ClientPayloadError):
            await device.get_bytes("/cgi-bin/snapshot.cgi?channel=1")


async def test_a_path_cannot_carry_a_query_of_its_own(camera):
    asked = []

    async def get_bytes(url, **kwargs):
        asked.append(url)
        return b""

    camera.get_bytes = get_bytes

    await camera.async_get_clip_still("/mnt/dvr/a b?x=1&y=2#z.jpg")

    assert asked == ["/cgi-bin/RPC_Loadfile/mnt/dvr/a%20b%3Fx%3D1%26y%3D2%23z.jpg"]


# --- the finder itself -------------------------------------------------------


async def test_the_finder_is_asked_for_the_type_it_was_given():
    pages = iter(
        [
            {"result": True, "params": {"found": 1, "infos": [S40]}},
            {"result": True, "params": {"found": 0, "infos": []}},
        ]
    )
    rpc2 = _rpc2_client(
        {
            "mediaFileFind.factory.create": {"result": 9},
            "mediaFileFind.findFile": {"result": True},
            "mediaFileFind.findNextFile": lambda: next(pages),
            "mediaFileFind.close": {"result": True},
            "mediaFileFind.destroy": {"result": True},
        }
    )

    found = await rpc2.async_find_recordings(
        3, "2026-12-27 07:02:40", "2026-12-27 07:02:52", types=("jpg",)
    )

    assert found == [S40]
    (condition,) = [
        params["condition"]
        for method, _obj, params in rpc2._session.calls
        if method == "mediaFileFind.findFile"
    ]
    assert condition["Types"] == ["jpg"]
    assert condition["Channel"] == 3
    assert condition["StartTime"] == "2026-12-27 07:02:40"
    assert condition["EndTime"] == "2026-12-27 07:02:52"


async def test_clips_are_still_asked_for_as_dav_when_no_type_is_given():
    rpc2 = _rpc2_client(
        {
            "mediaFileFind.factory.create": {"result": 9},
            "mediaFileFind.findFile": {"result": True},
            "mediaFileFind.findNextFile": {"result": True, "params": {"infos": []}},
            "mediaFileFind.close": {"result": True},
            "mediaFileFind.destroy": {"result": True},
        }
    )

    await rpc2.async_find_recordings(3, "a", "b")

    (condition,) = [
        params["condition"]
        for method, _obj, params in rpc2._session.calls
        if method == "mediaFileFind.findFile"
    ]
    assert condition["Types"] == ["dav"]
