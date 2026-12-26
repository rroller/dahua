"""Serve a recorded clip to the player as a clip, not as a live camera (#1316).

Home Assistant's stream component turns the recorder's playback into pieces of video
and lists them for the player. Its list is written for a live camera: only the newest
few pieces, an instruction to start two seconds before the end of them, and never an
end. Measured on a DHI-NVR5464 with the frontend's own player, a 35 second clip
started five seconds in, and when it had finished the list went away and the player
was left with a network error.

So the video is still made by Home Assistant and the list is written here. It starts
at the beginning, and it says when the clip is over. What it lists is the parts, of
about a second, that Home Assistant's pieces are built from: a whole piece is at least
six seconds, which is as long to wait before anything is shown, and a player given one
at a time runs dry before the next.

## About requires_auth

A player asks for video with no Authorization header, so an authenticated view would
refuse it. Home Assistant's own HLS views have the same problem and solve it the same
way: `requires_auth = False`, with an unguessable token in the path. The token here is
32 random bytes, made for one clip and gone with it. The recorder's address and
password are in the stream and never in anything served.
"""

import asyncio
import math
import secrets
from collections import deque

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.components.stream import HLS_PROVIDER, Stream
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

# Its own key for the same reason as flow_preview's: the views are registered once per
# Home Assistant, not once per entry, and the store's absence says they are not yet.
DATA_CLIPS = "dahua_clips"

CLIP_PATH = "/api/dahua/clip"

# How long a clip is kept coming for a player that has stopped fetching video, in
# seconds. It is what ends a long clip that was closed part way: until it runs out the
# recorder goes on playing that clip to nobody. Asking for the list does not count as
# fetching, so a player paused for longer than this plays what it has and then stops
# (#1323).
CLIP_IDLE_SECONDS = 120

# How much video to hold for a player that has fallen behind, in seconds. A clip can be
# an hour of 4K, so it cannot all be held. A paused player goes on fetching until it has
# half a minute in hand, and is given up on CLIP_IDLE_SECONDS after that, so this much
# is still there for one that comes back in time.
CLIP_KEEP_SECONDS = CLIP_IDLE_SECONDS

# How much video to have before the player is given any, in seconds. A recorder plays a
# clip no faster than it was recorded, so this is all the slack the player ever has.
CLIP_HEAD_START_SECONDS = 3


@callback
def _nobody() -> None:
    """What a stream tells of its source once its clip has been forgotten."""


