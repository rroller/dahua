"""Expose a Dahua recorder's recorded clips as a Home Assistant media source.

Browse by camera, then by day, then pick a clip; playing one resolves to the
device's RTSP cam/playback VOD, which Home Assistant's stream component turns
into HLS the frontend can play -- the same path Reolink's media source uses.

The parity gap this closes (#472): Reolink and Tapo browse recordings in Media,
this integration did not. Measured on a DHI-NVR5464: mediaFileFind lists hourly
.dav files per channel, and cam/playback serves each as a finite VOD.

Limitations, stated rather than discovered:
- Days are listed blind (the last DAYS_LISTED calendar days). Dahua has no cheap
  "which days have footage" call, so an empty day shows an empty folder rather
  than being hidden, the way Reolink hides it with a status-only query.
- Times are the recorder's own local clock. The clip identifier carries the
  device's exact timestamps, so playback is unaffected, but the day boundaries
  used to list a day follow whatever clock the NVR keeps.
"""

import logging
import re
import time
from datetime import datetime, timedelta

from homeassistant.components.camera import DynamicStreamSettings
from homeassistant.components.media_player import BrowseError, MediaClass, MediaType
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.components.stream import (
    HLS_PROVIDER,
    Stream,
    create_stream,
)
from homeassistant.components.stream.const import STREAM_RESTART_INCREMENT

# The media-browser dialog routes a resolved source to its hls.js player
# (ha-hls-player) only when the mime is exactly this string. The stream
# component's own FORMAT_CONTENT_TYPE is the other HLS spelling,
# "application/vnd.apple.mpegurl", which the dialog does not match: it then
# falls back to a plain <video>, and Chromium cannot play an m3u8 there, so
# playback failed with "does not support this type of media" and no request was
# ever made. Read out of the 2026.x frontend, confirmed on a live Edge session.
HLS_MIME_THE_DIALOG_PLAYS = "application/x-mpegURL"
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from custom_components.dahua import entry_coordinators

from .const import DOMAIN
from .rpc2 import Rpc2MethodRefused

_LOGGER = logging.getLogger(__package__)

# How many calendar days back to offer. Listed blind, so this is a browse depth,
# not a query cost: no day is queried until the user opens it.
DAYS_LISTED = 14

# A browse of a day costs a round trip to the recorder; the media browser
# re-browses a level more than once, so a short cache spares the device.
_CLIP_CACHE_TTL = 30.0

# The most clips shown for one day. The finder's own default of 200 is fewer
# than a camera recording a file per event makes in a day, and what a cap
# drops is the oldest (#1265).
_CLIPS_PER_DAY = 3000

# How long a clip is kept coming for a player that has stopped fetching video, in
# seconds. It is what ends a long clip that was closed part way: until it runs
# out the recorder goes on playing that clip to nobody. Asking for the playlist
# does not count as fetching, so a player paused for longer than this, and the
# half minute it has already buffered, plays what it has and then stops (#1323).
_CLIP_IDLE_SECONDS = 120

# How long after a clip has ended to close its stream. The player is a segment or
# two behind and still has them to fetch, and Home Assistant opens the clip again
# STREAM_RESTART_INCREMENT after it ended, so this has to come before that.
_CLIP_DRAIN_SECONDS = STREAM_RESTART_INCREMENT - 1

# How much more than the clip to ask the recorder for, in seconds (#1316). Home
# Assistant hands video to the player a segment at a time, and a segment ends only
# at the first keyframe after about six seconds. What comes after the last such
# keyframe is dropped, so a clip that ended before the first one played as an empty
# player, and every other clip lost its last seconds. Measured on a DHI-NVR5464
# with two seconds between keyframes: 3 and 5 second clips never played, a 3 second
# one asked for with ten more did. A recorder asked for time it has no footage of,
# past now or in a gap, plays what it has.
_CLIP_RUN_ON_SECONDS = 10

# Dahua recording flags -> a word a person recognises in the browser.
_FLAG_LABELS = {
    "Timing": "Continuous",
    "Event": "Event",
    "Manual": "Manual",
    "Marker": "Marked",
}

# What an event clip was recorded for, where the code's own words would not say
# it (#1316). Any other code is spelled out as it stands.
_EVENT_LABELS = {
    "SmartMotionHuman": "person",
    "SmartMotionVehicle": "vehicle",
    "VideoMotion": "motion",
    "AlarmLocal": "alarm input",
    "CrossLineDetection": "line crossing",
    "CrossRegionDetection": "region crossing",
}


