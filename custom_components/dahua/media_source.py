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

import asyncio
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
    ATTR_SETTINGS,
    CONF_USE_WALLCLOCK_AS_TIMESTAMPS,
    create_stream,
)
from homeassistant.components.stream import DOMAIN as STREAM_DOMAIN

# The media-browser dialog routes a resolved source to its hls.js player
# (ha-hls-player) only when the mime is exactly this string. The stream
# component's own FORMAT_CONTENT_TYPE is the other HLS spelling,
# "application/vnd.apple.mpegurl", which the dialog does not match: it then
# falls back to a plain <video>, and Chromium cannot play an m3u8 there, so
# playback failed with "does not support this type of media" and no request was
# ever made. Read out of the 2026.x frontend, confirmed on a live Edge session.
HLS_MIME_THE_DIALOG_PLAYS = "application/x-mpegURL"
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.dahua import entry_coordinators

from .clip_player import async_play_clip
from .clip_thumbnail import async_make_picture, async_thumbnail_url, still_window
from .const import DOMAIN
from .rpc2 import Rpc2MethodRefused

_LOGGER = logging.getLogger(__package__)

# Ends the identifier of a clip that starts in the recording before its own (#1316).
# Where a recording follows another, the times a recorder puts on its video can step
# back: by 0.92 seconds on a DHI-NVR5464, with no footage missing. Home Assistant
# drops everything until the times have caught up, which plays as a skip. So these
# clips are timed as they arrive instead. No picture is lost then, but sound comes in
# bunches and a few pieces of it are dropped, so no other clip is played that way.
_CROSSES_A_JOIN = "JOIN"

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

# How much more than the clip to ask the recorder for, in seconds (#1316). Home
# Assistant hands over video in parts of about a second, and what follows the last
# whole one is dropped. Measured on a DHI-NVR5464, a clip asked for as it is listed
# loses up to half a second. A recorder asked for time it has no footage of, past now
# or in a gap, plays what it has.
_CLIP_RUN_ON_SECONDS = 1

# The same, where `ll_hls` is turned off under `stream:` in configuration.yaml. Home
# Assistant then makes no parts of a second: video is handed over only at a keyframe,
# and what follows the last one is dropped. Measured with Home Assistant's own stream
# code and the frontend's player: of four seconds holding one keyframe, nothing
# played, and of thirteen with a keyframe every five, the first ten did. So the clip
# is run on far enough to reach a keyframe past its end, which shows up to this much
# of what was recorded after it.
_CLIP_RUN_ON_SECONDS_WITHOUT_PARTS = 10

# How long a day's clips wait to learn whether their pictures can be fetched. On a
# DHI-NVR5464 a picture is fetched in a tenth of a second.
_PICTURE_CHECK_SECONDS = 10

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


def _run_on_seconds(hass: HomeAssistant) -> int:
    """How far past its end to ask for a clip, which depends on how it is cut up."""
    settings = hass.data.get(STREAM_DOMAIN, {}).get(ATTR_SETTINGS)
    if getattr(settings, "ll_hls", False):
        return _CLIP_RUN_ON_SECONDS
    return _CLIP_RUN_ON_SECONDS_WITHOUT_PARTS


def _run_on(end: str, seconds: int) -> str:
    """A clip's end in the cam/playback form, moved on far enough to play it all."""
    try:
        last = datetime.strptime(end, "%Y_%m_%d_%H_%M_%S")
    except ValueError:
        return end
    return (last + timedelta(seconds=seconds)).strftime("%Y_%m_%d_%H_%M_%S")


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


def _plays_from(record: dict) -> str:
    """When to start a clip: once its person or vehicle came into view (#1316).

    That is seconds before the recorder started the clip, and the footage of them is
    in the recording before it. A recorder with none there plays what it has.
    """
    return str(record.get("SeenFrom") or record.get("StartTime") or "")


