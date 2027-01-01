"""Serve a still picture for a recorded clip, to show beside it in the browser (#1316).

A day of clips is a list of times, and which one holds the delivery is found by
opening them. A recorder keeps still pictures beside its footage: measured on a
DHI-NVR5464, the finder that lists the clips lists a picture for every second of
them when asked for `jpg`, and `RPC_Loadfile` hands one over in about a tenth of
a second. So a clip's thumbnail is the first picture at or after its start. At
the start, because that is where the subject was in the clips looked at: an
event clip opens on what set it off.

A picture is as large as the camera's main stream, 0.6 to 0.7 MB measured, and a
screen of clips asks for a dozen. So it is made small here, once, and kept.

## How long one is kept

For as long as the channel it came from is set up, and no longer. A reload can
put a different camera behind the same entry and channel, and a removal puts
none there, so a picture is kept with the coordinator it was fetched through and
is served only while that is still the one the entry holds: checked on every
request, before the kept picture is looked at, and again when a lookup comes
back, because a reload can happen while the device is answering. An unload
drops the entry's pictures outright, so they do not hold its coordinators.

The browser is told to ask every time (`no-cache` with an `ETag`), and is
answered 304 when what it has is still the picture. Its own copy would
otherwise outlive the camera by a day, where nothing here could take it back.

## About requires_auth

Unlike the clip's video, this is asked for by Home Assistant's own page, which
sends its login with any thumbnail whose path begins with a slash (read out of
the 2026.12 frontend: `fetchWithAuth`). So the view is an ordinary authenticated
one and the path needs no secret in it.
"""

import hashlib
import io
import logging
from collections import OrderedDict
from datetime import datetime, timedelta

from aiohttp import web
from PIL import Image

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback

from custom_components.dahua import entry_coordinators

from .const import DOMAIN

_LOGGER = logging.getLogger(__package__)

THUMBNAIL_PATH = "/api/dahua/clip_thumbnail"

DATA_THUMBNAILS = "dahua_clip_thumbnails"

# The entries whose unload is being listened for, so each is listened to once.
DATA_THUMBNAIL_ENTRIES = "dahua_clip_thumbnail_entries"

# How far into a clip to look for its picture. A recorder that keeps one a
# second answers in the first; one that keeps them only for events may hold the
# first a few seconds in.
STILL_WINDOW_SECONDS = 15

# How many of the pictures found are tried. One that cannot be decoded is passed
# over for the next second's, which is as good. Measured on a DHI-NVR5464: of
# 288 pictures across one camera's day, three were stored broken (a whole file,
# the same bytes when fetched again, and no decoder reads it to its end), and
# the next second's was sound each time.
STILLS_TRIED = 3

# The longest side of what is served. A tile in the media browser is 175 CSS
# pixels wide, and a phone draws three device pixels to one of those.
THUMBNAIL_PIXELS = 480
THUMBNAIL_QUALITY = 70

# How many are kept. At about 25 kB each this is a few megabytes at most.
THUMBNAILS_KEPT = 200

_UNDERSCORED = "%Y_%m_%d_%H_%M_%S"
_DAHUA = "%Y-%m-%d %H:%M:%S"


def thumbnail_url(entry_id: str, channel: int, start: str, end: str) -> str:
    """The path that serves a clip's picture. Times as the clip's identifier has them."""
    return "{0}/{1}/{2}/{3}/{4}".format(THUMBNAIL_PATH, entry_id, channel, start, end)


def still_window(start: str, end: str) -> tuple[str, str] | None:
    """The times to look for a clip's picture between, in the device's own form.

    From the clip's start to its end, and no further than STILL_WINDOW_SECONDS:
    an hour of continuous recording would otherwise list an hour of pictures.
    None for anything that is not two times, the second after the first. What
    goes to the device is written out again from the times read, never the text
    that was given.
    """
    try:
        first = datetime.strptime(start, _UNDERSCORED)
        last = datetime.strptime(end, _UNDERSCORED)
    except ValueError:
        return None
    if last < first:
        return None
    last = min(last, first + timedelta(seconds=STILL_WINDOW_SECONDS))
    return first.strftime(_DAHUA), last.strftime(_DAHUA)


def stills_in_order(records: list[dict]) -> list[str]:
    """The paths of the pictures found, earliest first, each once."""
    usable = [
        record
        for record in records
        if isinstance(record, dict)
        and isinstance(record.get("FilePath"), str)
        and record["FilePath"].startswith("/")
    ]
    usable.sort(key=lambda record: str(record.get("StartTime", "")))
    paths: list[str] = []
    for record in usable:
        if record["FilePath"] not in paths:
            paths.append(record["FilePath"])
    return paths