def _to_underscore(dahua_time: str) -> str:
    """ "2026-10-04 12:00:00" -> "2026_10_04_12_00_00", the cam/playback form."""
    return dahua_time.replace("-", "_").replace(" ", "_").replace(":", "_")


def _run_on(end: str) -> str:
    """A clip's end in the cam/playback form, moved on far enough to play it all."""
    try:
        last = datetime.strptime(end, "%Y_%m_%d_%H_%M_%S")
    except ValueError:
        return end
    return (last + timedelta(seconds=_CLIP_RUN_ON_SECONDS)).strftime(
        "%Y_%m_%d_%H_%M_%S"
    )


def _event_names(record: dict) -> str:
    """What the recorder says an event clip was for, or nothing where it does not."""
    codes = record.get("Events")
    names = []
    for code in codes if isinstance(codes, list) else []:
        if not isinstance(code, str) or not code:
            continue
        name = _EVENT_LABELS.get(code)
        if name is None:
            name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", code).replace("_", " ")
            name = name.strip().lower()
        if name and name not in names:
            names.append(name)
    return ", ".join(names)


def _clip_title(record: dict) -> str:
    """A clip's label: its time span, the kind of recording it is, and its event."""
    start = str(record.get("StartTime", "") or "")
    end = str(record.get("EndTime", "") or "")
    start_clock = start.split(" ", 1)[1] if " " in start else start
    end_clock = end.split(" ", 1)[1] if " " in end else end
    label = "/".join(
        _FLAG_LABELS[flag]
        for flag in (record.get("Flags") or [])
        if flag in _FLAG_LABELS
    )
    events = _event_names(record)
    if events:
        label = "{0}: {1}".format(label, events) if label else events
    span = "{0} - {1}".format(start_clock, end_clock).strip(" -")
    return "{0}  {1}".format(span, label).strip() if label else span


def _close_when_played(hass: HomeAssistant, stream: Stream) -> None:
    """Close a clip's stream once the clip has ended, so it is played once.

    A clip is finite, and the stream component takes the end of any source for a
    camera that dropped out: it logs an error and opens the clip again, waiting
    ten seconds longer each time, until the output goes idle (#1323). A player
    left open fetched every one of those, so its output never went idle and the
    clip played over and over.

    The stream says only that its source stopped, not why. Video having come is
    what tells an end from a clip that would not open, and one that would not
    open is left to be tried again.
    """

    async def close(_now) -> None:
        await stream.stop()

    @callback
    def source_stopped_or_started() -> None:
        if stream.available:
            return
        output = stream.outputs().get(HLS_PROVIDER)
        if output is not None and output.last_sequence >= 0:
            async_call_later(hass, _CLIP_DRAIN_SECONDS, close)

    stream.set_update_callback(source_stopped_or_started)


async def async_get_media_source(hass: HomeAssistant) -> "DahuaMediaSource":
    """Set up Dahua media source."""
    return DahuaMediaSource(hass)