class Clip:
    """One clip being played: its stream, and the parts the player may still want."""

    def __init__(self, hass: HomeAssistant, stream: Stream, token: str) -> None:
        """Take over a stream that has not been started."""
        self._hass = hass
        self._stream = stream
        self._token = token
        self._output = stream.add_provider(HLS_PROVIDER, timeout=CLIP_IDLE_SECONDS)
        self._parts = deque()
        # How many parts have been let go, which is the number of the first one held.
        self._dropped = 0
        # The newest of the stream's segments, and how many of its parts are held.
        self._segment = -1
        self._segment_parts = 0
        self._init = None
        self._news = asyncio.Event()
        self._follower = None
        self._cancel_idle = None
        self.ended = False
        stream.set_update_callback(self._source_stopped_or_started)
        self.awake()

    @callback
    def awake(self) -> None:
        """Put off the moment the clip is given up on."""
        if self._cancel_idle is not None:
            self._cancel_idle()
        self._cancel_idle = async_call_later(
            self._hass, CLIP_IDLE_SECONDS, self._give_up
        )
        if not self.ended:
            self._output.idle_timer.awake()

    async def _give_up(self, _now) -> None:
        """Nobody has fetched any video for a while, so forget the clip."""
        self._cancel_idle = None
        self._hass.data[DATA_CLIPS].pop(self._token, None)
        self._end()
        # Home Assistant keeps every stream it has made until it stops, and a stream
        # keeps whatever it calls. Left as it was, that is this clip and the two
        # minutes of video it holds, once for each clip that has been played.
        self._stream.set_update_callback(_nobody)
        output, self._output = self._output, None
        self._parts.clear()
        self._init = None
        await self._stream.remove_provider(output)

    @callback
    def _end(self) -> None:
        """There is no more to come."""
        self.ended = True
        if self._follower is not None:
            self._follower.cancel()
        self._tell()

    @callback
    def _tell(self) -> None:
        self._news.set()
        self._news.clear()

    def _held_seconds(self) -> float:
        return sum(part.duration for part in self._parts)

    @callback
    def _take(self) -> None:
        """Hold on to the stream's parts, which it throws away after a few segments."""
        for segment in self._output.get_segments():
            if segment.sequence < self._segment:
                continue
            if segment.sequence > self._segment:
                self._segment, self._segment_parts = segment.sequence, 0
            self._parts.extend(segment.parts[self._segment_parts :])
            self._segment_parts = len(segment.parts)
            self._init = self._init or segment.init
        while (
            self._parts
            and self._held_seconds() - self._parts[0].duration >= CLIP_KEEP_SECONDS
        ):
            self._parts.popleft()
            self._dropped += 1
        self._tell()

    async def _follow(self) -> None:
        """Take each part as it comes. Ending the clip is what ends this."""
        while True:
            await self._output.part_recv()
            self._take()

    @callback
    def _source_stopped_or_started(self) -> None:
        """Close the stream once the clip has ended, so it is played once.

        A clip is finite, and the stream component takes the end of any source for a
        camera that dropped out: it logs an error and opens the clip again, for as long
        as somebody is watching (#1323).

        The stream says only that its source stopped, not why. Video having come is
        what tells an end from a clip that would not open, and one that would not open
        is left to be tried again.
        """
        if self.ended or self._stream.available or self._output.last_sequence < 0:
            return
        self._take()
        self._end()
        # This stops the stream too, there being no other output.
        self._hass.async_create_task(self._stream.remove_provider(self._output))

    async def playlist(self) -> str | None:
        """The list of parts, once there is enough, or None for a clip with no video."""
        if self._follower is None and not self.ended:
            self._follower = self._hass.async_create_background_task(
                self._follow(), "dahua clip"
            )
            await self._stream.start()
        while not self.ended and self._held_seconds() < CLIP_HEAD_START_SECONDS:
            await self._news.wait()
        if not self._parts:
            return None
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:6",
            "#EXT-X-TARGETDURATION:{0}".format(
                math.ceil(max(part.duration for part in self._parts))
            ),
            "#EXT-X-MEDIA-SEQUENCE:{0}".format(self._dropped),
            "#EXT-X-START:TIME-OFFSET=0,PRECISE=YES",
            # How far behind the newest part it is fine to be. Left out, the player takes
            # itself for late on a live camera and plays the clip fast to catch up.
            "#EXT-X-SERVER-CONTROL:HOLD-BACK={0}".format(CLIP_KEEP_SECONDS),
            '#EXT-X-MAP:URI="init.mp4"',
        ]
        for number, part in enumerate(self._parts, self._dropped):
            lines.append("#EXTINF:{0:.3f},".format(part.duration))
            lines.append("{0}.m4s".format(number))
        if self.ended:
            lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def init(self) -> bytes | None:
        """What the player needs before any of the parts."""
        return self._init

    def part(self, number: int) -> bytes | None:
        """One part of the video, if it is still held."""
        if not 0 <= number - self._dropped < len(self._parts):
            return None
        self.awake()
        return self._parts[number - self._dropped].data


@callback
def async_play_clip(hass: HomeAssistant, stream: Stream) -> str:
    """Take over a clip's stream, and return the path its player should ask for."""
    clips = hass.data.get(DATA_CLIPS)
    if clips is None:
        clips = hass.data[DATA_CLIPS] = {}
        hass.http.register_view(DahuaClipView(hass))
    token = secrets.token_hex(32)
    clips[token] = Clip(hass, stream, token)
    return "{0}/{1}/playlist.m3u8".format(CLIP_PATH, token)


class DahuaClipView(HomeAssistantView):
    """Serve a clip's list and its parts. See the module docstring about auth."""

    url = CLIP_PATH + r"/{token}/{name}"
    name = "api:dahua:clip"
    requires_auth = False
    # A Chromecast's player runs on a page of its own, as with Home Assistant's views.
    cors_allowed = True

    def __init__(self, hass: HomeAssistant) -> None:
        """Keep hass, because the clips live there rather than on this instance."""
        self.hass = hass

    async def get(self, request: web.Request, token: str, name: str) -> web.Response:
        """Return the list, the start of the video, or one part of it."""
        clip = self.hass.data.get(DATA_CLIPS, {}).get(token)
        if clip is None:
            raise web.HTTPNotFound
        if name == "playlist.m3u8":
            text = await clip.playlist()
            body = None if text is None else text.encode()
            content_type = "application/vnd.apple.mpegurl"
        elif name == "init.mp4":
            body, content_type = clip.init(), "video/mp4"
        else:
            number = name.removesuffix(".m4s")
            known = name.endswith(".m4s") and number.isdecimal()
            body = clip.part(int(number)) if known else None
            content_type = "video/iso.segment"
        if body is None:
            raise web.HTTPNotFound
        return web.Response(
            body=body,
            content_type=content_type,
            headers={"Cache-Control": "no-store"},
        )