def scaled_jpeg(data: bytes) -> bytes | None:
    """A picture made small, or None for one that cannot be read to its end."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            # Lets the decoder skip most of the work: it reads a JPEG at an
            # eighth, a quarter or half its size, whichever is still enough.
            image.draft("RGB", (THUMBNAIL_PIXELS, THUMBNAIL_PIXELS))
            small = image.convert("RGB")
            small.thumbnail((THUMBNAIL_PIXELS, THUMBNAIL_PIXELS))
            out = io.BytesIO()
            small.save(out, "JPEG", quality=THUMBNAIL_QUALITY)
            return out.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


@callback
def async_thumbnail_url(
    hass: HomeAssistant, entry_id: str, channel: int, start: str, end: str
) -> str:
    """The path for a clip's picture, with the view that serves it registered."""
    if DATA_THUMBNAILS not in hass.data:
        hass.data[DATA_THUMBNAILS] = OrderedDict()
        hass.http.register_view(DahuaClipThumbnailView(hass))
    return thumbnail_url(entry_id, channel, start, end)


@callback
def async_forget_entry(hass: HomeAssistant, entry_id: str) -> None:
    """Drop every picture kept for an entry. Its channels are going away."""
    kept = hass.data.get(DATA_THUMBNAILS) or {}
    for key in [key for key in kept if key[0] == entry_id]:
        del kept[key]
    hass.data.get(DATA_THUMBNAIL_ENTRIES, set()).discard(entry_id)


async def async_make_picture(
    hass: HomeAssistant, coordinator, channel: int, window: tuple[str, str]
) -> bytes | None:
    """Find, fetch and shrink a clip's picture. None where the device gives none."""
    client = coordinator.client
    try:
        records = await client.async_find_clip_stills(channel, *window)
        for path in stills_in_order(records)[:STILLS_TRIED]:
            data = await client.async_get_clip_still(path)
            body = await hass.async_add_executor_job(scaled_jpeg, data)
            if body is not None:
                return body
    except Exception:  # pylint: disable=broad-except
        # A picture is decoration. Whatever the device did, the clip is
        # still listed and still plays.
        _LOGGER.debug("No picture for a clip on channel %s", channel, exc_info=True)
    return None


def picture_tag(body: bytes) -> str:
    """What names a picture to a browser that already holds one."""
    return hashlib.sha256(body).hexdigest()[:32]


class DahuaClipThumbnailView(HomeAssistantView):
    """Serve a clip's picture. See the module docstring about auth."""

    url = THUMBNAIL_PATH + "/{entry_id}/{channel}/{start}/{end}"
    name = "api:dahua:clip_thumbnail"

    def __init__(self, hass: HomeAssistant) -> None:
        """Keep hass, because the pictures live there rather than on this instance."""
        self.hass = hass

    @callback
    def _coordinator(self, entry_id: str, channel: int):
        """The channel as it is set up now, or None where it is not."""
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            return None
        coordinator = entry_coordinators(entry).get(channel)
        # Retired is set as an unload begins, before the entry lets go of it.
        if coordinator is None or getattr(coordinator, "retired", False):
            return None
        return coordinator

    @callback
    def _forget_with(self, entry_id: str) -> None:
        """Have the entry's pictures dropped when it unloads. Asked for once."""
        listening = self.hass.data.setdefault(DATA_THUMBNAIL_ENTRIES, set())
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry_id in listening or entry is None:
            return
        listening.add(entry_id)
        entry.async_on_unload(lambda: async_forget_entry(self.hass, entry_id))

    async def get(
        self, request: web.Request, entry_id: str, channel: str, start: str, end: str
    ) -> web.Response:
        """Return the picture, made small, or 404 where the device has none."""
        window = still_window(start, end)
        if window is None or not channel.isdecimal():
            raise web.HTTPNotFound
        kept = self.hass.data[DATA_THUMBNAILS]
        # Kept by where the clip starts, which is what chooses its picture. The
        # clip still being recorded ends later each time the day is listed, and
        # with its end in the key every listing asked the device for it again.
        key = (entry_id, int(channel), start)
        # Before the kept picture is looked at: it belongs to the coordinator
        # it was fetched through, and that may no longer be the one there.
        coordinator = self._coordinator(entry_id, int(channel))
        held = kept.get(key)
        if held is not None and held[0] is not coordinator:
            del kept[key]
            held = None
        if coordinator is None:
            raise web.HTTPNotFound
        if held is None:
            body = await async_make_picture(
                self.hass, coordinator, int(channel), window
            )
            # The entry can be reloaded while the device is answering. What
            # came back then is the old camera's, and is neither kept nor shown.
            if (
                body is None
                or self._coordinator(entry_id, int(channel)) is not coordinator
            ):
                raise web.HTTPNotFound
            held = kept[key] = (coordinator, picture_tag(body), body)
            self._forget_with(entry_id)
            while len(kept) > THUMBNAILS_KEPT:
                kept.popitem(last=False)
        else:
            kept.move_to_end(key)
        _, tag, body = held
        # Asked for every time, and answered briefly when nothing has changed:
        # a copy the browser may use unasked would outlive the camera.
        known = any(
            theirs.value in (tag, "*") for theirs in request.if_none_match or ()
        )
        response = (
            web.Response(status=304)
            if known
            else web.Response(body=body, content_type="image/jpeg")
        )
        response.etag = tag
        response.headers["Cache-Control"] = "private, no-cache"
        return response