def _clip_title(record: dict) -> str:
    """A clip's label: its time span, the kind of recording it is, and its event."""
    start = _plays_from(record)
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
        # Whether the device holds a picture for a day's clips, beside the list
        # of clips the answer was for. See `_has_pictures`.
        self._pictures: dict[tuple[str, int, str], tuple[list[dict], bool]] = {}

    # -- resolve ------------------------------------------------------------

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Turn a chosen clip into a playable HLS url."""
        parts = (item.identifier or "").split("|")
        joined = parts[5:] == [_CROSSES_A_JOIN]
        if parts[0] != "FILE" or not (len(parts) == 5 or joined):
            raise Unresolvable("Unknown Dahua media item '{0}'".format(item.identifier))
        _, entry_id, channel_str, start, end = parts[:5]

        coordinator = self._coordinator(entry_id, int(channel_str))
        if coordinator is None:
            raise Unresolvable(
                "Dahua device for '{0}' is not loaded".format(item.identifier)
            )

        # The url carries the credentials, so it goes to create_stream and
        # nowhere else -- never a log line, a title, or the identifier.
        url = coordinator.client.get_rtsp_playback_url(
            coordinator.get_channel_number(),
            start,
            _run_on(end, _run_on_seconds(self.hass)),
        )
        options = {CONF_USE_WALLCLOCK_AS_TIMESTAMPS: True} if joined else {}
        stream = create_stream(self.hass, url, options, DynamicStreamSettings())
        return PlayMedia(async_play_clip(self.hass, stream), HLS_MIME_THE_DIALOG_PLAYS)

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
        listed = await self._recordings(entry_id, channel, day)
        records = [
            record
            for record in listed
            if record.get("StartTime") and record.get("EndTime")
        ]
        pictures = await self._has_pictures(entry_id, channel, day, listed, records)
        children = []
        seen: set[str] = set()
        for record in records:
            start = _to_underscore(str(record["StartTime"]))
            end = _to_underscore(str(record["EndTime"]))
            plays_from = _to_underscore(_plays_from(record))
            clip = ["FILE", entry_id, str(channel), plays_from, end]
            if plays_from != start:
                clip.append(_CROSSES_A_JOIN)
            # Different files can resolve to the same playable clip (#1324).
            identifier = "|".join(clip)
            if identifier in seen:
                continue
            seen.add(identifier)
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=identifier,
                    media_class=MediaClass.VIDEO,
                    media_content_type=MediaType.VIDEO,
                    title=_clip_title(record),
                    can_play=True,
                    can_expand=False,
                    # Of the clip's own start, where they are in view, and not of
                    # the seconds before.
                    thumbnail=(
                        async_thumbnail_url(self.hass, entry_id, channel, start, end)
                        if pictures
                        else None
                    ),
                )
            )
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

    async def _has_pictures(
        self,
        entry_id: str,
        channel: int,
        day: str,
        listed: list[dict],
        records: list[dict],
    ) -> bool:
        """Whether the device hands over a picture for this day's clips (#1316).

        Asked of the device, once for each list of clips it gave (`listed`, which
        is the same list for as long as `_recordings` keeps it), about the newest
        clip in it. A clip is given a thumbnail only when the answer is yes: the page
        draws a clip without one as a film icon, and one whose picture cannot be
        fetched as an empty tile, so offering pictures a device does not keep
        would leave a day of clips looking worse than it does today.

        So one is fetched, not only looked for: a device can list a picture and
        still not hand over one that can be shown.

        Whatever goes wrong is a no. The clips are still listed.
        """
        key = (entry_id, channel, day)
        known = self._pictures.get(key)
        if known is not None and known[0] is listed:
            return known[1]
        found = False
        coordinator = self._coordinator(entry_id, channel)
        window = (
            still_window(
                _to_underscore(str(records[0]["StartTime"])),
                _to_underscore(str(records[0]["EndTime"])),
            )
            if records
            else None
        )
        if coordinator is not None and window is not None:
            try:
                async with asyncio.timeout(_PICTURE_CHECK_SECONDS):
                    picture = await async_make_picture(
                        self.hass, coordinator, channel, window
                    )
                found = picture is not None
            except TimeoutError:
                _LOGGER.debug(
                    "Channel %s gave no clip picture within %s seconds",
                    channel,
                    _PICTURE_CHECK_SECONDS,
                )
        self._pictures[key] = (listed, found)
        return found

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