class DahuaMediaSource(MediaSource):
    """Browse and play a Dahua recorder's recordings."""

    name: str = "Dahua"

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the Dahua media source."""
        super().__init__(DOMAIN)
        self.hass = hass
        self._clip_cache: dict[tuple[str, int, str], tuple[float, list[dict]]] = {}

    # -- resolve ------------------------------------------------------------

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Turn a chosen clip into a playable HLS url."""
        parts = (item.identifier or "").split("|")
        if len(parts) != 5 or parts[0] != "FILE":
            raise Unresolvable("Unknown Dahua media item '{0}'".format(item.identifier))
        _, entry_id, channel_str, start, end = parts

        coordinator = self._coordinator(entry_id, int(channel_str))
        if coordinator is None:
            raise Unresolvable(
                "Dahua device for '{0}' is not loaded".format(item.identifier)
            )

        # The url carries the credentials, so it goes to create_stream and
        # nowhere else -- never a log line, a title, or the identifier.
        url = coordinator.client.get_rtsp_playback_url(
            coordinator.get_channel_number(), start, _run_on(end)
        )
        stream = create_stream(self.hass, url, {}, DynamicStreamSettings())
        stream.add_provider(HLS_PROVIDER, timeout=_CLIP_IDLE_SECONDS)
        _close_when_played(self.hass, stream)
        # Hand back the media playlist, not the master. Reolink's platinum media
        # source does the same replace; it is a no-op if the endpoint name has no
        # "master_" prefix, so it can only help.
        endpoint = stream.endpoint_url(HLS_PROVIDER).replace("master_", "")
        return PlayMedia(endpoint, HLS_MIME_THE_DIALOG_PLAYS)

    # -- browse -------------------------------------------------------------

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Browse the camera / day / clip tree."""
        if not item.identifier:
            return self._browse_root()

        parts = item.identifier.split("|")
        kind = parts[0]
        if kind == "CAM" and len(parts) == 3:
            return self._browse_days(parts[1], int(parts[2]))
        if kind == "DAY" and len(parts) == 4:
            return await self._browse_clips(parts[1], int(parts[2]), parts[3])
        raise Unresolvable("Unknown Dahua media item '{0}'".format(item.identifier))

    def _browse_root(self) -> BrowseMediaSource:
        """The cameras that can offer recordings."""
        children: list[BrowseMediaSource] = []
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            for coordinator in entry_coordinators(entry).values():
                # An indoor monitor with no camera has nothing to record.
                if coordinator.is_indoor_monitor_without_video():
                    continue
                children.append(
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier="CAM|{0}|{1}".format(
                            entry.entry_id, coordinator.get_channel()
                        ),
                        media_class=MediaClass.DIRECTORY,
                        media_content_type=MediaType.PLAYLIST,
                        title=coordinator.get_device_name(),
                        can_play=False,
                        can_expand=True,
                    )
                )
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=None,
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.PLAYLIST,
            title="Dahua",
            can_play=False,
            can_expand=True,
            children=children,
            children_media_class=MediaClass.DIRECTORY,
        )

    def _browse_days(self, entry_id: str, channel: int) -> BrowseMediaSource:
        """The last DAYS_LISTED calendar days, listed without querying."""
        today = dt_util.now().date()
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier="DAY|{0}|{1}|{2}".format(entry_id, channel, day),
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.PLAYLIST,
                title=day,
                can_play=False,
                can_expand=True,
            )
            for day in (
                (today - timedelta(days=offset)).isoformat()
                for offset in range(DAYS_LISTED)
            )
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier="CAM|{0}|{1}".format(entry_id, channel),
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.PLAYLIST,
            title=self._camera_name(entry_id, channel),
            can_play=False,
            can_expand=True,
            children=children,
            children_media_class=MediaClass.DIRECTORY,
        )

    async def _browse_clips(
        self, entry_id: str, channel: int, day: str
    ) -> BrowseMediaSource:
        """The clips recorded on one day for one camera."""
        records = await self._recordings(entry_id, channel, day)
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier="FILE|{0}|{1}|{2}|{3}".format(
                    entry_id,
                    channel,
                    _to_underscore(str(record.get("StartTime", ""))),
                    _to_underscore(str(record.get("EndTime", ""))),
                ),
                media_class=MediaClass.VIDEO,
                media_content_type=MediaType.VIDEO,
                title=_clip_title(record),
                can_play=True,
                can_expand=False,
            )
            for record in records
            if record.get("StartTime") and record.get("EndTime")
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier="DAY|{0}|{1}|{2}".format(entry_id, channel, day),
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.PLAYLIST,
            title="{0} {1}".format(self._camera_name(entry_id, channel), day),
            can_play=False,
            can_expand=True,
            children=children,
            children_media_class=MediaClass.VIDEO,
        )

    # -- helpers ------------------------------------------------------------

    def _coordinator(self, entry_id: str, channel: int):
        """The coordinator for one channel of one entry, or None if unloaded."""
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return None
        return entry_coordinators(entry).get(channel)

    def _camera_name(self, entry_id: str, channel: int) -> str:
        coordinator = self._coordinator(entry_id, channel)
        return coordinator.get_device_name() if coordinator is not None else "Dahua"

    async def _recordings(self, entry_id: str, channel: int, day: str) -> list[dict]:
        """A day's clips, newest first, from a short-lived cache."""
        key = (entry_id, channel, day)
        cached = self._clip_cache.get(key)
        now = time.monotonic()
        if cached is not None and now - cached[0] < _CLIP_CACHE_TTL:
            return cached[1]

        coordinator = self._coordinator(entry_id, channel)
        if coordinator is None:
            raise Unresolvable("Dahua device for '{0}' is not loaded".format(entry_id))
        try:
            records = await coordinator.client.async_find_recordings(
                channel,
                "{0} 00:00:00".format(day),
                "{0} 23:59:59".format(day),
                max_results=_CLIPS_PER_DAY,
            )
        except Rpc2MethodRefused as refused:
            # BrowseError is the one the media browser shows; anything else is
            # an "Unknown error" there and a traceback in the log (#1283).
            raise BrowseError(
                "The device would not list its recordings: {0}".format(refused)
            ) from refused
        self._clip_cache[key] = (now, records)
        return records
