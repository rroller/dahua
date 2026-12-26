"""A recorded clip starts at its beginning, ends once, and says so (#1316, #1323).

Home Assistant lists a stream's video for a live camera: the newest few pieces, start
near the end, no end. It also takes the end of a source for a camera that dropped out,
and opens it again. A clip needs none of that.

The stream, its output and its segments are Home Assistant's own. Only the thread that
reads the camera is left out, because it needs ffmpeg: `_Source` hands over video the
way that thread does.
"""

import asyncio
import datetime
import gc
import re
import weakref
from datetime import timedelta

import pytest
from homeassistant.components.camera import DynamicStreamSettings
from homeassistant.components.stream import (
    ATTR_SETTINGS,
    ATTR_STREAMS,
    Stream,
    create_stream,
)
from homeassistant.components.stream import DOMAIN as STREAM_DOMAIN
from homeassistant.components.stream.core import (
    STREAM_SETTINGS_NON_LL_HLS,
    Part,
    Segment,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.dahua import clip_player
from custom_components.dahua.clip_player import DATA_CLIPS, async_play_clip


class _Source:
    """The recorder's end of a real Stream."""

    def __init__(self, hass, stream=None):
        self.stream = stream or Stream(
            hass,
            "rtsp://admin:SECRETPASS@host/cam/playback",
            {},
            STREAM_SETTINGS_NON_LL_HLS,
            DynamicStreamSettings(),
        )
        self.starts = 0
        self.stops = 0
        self._segment = None
        self._sent = 0
        really_stop = self.stream.stop

        async def start():
            self.starts += 1

        async def stop():
            self.stops += 1
            await really_stop()

        self.stream.start = start
        self.stream.stop = stop

    def new_segment(self):
        self._segment = Segment(
            sequence=0 if self._segment is None else self._segment.sequence + 1,
            init=b"INIT",
            stream_id=0,
            start_time=datetime.datetime(2026, 12, 25, tzinfo=datetime.UTC),
            _stream_outputs=list(self.stream.outputs().values()),
        )

    async def send(self, count, seconds=1.0, to_a_segment=6):
        """Send this many parts, six to a segment, as fast as they can be taken."""
        for _ in range(count):
            if self._sent % to_a_segment == 0:
                self.new_segment()
                await asyncio.sleep(0)
            data = b"part%d" % self._sent
            self._segment.async_add_part(Part(seconds, True, data), 0)
            self._sent += 1
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    def says(self, available):
        self.stream._async_update_state(available)


@pytest.fixture
def source(hass):
    return _Source(hass)


@pytest.fixture
async def http(hass):
    assert await async_setup_component(hass, "http", {})


@pytest.fixture
def clip(hass, http, source):
    path = async_play_clip(hass, source.stream)
    yield hass.data[DATA_CLIPS][path.split("/")[-2]]
    for held in hass.data[DATA_CLIPS].values():
        held._cancel_idle()
        held._end()
    if "hls" in source.stream.outputs():
        source.stream.outputs()["hls"].cleanup()


async def _listed(clip):
    text = await asyncio.wait_for(clip.playlist(), 1)
    return text, [int(n) for n in re.findall(r"^(\d+)\.m4s$", text, re.M)]


async def _opened(clip, source, count):
    """A player asking for the list, and this much video coming."""
    asked = asyncio.ensure_future(clip.playlist())
    await asyncio.sleep(0)
    await source.send(count)
    return asked


async def _after(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def test_a_clip_starts_at_its_beginning(clip, source):
    await (await _opened(clip, source, 40))

    text, listed = await _listed(clip)

    # Home Assistant itself holds five segments, which here is the last thirty.
    assert listed == list(range(40))
    assert "#EXT-X-MEDIA-SEQUENCE:0\n" in text
    assert "#EXT-X-START:TIME-OFFSET=0,PRECISE=YES\n" in text
    assert "#EXT-X-ENDLIST" not in text
    assert source.starts == 1


async def test_the_player_is_not_hurried_along(clip, source):
    """It plays up to twice as fast when it is further behind than this."""
    text = await (await _opened(clip, source, 6))
    held_back = int(re.search(r"SERVER-CONTROL:HOLD-BACK=(\d+)", text)[1])
    assert held_back >= clip_player.CLIP_KEEP_SECONDS


async def test_the_player_is_given_a_head_start(clip, source):
    asked = await _opened(clip, source, 2)
    assert not asked.done()

    await source.send(1)
    assert (await asyncio.wait_for(asked, 1)).count(".m4s") == 3


async def test_a_clip_shorter_than_the_head_start_still_plays(hass, clip, source):
    asked = await _opened(clip, source, 2)
    source.says(False)

    text = await asyncio.wait_for(asked, 1)
    assert text.count(".m4s") == 2
    assert text.endswith("#EXT-X-ENDLIST\n")


async def test_video_that_comes_a_keyframe_at_a_time_is_played_too(hass, clip, source):
    """With `ll_hls` off there are no parts of a second, only whole pieces.

    Home Assistant then hands over video at each keyframe, as one part to a segment.
    """
    asked = asyncio.ensure_future(clip.playlist())
    await asyncio.sleep(0)
    await source.send(2, seconds=5.0, to_a_segment=1)

    # One of them is more than the head start, so the player is not kept waiting.
    text = await asyncio.wait_for(asked, 1)
    assert "#EXT-X-TARGETDURATION:5" in text
    assert re.findall(r"^#EXTINF:(.+),$", text, re.M) == ["5.000"]
    text, numbers = await _listed(clip)
    assert numbers == [0, 1]
    assert (clip.part(0), clip.part(1)) == (b"part0", b"part1")

    source.says(False)
    await hass.async_block_till_done()
    text, numbers = await _listed(clip)
    assert numbers == [0, 1]
    assert text.endswith("#EXT-X-ENDLIST" + chr(10))


async def test_a_source_that_stops_before_its_first_part_has_no_video(
    hass, clip, source
):
    asked = await _opened(clip, source, 0)
    source.new_segment()
    await asyncio.sleep(0)
    source.says(False)
    assert await asyncio.wait_for(asked, 1) is None


async def test_no_part_is_longer_than_the_list_says(clip, source):
    asked = await _opened(clip, source, 0)
    await source.send(3, seconds=1.04)
    assert "#EXT-X-TARGETDURATION:2\n" in await asyncio.wait_for(asked, 1)


async def test_a_clip_that_has_ended_is_closed_and_says_so(hass, clip, source):
    await (await _opened(clip, source, 8))
    source.says(False)
    await hass.async_block_till_done()

    # Closed at once, before Home Assistant opens it again.
    assert source.stops == 1
    # And all of it is still there for a player that is behind.
    text, listed = await _listed(clip)
    assert listed == list(range(8))
    assert text.endswith("#EXT-X-ENDLIST\n")
    assert [clip.part(n) for n in listed] == [b"part%d" % n for n in listed]
    assert clip._follower.done()

    await clip.playlist()
    assert source.starts == 1


async def test_a_clip_that_is_playing_is_left_alone(hass, clip, source):
    await (await _opened(clip, source, 8))
    source.says(True)
    await hass.async_block_till_done()
    assert (source.stops, clip.ended) == (0, False)


async def test_a_clip_that_would_not_open_is_left_to_be_tried_again(hass, clip, source):
    """No video came, so this is a recorder that did not answer and not an end."""
    asked = await _opened(clip, source, 0)
    source.says(False)
    await hass.async_block_till_done()
    assert (source.stops, clip.ended, asked.done()) == (0, False, False)

    # The next try works.
    source.says(True)
    await source.send(3)
    assert (await asyncio.wait_for(asked, 1)).count(".m4s") == 3


async def test_a_long_clip_is_not_all_held(clip, source):
    keep = clip_player.CLIP_KEEP_SECONDS
    await (await _opened(clip, source, keep + 30))

    text, listed = await _listed(clip)
    assert listed == list(range(30, keep + 30))
    assert "#EXT-X-MEDIA-SEQUENCE:30\n" in text
    assert clip.part(29) is None
    assert clip.part(30) == b"part30"
    assert clip.part(keep + 29) == b"part%d" % (keep + 29)
    assert clip.part(keep + 30) is None


async def test_a_clip_nobody_is_fetching_is_given_up_on(hass, clip, source):
    await (await _opened(clip, source, 8))

    await _after(hass, clip_player.CLIP_IDLE_SECONDS - 1)
    assert source.stops == 0
    await _after(hass, clip_player.CLIP_IDLE_SECONDS + 1)
    assert source.stops >= 1
    assert clip.ended
    assert hass.data[DATA_CLIPS] == {}


async def test_a_clip_given_up_on_lets_go_of_its_video(hass, http):
    """Home Assistant keeps the stream, so the stream must not keep the clip.

    Every stream create_stream has made stays in Home Assistant's own list until it
    stops, and a stream keeps what it was told to call. That was the clip, and with
    it two minutes of video for each clip that had been played.
    """
    # Setting up `stream` needs PyAV, which the tests run without. This is what its
    # setup leaves that create_stream uses: that it was set up, the settings it
    # copies, and the list it keeps every stream in.
    hass.config.components.add(STREAM_DOMAIN)
    hass.data[STREAM_DOMAIN] = {
        ATTR_SETTINGS: STREAM_SETTINGS_NON_LL_HLS,
        ATTR_STREAMS: [],
    }
    stream = create_stream(
        hass, "rtsp://admin:SECRETPASS@host/cam/playback", {}, DynamicStreamSettings()
    )
    source = _Source(hass, stream)
    path = async_play_clip(hass, stream)
    clip = hass.data[DATA_CLIPS][path.split("/")[-2]]
    await (await _opened(clip, source, 150))
    source.says(False)
    await hass.async_block_till_done()

    # The clip is over, and a player still fetching the end of it is served.
    assert clip.part(149) == b"part149"
    assert clip.init() == b"INIT"

    await _after(hass, clip_player.CLIP_IDLE_SECONDS + 1)

    assert hass.data[DATA_CLIPS] == {}
    assert stream in hass.data[STREAM_DOMAIN][ATTR_STREAMS]
    # A request that was already under way gets nothing, and breaks nothing.
    assert clip.part(149) is None
    assert clip.init() is None
    assert await clip.playlist() is None
    # Nor does such a request keep Home Assistant's output, and its segments, alive.
    assert clip._output is None
    source.says(True)
    source.says(False)

    gone = weakref.ref(clip)
    del clip
    gc.collect()
    assert gone() is None


async def test_a_clip_that_was_never_opened_is_given_up_on_too(hass, clip, source):
    await _after(hass, clip_player.CLIP_IDLE_SECONDS + 1)
    assert hass.data[DATA_CLIPS] == {}
    assert source.stops >= 1


async def test_fetching_video_keeps_a_clip_and_asking_for_the_list_does_not(
    freezer, hass, clip, source
):
    await (await _opened(clip, source, 8))

    async def pass_by(seconds):
        freezer.tick(seconds)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    await pass_by(100)
    assert clip.part(3) == b"part3"
    await pass_by(100)
    assert (source.stops, clip.ended) == (0, False)
    await clip.playlist()
    await pass_by(30)
    assert clip.ended


async def test_what_a_player_can_ask_for(hass, http, hass_client_no_auth, source):
    # The clip first. Home Assistant lets a view be added while it is running, and the
    # client these tests use may not.
    path = async_play_clip(hass, source.stream)
    client = await hass_client_no_auth()
    clip = hass.data[DATA_CLIPS][path.split("/")[-2]]
    base = path.removesuffix("playlist.m3u8")
    # No video yet.
    assert (await client.get(base + "init.mp4")).status == 404

    asked = asyncio.ensure_future(client.get(path))
    while not source.starts:
        await asyncio.sleep(0.01)
    await source.send(7)
    answer = await asked
    assert answer.status == 200
    assert answer.content_type == "application/vnd.apple.mpegurl"
    text = await answer.text()
    assert "SECRETPASS" not in text and "host" not in text

    # Everything the list names is found where the list says it is.
    names = re.findall(r'URI="([^"]+)"', text) + re.findall(r"^[^#\n]+$", text, re.M)
    assert names[0] == "init.mp4" and len(names) >= 4
    bodies = [await (await client.get(base + name)).read() for name in names]
    assert bodies == [b"INIT"] + [b"part%d" % n for n in range(len(names) - 1)]

    for unknown in ("99.m4s", "-1.m4s", "0", "x.m4s", "².m4s", "playlist"):
        assert (await client.get(base + unknown)).status == 404, unknown
    assert (await client.get("/api/dahua/clip/wrong/playlist.m3u8")).status == 404

    clip._cancel_idle()
    clip._end()
    source.stream.outputs()["hls"].cleanup()


async def test_two_clips_do_not_share_a_path(hass, http):
    sources = [_Source(hass), _Source(hass)]
    paths = [async_play_clip(hass, each.stream) for each in sources]
    assert paths[0] != paths[1]
    assert len(paths[0].split("/")[-2]) == 64
    for clip in hass.data[DATA_CLIPS].values():
        clip._cancel_idle()
    for each in sources:
        each.stream.outputs()["hls"].cleanup()
