"""Dahua API Client."""

import asyncio
import contextvars
import datetime
import hashlib
import logging
import os
import re
import socket
import time
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from copy import deepcopy
from datetime import time as datetime_time

import aiohttp
from homeassistant.exceptions import HomeAssistantError
from multidict import CIMultiDict
from yarl import URL

from .audio import (
    AUDIO_CONTROLS,
    audio_config_key,
    validate_audio_bool,
    validate_audio_percentage,
)
from .const import (
    ALL_EVENTS,
    DOMAIN,
    DOORBELL_CHIME_WRITES,
    EXPOSURE_ANTI_FLICKER_OPTION_BY_VALUE,
    EXPOSURE_COMPENSATION_MAX,
    EXPOSURE_COMPENSATION_MIN,
    EXPOSURE_MODE_OPTION_BY_VALUE,
    LEGACY_EXPOSURE_MODE_VALUE_BY_OPTION,
    VIDEO_COLOR_STYLE_VALUE_BY_OPTION,
    VIDEO_IMAGE_CONTROL_TABLE,
    VIDEO_IMAGE_CONTROL_TABLES,
)
from .dahua_utils import name_motion_clips, smart_motion_window
from .dhip import DhipLoginRefused, DhipTransport
from .digest import DigestAuth
from .ivs import ivs_rule_index
from .profile import (
    PROFILE_MANAGEMENT_VALUES_BY_OPTION,
    ProfileScheduleTimes,
    canonicalize_video_in_mode,
    profile_management_table_with_option,
    profile_schedule_table_with_times,
    resolve_profile_management_table,
    resolve_profile_schedule_table,
    resolve_video_in_mode_table_owner,
    video_in_mode_row_depth,
)
from .rpc2 import RPC2_LOGIN_METHOD, DahuaRpc2Client, Rpc2MethodRefused

# An indoor monitor's call settings: do not disturb, and the volumes (#949, #998).
VTH_PHONE_TABLE = "VideoTalkPhoneGeneral"
from hashlib import md5
from urllib.parse import quote, unquote

from . import request_tally
from . import white_light_override as wlo

_LOGGER: logging.Logger = logging.getLogger(__package__)

TIMEOUT_SECONDS = 20
# Listing a day's recordings is one request per hundred files, and a camera
# recording a file per event has thousands (#1265).
FIND_RECORDINGS_TIMEOUT_SECONDS = 60
# How long the clips of a day wait to be told which of them show a person or a
# vehicle (#1316). They are listed without it when it does not come.
SMART_MOTION_TIMEOUT_SECONDS = 15

# The most pictures read for one clip's thumbnail. A recorder was measured to
# keep one a second, and the finder's cap drops the oldest, which is the one
# wanted: so this is well over the seconds asked about.
CLIP_STILLS_PER_LOOKUP = 100

# The most that is read as one stored picture (#1316). The largest measured, on a
# DHI-NVR5464, was 1.4 MB, and what is read is held in memory whole. Counted on
# what arrives, never on what the device announces: see `_read_still`.
CLIP_STILL_MAX_BYTES = 20_000_000

# What every JPEG begins with.
JPEG_START = b"\xff\xd8"


class ResponseTooLarge(Exception):
    """A device answered with more than what was asked for could be."""


async def _read_still(
    response: aiohttp.ClientResponse, url: str, max_bytes: int
) -> bytes:
    """Read a stored picture, whatever size the device announces for it (#1316).

    A DHI-NVR5216-16P-4KS2E on 4.002.0000000.8.R, build 2024-10-30, announced
    133,103,616 bytes for a picture, sent the 1,447,751 it has and closed the
    connection: ten downloads of two pictures, each the same size every time and
    each opening as a picture. aiohttp reports that close as a ClientPayloadError,
    after handing over what came, so what came is returned. Whether it is a whole
    picture is for the decoder to say: one that was cut off does not decode.

    An answer announced as longer than `max_bytes` has to begin as a JPEG, or it
    is dropped at its first bytes: a device that means the size it gives is
    sending a recording. Any answer is dropped on passing `max_bytes`.
    """
    announced = response.content_length or 0
    body = bytearray()
    try:
        async for part in response.content.iter_chunked(65536):
            body += part
            if announced > max_bytes and not body.startswith(JPEG_START[: len(body)]):
                raise ResponseTooLarge(
                    "{0} is {1} bytes and no picture, and at most {2} are read".format(
                        url, announced, max_bytes
                    )
                )
            if len(body) > max_bytes:
                raise ResponseTooLarge(
                    "{0} is over the {1} bytes that are read".format(url, max_bytes)
                )
    except aiohttp.ClientPayloadError:
        if not body:
            raise
        _LOGGER.debug(
            "%s was announced as %s bytes and ended after %s",
            url,
            announced,
            len(body),
        )
    return bytes(body)


# How long before a request's own deadline the RPC2 fallback inside it gives up.
#
# The fallback runs inside the request's `asyncio.timeout`, so without a deadline
# of its own a slow RPC2 read is cut off by that one: the task is cancelled, and
# `CancelledError` is not an `Exception`, so the handler that is there to report
# the original refusal never sees it and the caller gets a `TimeoutError` it does
# not catch. Measured rather than reasoned, by patching TIMEOUT_SECONDS down and
# sleeping through it. Two seconds because the point is only to lose the race
# with the outer deadline, not to be a budget anybody tunes.
RPC2_FALLBACK_MARGIN_SECONDS = 2

# Config tables a write must not take the RPC2 route for, whatever the CGI
# answer was.
#
# These are addressed by their array index, and the same rule can report a
# different index between a whole-table and a per-channel read on this firmware
# (#824). An index resolved from the CGI URL and applied to an RPC2 read could
# therefore write the wrong rule, and a read back of the row that was asked for
# would agree that it worked. `_request` pins the READ of VideoAnalyseRule to
# CGI for the same reason; this is the write half of that pin.
RPC2_WRITE_PINNED_TO_CGI = ("VideoAnalyseRule", "RemoteVideoAnalyseRule")

# Unsupported table/method responses. LightingScheme returned 268959743 on
# IPC-Color4K-X, DHI-NVR5464 and VTO2000A; CGI refusals vary between 400 and
# 500. Decide absence from the RPC2 table read, not the CGI HTTP status.
RPC2_TABLE_ABSENT_CODES = frozenset({268632064, 268959743})

# What eventManager.getEventIndexes is refused with over RPC2 while nothing is
# active. Measured on a DHI-NVR5464-16P-EI: 98 of 120 answers, each `[0]` in
# between lining up with the motion its event stream reported. It is the code
# above too, and a VTH5221D gives it for every event it does not have, so on its
# own it does not say "quiet".
RPC2_NO_EVENTS_CODE = 268959743

# The event stream asks the device to heartbeat at this interval, so a socket
# that has delivered nothing for a comfortable multiple of it has stalled.
EVENT_STREAM_HEARTBEAT_SECONDS = 5
EVENT_STREAM_READ_TIMEOUT_SECONDS = 60
# How often to ask an RPC2-only device which events are active. Measured on an
# SL300: a VideoMotion state lasted 11s and SmartMotionHuman 46s, so two
# seconds cannot miss one, and 130 rounds over five minutes drew no complaint
# from the device. One request per selected code per round is the cost.
RPC2_EVENT_POLL_SECONDS = 2
# getEventIndexes takes one code per request, so a wide event selection costs a
# lot of round trips. Bound the rate and stretch the cycle instead of hammering a
# small camera: 42 codes at a 2s cycle would be 20 requests a second.
RPC2_EVENT_MAX_REQUESTS_PER_SECOND = 5
# A cycle longer than this can miss a short event, so say so rather than quietly
# polling too slowly to be useful.
RPC2_EVENT_SLOW_CYCLE_SECONDS = 5
# After this long with nothing active, ease off. Motion is bursty, so the fast
# rate only earns its keep near an event, and the fast rate is expensive: nine
# default codes at a 2s cycle is about 4.5 requests a second, forever, against a
# small camera -- some two orders of magnitude above anything else here. #603 is
# the shape where one of these boxes runs out of whatever it runs out of and
# stops answering.
RPC2_EVENT_IDLE_AFTER_SECONDS = 120
# How slowly, when idle. Bounded by the shortest event actually measured on one of
# these devices rather than picked: #779 reports VideoMotion lasting 11s and
# SmartMotionHuman 46s, so an idle poll at this interval still sees both. It snaps
# back to the fast cycle the moment anything goes active.
#
# 6 rather than 8 on @matthewdva's judgement in #783: 8 leaves three seconds of
# margin against that 11s event and 6 leaves five, and it is their device and
# their measurement. Backing off past 11 would start buying request rate with
# missed events, which is the wrong way round.
RPC2_EVENT_IDLE_POLL_SECONDS = 6
# "session is out of date"; same code _direct_coaxial_rpc2 recovers from.
RPC2_SESSION_EXPIRED_CODE = 287637504
# How many cycles in a row a code has to be refused before the poll gives up on
# it. One refusal used to be enough, and the refusal did not have to say the
# device does not know the code -- a busy recorder, a request the device thought
# too long, a login that had just gone stale, any of them cost that event type
# for the life of the entry with only a debug line to say so. Three consecutive
# cycles is a few seconds on any selection and distinguishes "will not" from
# "not just now".
RPC2_EVENT_REFUSALS_BEFORE_DROPPING = 3
# The CGI stream proves the transport is alive with the heartbeat it asks the
# device for. The RPC2 poll has no such thing to forward, and a quiet camera
# would otherwise deliver nothing for a whole stream lifetime -- which
# DahuaHostEventStream reads as a silent stream, warns about, and backs off from
# for up to ten minutes. So a successful cycle sends this instead. on_receive
# records transport activity before it parses, and this parses to no event.
RPC2_EVENT_HEARTBEAT = b"Heartbeat\r\n"

# getEventIndexes can answer more than a channel. A DH-IPC-HDW2849TM-S-IL on
# 3.120 with three intrusion rules on its one channel answered 131072
# (0x20000) and 196608 (0x30000) while someone was in a zone, one entry per
# active rule, and its own event stream reported index=0 for the same events
# (#1176). The high bits look like the rule; the low 16 are the channel. Read
# whole, no channel matched and the event was dropped.
#
# Decoded for the measured code only. Another code's index is not known to
# be packed this way, and some carry something else entirely: AlarmLocal's
# is a terminal, and can be -1. Those are passed through untouched.
EVENT_INDEX_CHANNEL_MASK = 0xFFFF
EVENT_INDEX_PACKED_CODES = frozenset({"CrossRegionDetection"})


def event_index_channel(code: str, raw: int) -> int:
    """The channel an index from getEventIndexes for `code` belongs to."""
    if code not in EVENT_INDEX_PACKED_CODES or raw <= EVENT_INDEX_CHANNEL_MASK:
        return raw
    channel = raw & EVENT_INDEX_CHANNEL_MASK
    _LOGGER.debug(
        "getEventIndexes answered %d (0x%X) for %s, read as channel %d",
        raw,
        raw,
        code,
        channel,
    )
    return channel


# How few rows a getEventIndexes answer can have and still be recognised as
# one state per channel. See `event_index_rows_are_channel_states`: below
# three, the two shapes can spell the same answer.
EVENT_INDEX_STATE_ROWS_MINIMUM = 3


def event_index_rows_are_channel_states(rows) -> bool:
    """Whether a getEventIndexes answer is one 0/1 state per channel.

    `rows` is the answer as (position, value) pairs, in the order sent.

    The answer comes in two shapes, and they mean opposite things.

    **A list of what is active.** Each value is an active index and there is a
    row only for those. Measured on a DHI-NVR5464-16P-EI: `channels[0]=14`
    while channel 14 saw motion, and `Error: No Events` with nothing active.
    This is the shape every caller here was written for.

    **A state for every channel.** The position is the channel and the value
    says whether it is active. Measured by @hakkitorlakcik on a
    DHI-NVR2108HS-8P-S2 on 3.205 (#1233), for VideoMotion, with nothing else
    connected to the recorder:

        idle                     channels[0]=0 ... channels[7]=0
        someone passing ch 2     channels[2]=1, the other seven 0
        someone passing ch 7     channels[7]=1, the other seven 0

    Read as the first shape, that recorder had channel 0 in motion for ever,
    channel 1 in motion whenever anything moved anywhere, and channels 2 to 7
    never.

    **Told apart from the answer alone.** A list of active indexes names each
    one once, so three or more rows that are all 0 or 1 cannot be one: it
    would have to repeat itself. So that, with the positions counting up from
    0, is the state shape, and anything else is read as a list, as before.

    What that leaves undecided is a device that answers in states and has one
    or two channels: `channels[0]=0` is "idle" in one shape and "channel 0 is
    active" in the other, and nothing in the answer says which. Such an
    answer is still read as a list. No device has been seen to send it.
    """
    if len(rows) < EVENT_INDEX_STATE_ROWS_MINIMUM:
        return False
    return all(
        position == expected and value in (0, 1)
        for expected, (position, value) in enumerate(rows)
    )


def event_indexes_from_rows(code: str, rows) -> set:
    """The active channels in a getEventIndexes answer, in either shape."""
    if event_index_rows_are_channel_states(rows):
        return {position for position, value in rows if value}
    return {event_index_channel(code, value) for _position, value in rows}


# One NVR carries a config entry per channel, and every entry sets itself up at
# the same moment. Dahua's HTTP server is small: a dozen simultaneous CGI calls
# can wedge it, and because the entries then fail together they retry together,
# so the burst repeats and the device never recovers. Cap concurrent requests
# per host, shared across every client for that address.
MAX_CONCURRENT_REQUESTS_PER_HOST = 2
_HOST_LIMITS: dict = {}

# How long a request may wait for one of those slots before it gives up.
#
# The cap above is this integration's own politeness, not a limit the device
# announced, so time spent queueing for it must not be charged to the device's
# clock. It was: every call site started `asyncio.timeout(TIMEOUT_SECONDS)` and
# *then* queued for the semaphore, so on a recorder with enough channels the
# back of the queue expired without ever being sent. Measured on a 19 channel
# Amcrest NV5232E-16P in #1043: 1 channel of 19 set up, and the log filled with
# timeouts naming a device that was answering everything it was actually asked.
#
# The wait needs a ceiling of its own all the same. A device that accepts
# connections and then says nothing holds each slot for TIMEOUT_SECONDS, and
# with the queue two wide a deep fan-out would otherwise grow with its own
# depth: measured at 50s for a hundred reads, and it keeps going up.
#
# Three times TIMEOUT_SECONDS, which is a measurement rather than a guess. One
# getConfig on a DHI-NVR5464-16P-EI costs a median 0.14s, so the deepest poll
# reported so far -- 19 channels of around twenty reads each -- is 380 reads and
# drains in about 26s two at a time. That is what has to fit under the ceiling,
# and at TIMEOUT_SECONDS it did not, which is the bug. 60s leaves better than
# twice that headroom while still bounding a wedged fan-out at roughly 80s.
#
# Longer than DEFAULT_SCAN_INTERVAL on purpose: a coordinator schedules its
# next refresh when the current one finishes (`_schedule_refresh` is called at
# the end of `_async_refresh`), so a slow poll delays the next one rather than
# stacking up behind it.
MAX_QUEUE_WAIT_SECONDS = 3 * TIMEOUT_SECONDS


# Whether a request got past the per-host queue before the caller gave up.
#
# Home Assistant allows a camera CAMERA_IMAGE_TIMEOUT, which is 10 seconds, and
# then cancels. Our own budget is longer on both legs: MAX_QUEUE_WAIT_SECONDS
# for a slot and then TIMEOUT_SECONDS for the device. So a still can be
# abandoned either while it is still queued behind the cap of
# MAX_CONCURRENT_REQUESTS_PER_HOST, or after it reached the device and the
# device was slow. Those have opposite fixes and look identical from outside:
# the cancellation arrives as a CancelledError, which is a BaseException, so
# none of the usual handlers see it and nothing is logged at all (#1197).
#
# A ContextVar rather than an attribute on the client, because one client
# serves every channel on a host and several requests are in flight at once;
# an attribute would be written by whichever of them got a slot last. Context
# follows the task, and each camera request is its own task, so the value a
# caller reads is the one its own request set.
REQUEST_REACHED_DEVICE = contextvars.ContextVar(
    "dahua_request_reached_device", default=False
)

# A remote IVS write replaces a whole channel table. Entries for the same NVR
# must serialize the fresh read and write together, even if they use different
# RPC2 sessions or credentials.
_HOST_REMOTE_IVS_LOCKS: dict[tuple[str, int], asyncio.Lock] = {}

# One lock per device over its lighting tables. Keyed by device rather than
# held on the client, because LightingScheme and Lighting_V2 are the device's
# and a client is per channel: two channels of one recorder each holding their
# own lock excluded each other from nothing. The turn-on saves its recovery
# mode before it writes the camera, on purpose, so without this another
# channel's poll can reconcile that key away in the gap and leave the camera
# in WhiteMode with nothing to go back to.
_HOST_LIGHTING_SCHEME_LOCKS: dict[str, asyncio.Lock] = {}
_HOST_VIDEO_IN_MODE_LOCKS: dict[str, asyncio.Lock] = {}

# One RPC2 config-write transaction at a time per device. Every write over RPC2
# here reads a table and puts it back -- the fallback in `_rpc2_fallback_write`
# sends the whole table, `_rpc2_set_config_value` edits one field of the table
# it just read -- and two of those at once lose one of the two changes: both
# read the same table, the second sends a copy taken before the first wrote,
# and both read back a value they each asked for. Measured by @rroller on
# #1191, with `MotionDetect[0].Enable` and `Sensitivity` written together:
# both callers were told OK and motion detection ended up disabled.
#
# Keyed by DEVICE, not by `_rpc2_key()`: the username is part of a session, not
# of a config table, so two entries on one device with different credentials
# write the same rows and have to take turns. Per device rather than per table
# because one write may name fields of two tables and nothing here needs the
# throughput -- an RPC2 config write happens when somebody presses something.
_HOST_RPC2_CONFIG_WRITE_LOCKS: dict[str, asyncio.Lock] = {}

# One clip at a time per speaker, keyed by device and channel.
_HOST_SPEAKER_LOCKS: dict[tuple, asyncio.Lock] = {}

# Whole-table call-setting writes must preserve other in-flight changes,
# including writes from another client or user on the same monitor.
_HOST_VTH_PHONE_LOCKS: dict[str, asyncio.Lock] = {}

# The same, for VTOInfo. Keyed by device rather than by client, because the two
# entities that write this table belong to different HA platforms: a platform's
# PARALLEL_UPDATES serialises its own entities and says nothing about anyone
# else's, and the select and the number here are one of each. Read-modify-write
# is the only safe shape on a VTH (see _async_set_vto_slot_field), so without
# this both callers copy the same table and the later write puts back the
# other's old value, having answered True for its own.
_HOST_VTO_INFO_LOCKS: dict[str, asyncio.Lock] = {}

# Pushing audio to a device's speaker. `singlepart` is a stream rather than an
# upload: the device plays what arrives as it arrives, sends no status line of
# any kind, and leaves the socket open. Measured on a VTO2000A, where an
# unknown action on the same CGI is refused in 0.26s while this one is simply
# held. So the client owns the rate, decides when the clip has ended, and
# closes; there is no response to read success from.
AUDIO_POST_PATH = "/cgi-bin/audio.cgi?action=postAudio&httptype=singlepart&channel={0}"

# How long to listen for an answer that is not expected, after the last byte.
# Only a device that refuses -- a wrong codec, a busy talk channel -- is
# expected to say anything at all, and this is how long it is given to.
AUDIO_REFUSAL_GRACE_SECONDS = 2.0

# How finely the clip is fed to the device. Ten writes a second is small enough
# that a device consuming in real time is never more than 100ms ahead of its
# buffer, and coarse enough not to spend a syscall per 100 bytes.
AUDIO_WRITES_PER_SECOND = 10

# How much slower than its declared rate a device may drain and still be given
# the whole clip. Four, because that is the size of the mistake actually on
# offer: 16-bit PCM at 16 kHz is 32000 bytes a second and A-law at 8 kHz is
# 8000, so a caller who names the wrong one of those two is out by exactly this
# factor. Tolerating it matters more than it sounds: a push given up on part
# way is the shape a VTO2000A was found hung after, so a caller who guesses the
# rate high should hear slow audio rather than risk that.
AUDIO_SLOWEST_TOLERATED = 4.0

# No progress at all for this long means the device has stopped taking audio,
# whatever rate was declared. Distinct from the ceiling above: that one bounds
# a device draining slowly, this one catches one that has stopped, and only the
# second is worth giving up on quickly.
#
# Spelled out rather than aliased to TIMEOUT_SECONDS, which it equals, because
# the two are patched separately in tests and an alias bound at import time
# would quietly ignore one of them. It must not exceed the flat part of the
# ceiling, or a device that never takes a byte would be reported as playing
# slowly instead of as never having started.
AUDIO_STALL_SECONDS = 20.0

# How often the send is looked in on while it runs. Only the granularity of the
# two limits above, so it wants to be well under either.
AUDIO_PROGRESS_CHECK_SECONDS = 1.0


def _describe_client_error(exception) -> str:
    """The shortest thing that says whether asking again could ever work.

    An aiohttp.ClientResponseError carries the status the device answered with, and
    that is the only part of it worth a log line: 400 and 404 mean this device does
    not serve the request, 500 and a refused connection mean it might next time.

    Anything else is named by its class rather than its text. A connector error's
    str() is a paragraph containing the host, the port and sometimes a certificate,
    and the URL is already on the line.
    """
    status = getattr(exception, "status", None)
    if status is not None:
        message = getattr(exception, "message", "") or ""
        return "HTTP %s%s" % (status, " %s" % message if message else "")
    return type(exception).__name__


def rpc2_refusal_is_a_stale_login(refused) -> bool:
    """Whether this refusal means the login is no good and a new one would help.

    Three places had to decide this and they did not agree.
    `_direct_coaxial_rpc2` matched the code *or* a message saying the session was
    out of date, because it had met a device that said so in words. The RPC2 event
    poll matched only the code, in both of its handlers -- so the same device,
    refusing the same way, recovered on one path and had the refusal turned into a
    closed event stream on the other.

    Matching on the message rather than on a second code number is deliberate.
    287637504 is the only session code that is documented anywhere; the numbers
    circulating for other session states are not, and inventing one would make a
    refusal that means something else entirely look like a session problem, which
    spends a login and hides the real reason. What the device says about a session
    is evidence. What its code number might have been is not.
    """
    if getattr(refused, "code", None) == RPC2_SESSION_EXPIRED_CODE:
        return True
    message = getattr(refused, "message", None)
    return isinstance(message, str) and "session" in message.lower()


def rpc2_refusal_is_a_failed_login(refused) -> bool:
    """Whether the device refused the login rather than the call.

    Every RPC2 read logs in first, so a login the device declines surfaces at
    the caller as a refusal of whatever that caller was reading. Taken from
    @Masterz69's log on https://github.com/rroller/dahua/issues/1159: a camera
    out of login slots answered `global.login` with `InterfaceNotFound`, and the
    siren read reported the camera as not serving `CoaxialControlIO.getStatus`,
    which the device had said nothing about.

    Asked by method rather than by code or message on purpose. The codes a
    declined login carries are not documented and differ between the reports,
    while the method is what this client itself sent, so it is the one part of
    the refusal that is not the device's choice of words.

    A **stale** login is a different question, answered by
    `rpc2_refusal_is_a_stale_login` above: that one is worth a retry and this
    one is not.
    """
    return getattr(refused, "method", None) == RPC2_LOGIN_METHOD


async def drop_stale_rpc2_login(holder, login_task) -> None:
    """Tear down the shared login we were holding, so the next use logs in again.

    Another caller may already have replaced it while our request was in flight,
    so the login we are dropping is identified by the task we started with. Do
    not tear down its replacement: that turns one expiry into two.

    Everything goes through getattr because three call sites hand this a
    stand-in holder in the tests rather than a _SharedRpc2Session.
    """
    if getattr(holder, "task", None) is not login_task:
        return
    holder.task = None
    client = getattr(holder, "client", None)
    if client is not None:
        client._session_id = None
        ptz_objects = getattr(client, "_ptz_objects", None)
        if ptz_objects is not None:
            ptz_objects.clear()
    keepalive = getattr(holder, "keepalive", None)
    holder.keepalive = None
    if keepalive is not None and not keepalive.done():
        keepalive.cancel()
        await asyncio.gather(keepalive, return_exceptions=True)


def _remote_ivs_lock(device: str, channel: int) -> asyncio.Lock:
    key = (device, channel)
    lock = _HOST_REMOTE_IVS_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _HOST_REMOTE_IVS_LOCKS[key] = lock
    return lock


def _lighting_scheme_lock(device: str) -> asyncio.Lock:
    """This device's lighting tables, shared by every channel's client."""
    lock = _HOST_LIGHTING_SCHEME_LOCKS.get(device)
    if lock is None:
        lock = asyncio.Lock()
        _HOST_LIGHTING_SCHEME_LOCKS[device] = lock
    return lock


def _rpc2_config_write_lock(device: str) -> asyncio.Lock:
    """This device's RPC2 config writes, shared by every client talking to it."""
    lock = _HOST_RPC2_CONFIG_WRITE_LOCKS.get(device)
    if lock is None:
        lock = asyncio.Lock()
        _HOST_RPC2_CONFIG_WRITE_LOCKS[device] = lock
    return lock


def _speaker_lock(device: str, channel_number: int) -> asyncio.Lock:
    """One speaker, so one clip at a time on it.

    Keyed per device *and* channel, which is the scope the hardware has. A
    doorbell has one of each and the distinction costs it nothing, but a
    recorder addresses a different camera per channel and each of those has a
    speaker of its own, so a per-device lock would make eight independent
    speakers queue behind one another. Scope is the recurring bug in this
    integration and the cheap direction to be wrong in is the narrow one.

    Per device rather than per address because two boxes behind one IP on
    different ports are not each other (#1084).
    """
    key = (device, channel_number)
    lock = _HOST_SPEAKER_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _HOST_SPEAKER_LOCKS[key] = lock
    return lock


def _device_key(address: str, port) -> str:
    """One device.

    Two Dahua boxes can sit behind one IP on different ports -- a bridge
    forwarding 80/554 to one and 81/555 to another. Everything that identifies a
    device, rather than the network path to it, has to say which one.

    The port is normalised because a config entry stores it as a string while
    callers pass an int, and "192.168.0.175:80" must not be a different device
    from "192.168.0.175:80".
    """
    try:
        port = int(port)
    except (TypeError, ValueError):
        pass
    return f"{address}:{port}"


def _host_limiter(address: str) -> asyncio.Semaphore:
    """Returns the semaphore shared by every client talking to this address."""
    limiter = _HOST_LIMITS.get(address)
    if limiter is None:
        limiter = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS_PER_HOST)
        _HOST_LIMITS[address] = limiter
    return limiter


# A move's start and its stop do not wait in that queue (#1326).
#
# ptz.cgi turns the camera from a start until a stop, so how far it goes is how
# long the stop takes to arrive. The queue above is first come, first served,
# and a poll puts every one of its reads in it at once. A stop sent just after
# a poll began therefore waited for all of them: on an IP8M-2899EW-AI whose
# poll takes 8.3 seconds the debug log shows the stop written 1.2 seconds after
# the start, the poll finishing 7.3 seconds after that, and the reporter saw
# the camera turn about half a circle. A start caught the same way moved the
# camera 7.5 seconds after the press.
#
# So these two requests have a lane of their own, one wide. It costs the device
# one request beyond the cap above, for the moment somebody is steering, and
# never more than one: presses still reach it in the order they were made. A
# preset is not a move in this sense. Nothing has to stop it, so it waits its
# turn like any other write.
MAX_CONCURRENT_MOVES_PER_HOST = 1
_HOST_MOVE_LIMITS: dict = {}
_PTZ_MOVE = re.compile(
    r"/cgi-bin/ptz\.cgi\?action=(?:start|stop)&channel=\d+&code=(?!GotoPreset&)"
)


def _host_move_limiter(address: str) -> asyncio.Semaphore:
    """Returns the lane a move's start and stop take on this address."""
    limiter = _HOST_MOVE_LIMITS.get(address)
    if limiter is None:
        limiter = asyncio.Semaphore(MAX_CONCURRENT_MOVES_PER_HOST)
        _HOST_MOVE_LIMITS[address] = limiter
    return limiter


# The digest challenge a device hands out is not per connection: any request
# with the right credentials can use it. Eleven config entries for one NVR were
# each taking a 401 to get their own copy of the same challenge, at exactly the
# moment the device is least able to spare the round trips.
#
# Sharing it also fixes the nonce count. Digest asks the client to send a
# strictly increasing nc for a given nonce; eleven clients each counting from
# one against the same nonce is what replay protection exists to reject.
_HOST_DIGEST_STATE: dict = {}


# One RPC2 login, shared by every config entry for a host, because a Dahua box
# keeps a finite session table and writes a line to its own log for every login.
# That log line is the cost this transport exists to remove, so eleven channels
# of one NVR opening eleven sessions would hand most of the saving straight
# back -- the same arithmetic that made the digest challenge worth sharing.
#
# Keyed by user as well as host: a session id is obtained with the password and
# scoped to that user's rights, so it is even less shareable than a challenge.
_HOST_RPC2: dict = {}

# What the RPC2 poll last reported active, per host, as {(code, index)}.
#
# This is module state on purpose. The set used to be local to the poller, so
# every restart began empty -- and a Start that was followed by a transport
# failure was never given its Stop, because the replacement poller saw an
# inactive device and had nothing to compare it against. The ordinary motion
# sensor has no auto-off, so it stayed on until the next full motion event.
# Keyed by host rather than held on the client, so the scheduled stream recycle
# and a change of owning entry both inherit it.
_HOST_RPC2_EVENT_STATE: dict[str, set] = {}

# What the RPC2 event poller is doing for a host, so a diagnostics dump can say which
# event transport is actually carrying events and what it is watching. Written here and
# read only by diagnostics; nothing depends on it, and an absent entry means the poller
# has never run for that address in this process.
#
# It exists because the poller is the *second* event transport. #780 added it for
# devices that serve no CGI at all, and a dump said nothing whatsoever about it, so a
# reporter whose events had stopped could not tell a dead transport from a quiet one.
_HOST_RPC2_EVENT_POLL: dict[str, dict] = {}

# Whether RPC2 has already proven it cannot serve a host. A per-client verdict
# meant eleven channels each rediscovering it, which is eleven failed logins
# against a device that has just said it cannot do this.
_HOST_RPC2_UNAVAILABLE: set = set()

# (rpc2 key, config table) pairs the device answered but declined. Kept apart
# from _HOST_RPC2_UNAVAILABLE on purpose: one table it will not serve says
# nothing about the rest, and writing the host off for it costs a login on
# every later read.
_RPC2_TABLE_UNAVAILABLE: set = set()

# Hosts whose /cgi-bin/ config endpoint cannot answer a config read. Two ways in,
# and the name is about the older one:
#
#   * the endpoint is not there at all -- an SL300 answers 404 to
#     configManager.cgi as readily as to eventManager.cgi;
#   * the endpoint answers and the answer is unreadable -- #1176's camera appends
#     a whole second HTTP response to every authenticated reply, and no HTTP
#     parser accepts that, so nothing of the answer reaches this integration.
#
# Reads for these go over RPC2 without waiting for the use_rpc2 option to be
# turned on, because on such a device that option is not a preference, it is the
# only transport. Learnt from the first refusal rather than probed at setup, and
# not remembered across a restart, so a firmware update that fixes either one is
# picked up by paying one refusal again.
_HOST_CGI_CONFIG_ABSENT: set = set()

# (device, channel, profile) the whole-channel `Lighting[ch]` read left out
# while the direct read `Lighting[ch][p]` had rows for it. That profile of that
# channel is read directly from then on, without asking the channel read first.
#
# Per channel, and only this one direction. A channel read without a profile
# is never believed on its own: the direct read is asked every time, because
# nothing one channel's answer carries shows another channel's is complete
# (rroller on #1247, twice).
_LIGHTING_LEFT_OUT: set = set()

# Devices a READ has shown to answer CGI in a way no HTTP parser accepts
# (#1176). Narrower than the set above on purpose, and keyed by device rather
# than by account because it is the firmware that does it.
#
# It exists for the one request that cannot be asked twice. A read that came
# back unreadable is simply asked again over RPC2, and a config write is checked
# by reading the table first. A reboot has nothing to read back, so `reboot()`
# has to know BEFORE it sends anything whether this device's CGI answer will be
# readable, and only an earlier read can tell it. Learnt from identity reads,
# config reads and the event subscription, never from the reboot itself.
_HOST_CGI_UNREADABLE: set = set()

# Hosts where an RPC2 field write has been seen to take the rest of its table
# with it.
#
# A one-field `configManager.setConfig` edits the table in place on a
# DHI-NVR5464 and on a VTO2000A, and on a VTH5221D it REPLACED the whole table
# and still answered `result: true`, so which of the two a device does is
# firmware rather than protocol. `_rpc2_fallback_write` reads the table, writes
# the field and reads the table back, and a host whose other keys did not
# survive that is added here: the write it was asked for has already been
# reported as refused, and a second one would have less left to lose.
#
# Keyed by DEVICE, not by `_rpc2_key()`, for the same reason the config-write
# lock is: what a one-field write does to a table is a fact about the firmware,
# and a second entry signed in as another user would otherwise be told nothing
# and try the route again on a device already known to lose keys to it.
_HOST_RPC2_WRITES_UNSAFE: set = set()

# The device states its own keepalive interval in the login reply. Ask slightly
# inside it, the way the VTO keepalive already does.
RPC2_KEEPALIVE_MARGIN_SECONDS = 5
RPC2_KEEPALIVE_FALLBACK_SECONDS = 60


class _SharedRpc2Session:
    """One login, and the keepalive holding it open, for one host and user.

    The login is registered as a task before it is awaited, so eleven channels
    waking together share the one in flight rather than each starting another.
    That is the same move _SharedRead makes, for the same reason.
    """

    __slots__ = ("client", "keepalive", "proved", "refs", "session", "task")

    def __init__(self, session: aiohttp.ClientSession, client, task) -> None:
        self.session = session
        self.client = client
        self.task = task
        self.refs = 0
        self.keepalive = None
        # (login task, credentials identity, when) for the login the device
        # last accepted on this session. See `note_rpc2_login`.
        self.proved = None


async def _rpc2_keepalive(holder: "_SharedRpc2Session", interval: float) -> None:
    """Hold one login open, so a quiet poll interval does not cost a new one.

    Measured on a DHI-NVR5464-16P-EI: the session survives 90 seconds idle and
    is gone by 150. A device polled every 150-180s -- which is what users are
    told to set to quieten their NVR log -- would therefore log in on every
    poll, which is most of the saving gone.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            await holder.client.request(
                method="global.keepAlive",
                params={"timeout": interval, "active": False},
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # pylint: disable=broad-except
            # Drop the login rather than the holder: the next read logs in
            # again, and the entries still hold their references.
            holder.task = None
            _LOGGER.debug("RPC2 keepalive failed, will log in again on the next read")
            return


def keepalive_needs_starting(task) -> bool:
    """Whether this session still needs a keepalive started for it.

    A finished keepalive is not a running one. The guard here used to be
    `task is None`, which is true exactly once -- so when the keepalive loop
    returned, and it returns on any failed keepalive by design, the slot kept a
    completed task forever and no later read ever started another.

    That failure path is meant to be recoverable: it drops the login so the next
    read logs in again. Without this, the session comes back but the keepalive
    never does, and every subsequent idle gap longer than the device's timeout
    costs a fresh login -- quietly, because nothing is broken enough to log.
    """
    return task is None or task.done()


async def _release_rpc2(key) -> None:
    """Give back one entry's share of a host's session.

    At zero: stop the keepalive before logging out, so it cannot fire one more
    request against a session that is being closed. Cancellation is awaited
    here, unlike elsewhere in this integration, because what follows it depends
    on the task having actually stopped.
    """
    holder = _HOST_RPC2.get(key)
    if holder is None:
        return
    holder.refs -= 1
    if holder.refs > 0:
        return
    del _HOST_RPC2[key]

    if holder.keepalive is not None:
        holder.keepalive.cancel()
        with suppress(asyncio.CancelledError):
            await holder.keepalive
        holder.keepalive = None
    try:
        if holder.task is not None:
            await holder.client.logout()
    except Exception:  # pylint: disable=broad-except
        # A device that will not take the logout will time the session out on
        # its own. Losing the socket matters more than losing the courtesy.
        _LOGGER.debug("RPC2 logout failed for %s", key[0], exc_info=True)
    try:
        close = getattr(holder.client, "close", None)
        if close is not None:
            await close()
    finally:
        if not holder.session.closed:
            await holder.session.close()


# (device, username, password digest) -> the number of the latest request the
# device answered 2xx to while it carried those credentials, counted across
# everything. A number and not a time, so "since the stream began waiting"
# needs no clock: the stream notes the count and looks for a larger one.
#
# Recorded where the device is shown a password and nowhere else. A poll
# finishing is not evidence: one whose reads were all answered from the cache,
# or that had nothing due, sends the device nothing, and the read cache is keyed
# by user and not by password, so an answer in it may have been fetched by an
# entry holding a different password (rroller on #1241).
#
# Two exchanges show the device a password:
#
#   * the digest exchange, on every signed request it answers 2xx;
#   * an RPC2 login, and after it each answer on the session that login opened.
#
# The second is there because some devices have no first: an SL300 answers 404
# to every /cgi-bin/ path, and #1176's camera answers CGI in bytes no parser
# accepts, so neither ever completes a digest exchange. A stream waiting on
# digest evidence alone never attached on them, with its owner reading the
# device successfully throughout (rroller's third review of #1241).
_CREDENTIALS_ACCEPTED: dict = {}
# The same key -> the count at which the device last REFUSED a request carrying
# those credentials. An answer on an RPC2 session shows the device honouring a
# login made earlier, and a session can outlive the password that opened it.
# So once these credentials have been refused, a session they opened before
# that proves nothing more, and only a new login or a signed 2xx does.
_CREDENTIALS_REFUSED: dict = {}
# One count for both, so "before" and "after" need no clock.
_ACCEPTANCES = {"count": 0}
# The password is only ever compared, so it is kept as a digest, salted per
# process so that the value means nothing anywhere else.
_ACCEPTANCE_SALT = os.urandom(16)


def credentials_identity(client):
    """The device and the account a client logs in with, or None.

    Address and port, because two devices can sit behind one address on two
    ports. Username and password, because two entries on one device can hold
    two accounts, or one account with an old password in one of them.

    None for a client that does not say, and nothing is ever taken as proof
    about a None.
    """
    return _identity(
        getattr(client, "_device", None),
        getattr(client, "_username", None),
        getattr(client, "_password", None),
    )


def _identity(device, username, password):
    if device is None or username is None or password is None:
        return None
    digest = hashlib.sha256(
        _ACCEPTANCE_SALT + str(password).encode("utf-8")
    ).hexdigest()
    return (device, username, digest)


def credentials_acceptance_mark() -> int:
    """Where the count of accepted requests stands now."""
    return _ACCEPTANCES["count"]


def note_credentials_accepted(client) -> None:
    """The device has just answered 2xx to a request carrying these credentials."""
    identity = credentials_identity(client)
    if identity is None:
        return
    _note_accepted(identity)


def _note_accepted(identity) -> int:
    _ACCEPTANCES["count"] += 1
    _CREDENTIALS_ACCEPTED[identity] = _ACCEPTANCES["count"]
    return _ACCEPTANCES["count"]


def note_credentials_refused(client) -> None:
    """The device has just answered 401 to an exchange with these credentials."""
    identity = credentials_identity(client)
    if identity is None:
        return
    _ACCEPTANCES["count"] += 1
    _CREDENTIALS_REFUSED[identity] = _ACCEPTANCES["count"]


def note_rpc2_login(device, holder) -> None:
    """The device has accepted the login this shared session was opened with.

    Recorded once per login, against the password **the session** holds. The
    session is shared by device and username, so a second entry with an old
    password reaches the device through the first entry's login, and that says
    nothing about the old password.
    """
    task = getattr(holder, "task", None)
    proved = getattr(holder, "proved", None)
    if task is None or (proved is not None and proved[0] is task):
        return
    rpc2 = getattr(holder, "client", None)
    identity = _identity(
        device, getattr(rpc2, "_username", None), getattr(rpc2, "_password", None)
    )
    if identity is None:
        return
    try:
        holder.proved = (task, identity, _note_accepted(identity))
    except AttributeError:
        # A holder that cannot remember it. The login is still recorded.
        pass


def note_rpc2_login_refused(device, holder) -> None:
    """The device has turned down a login made with this session's password.

    The same fact as a signed 401, learnt on the other transport. Without it
    an account accepted over CGI and then refused at RPC2 login still read as
    accepted to a stream that looked afterwards.
    """
    rpc2 = getattr(holder, "client", None)
    identity = _identity(
        device, getattr(rpc2, "_username", None), getattr(rpc2, "_password", None)
    )
    if identity is None:
        return
    _ACCEPTANCES["count"] += 1
    _CREDENTIALS_REFUSED[identity] = _ACCEPTANCES["count"]


def note_rpc2_answer(holder, login_task) -> None:
    """The device has answered a call on the session `login_task` opened.

    Evidence for the credentials that opened it, unless the device has refused
    those same credentials since: see `_CREDENTIALS_REFUSED`.
    """
    proved = getattr(holder, "proved", None)
    if proved is None or login_task is None or proved[0] is not login_task:
        return
    _task, identity, opened = proved
    if _CREDENTIALS_REFUSED.get(identity, 0) > opened:
        return
    _note_accepted(identity)


def credentials_accepted_since(client, mark: int) -> bool:
    """Whether the device accepted this client's own credentials after `mark`,
    and has not refused them since."""
    identity = credentials_identity(client)
    if identity is None:
        return False
    accepted = _CREDENTIALS_ACCEPTED.get(identity, 0)
    # Newer than the mark, and newer than the last time the device refused
    # this same account. Without the second, an acceptance followed by a
    # signed 401 still read as accepted to a stream that looked afterwards:
    # the acceptance was after its mark, and the refusal that came later was
    # never consulted (rroller's fifth review of #1241).
    return accepted > mark and accepted > _CREDENTIALS_REFUSED.get(identity, 0)


def _digest_state(device: str, username: str) -> dict:
    """The digest state shared by every client for this device and user.

    Keyed by user as well as device because the response digest is built from
    the credentials, and entries for one NVR need not share them. Keyed by
    device rather than address because a nonce is issued by one box and means
    nothing to another that happens to answer on the same IP.
    """
    key = (device, username)
    state = _HOST_DIGEST_STATE.get(key)
    if state is None:
        state = _HOST_DIGEST_STATE[key] = {}
    return state


def rpc2_software_version(params) -> str | None:
    """magicBox.getSoftwareVersion's RPC2 answer, in the shape the CGI gives.

    The CGI answers `version=4.800.0000000.1.R,build:2025-01-23`, and
    get_build_date peels the date off after `build:`. RPC2 answers an object,
    measured on a VTH2421F-P and a DHI-VTO2211G-WP-S2:

        {"version": {"Build": "20250123", "BuildDate": "2025-01-23",
                     "Version": "4.800.0000000.1.R", ...}}

    Only that shape is read. Anything else is None, so the caller falls back
    rather than showing a version made out of a guess.
    """
    version = params.get("version") if isinstance(params, dict) else None
    if not isinstance(version, dict):
        return None
    number = version.get("Version")
    if not isinstance(number, str) or not number.strip():
        return None
    build = version.get("BuildDate")
    if isinstance(build, str) and build.strip():
        return f"{number.strip()},build:{build.strip()}"
    return number.strip()


# The ring tones an indoor monitor has been HEARD to play, by model.
#
# `VTOInfo.VtoNN.RingFile` is a path on the monitor, and the monitor stores
# whatever it is given: there is no list of files to read, and no service that
# lists them (`system.listService` on a VTH5221D has no file manager at all).
# A path to a file that is not there is accepted with `result: true`, reads
# back intact, and **the monitor then rings in silence**.
#
# So only what somebody has stood next to goes here. Measured 2026-11-27 on two
# DHI-VTH5221D (3.000.0012000.0.R) with the owner pressing a VTO2000A's button:
#
#     phone_ring1.pcm   the factory tone, in all twenty slots of both monitors
#     phone_ring2.pcm   a telephone ring
#     phone_ring3.pcm, 4, 5 and 6   accepted, stored, and silent
#
# A model that is not listed gets no select. Another monitor may well carry the
# same two files, or more, and the way to find out is to listen, not to guess:
# the cost of guessing wrong is a doorbell nobody hears.
#
# The name is matched whole, after the spelling and the vendor prefix are taken
# off. It was a substring, which also offered the select on a VTH5221D-S2 and on
# anything else with those eight characters in its name, none of which anybody
# has listened to (rroller's review of #1249). A hardware revision is a
# different monitor until its files have been heard.
VTH_RING_TONES = {
    "VTH5221D": {
        "ring_1": "/mnt/data/Sounds/phoneRing/phone_ring1.pcm",
        "ring_2": "/mnt/data/Sounds/phoneRing/phone_ring2.pcm",
    },
}


def vth_ring_tones(model) -> dict:
    """Option to file path for a monitor of this model, or {} for one not heard."""
    return dict(VTH_RING_TONES.get(_bare_model(model), {}))


def _bare_model(model) -> str:
    """A model as the table spells it: upper case, without `DHI-` or `DH-`."""
    model = str(model or "").strip().upper()
    for prefix in ("DHI-", "DH-"):
        if model.startswith(prefix):
            return model[len(prefix) :]
    return model


def _configured(entry) -> bool:
    """Whether a VTOInfo or VTHRemoteIPCInfo slot holds a device.

    Both tables are fixed-size: a VTH2421F-P has 64 VTHRemoteIPCInfo slots, all
    but the filled ones at 0.0.0.0.
    """
    return isinstance(entry, dict) and entry.get("Address") not in (None, "", "0.0.0.0")


def vth_camera_links(vto_table, camera_table) -> dict:
    """Which camera each VTO's calls open on, and which cameras there are to choose.

    Read from two tables on the VTH. Measured on a VTH2421F-P on 4.800.0000000.1.R:

        VTOInfo.Vto00            {"Address": "<vto>", "MachineAddress": "Main VTO",
                                  "LinkIPC": "", ...}
        VTHRemoteIPCInfo.Ipc32   {"Address": "<ipc>", "MachineAddress": "Front", ...}

    LinkIPC names a camera by its slot key, "Ipc32", the same key RemoteDevice
    uses. Setting it to "Ipc32" made the next call from that VTO open on Front
    instead of the VTO's own picture, on the main monitor and both extensions.
    On one extension LinkIPC was absent rather than empty, which reads as no
    camera.

    ⭐ RingVolume comes out of the same slot, and that is why this reads more
    than its name says: the table is already in hand and a second read of it to
    carry one integer would be a second login on a device that logs every one.
    Measured on two VTH5221D (3.000.0012000.0.R) with the owner listening: both
    monitors turned down to 10 rang audibly quieter than at 70, while
    `VideoTalkPhoneGeneral.RingVolume` stayed at 70 throughout. So the per-VTO
    volume is live, and it is a SEPARATE setting from the monitor-wide one that
    `DahuaMonitorVolumeNumber` already exposes, not a second view of it.

    ⚠ `LinkIPC` is absent from every slot on that 3.000 firmware while
    RingVolume is present on all twenty, so a slot can carry one and not the
    other and neither may stand in for the other's absence.

    Only names, keys and the volume are kept. VTHRemoteIPCInfo also holds each
    camera's login, and none of that leaves here.
    """
    if not isinstance(vto_table, dict) or not isinstance(camera_table, dict):
        raise ValueError(
            "Dahua RPC2 answered without the VTOInfo or VTHRemoteIPCInfo table"
        )
    vtos = {}
    for key, entry in sorted(vto_table.items()):
        if not _configured(entry):
            continue
        link = entry.get("LinkIPC")
        volume = entry.get("RingVolume")
        ring_file = entry.get("RingFile")
        vtos[key] = {
            "name": str(entry.get("MachineAddress") or "").strip() or key,
            "link": link if isinstance(link, str) else "",
            # The path the monitor plays for this door station's calls, or
            # None where the slot has no such field. See VTH_RING_TONES.
            "ring_file": (
                ring_file if isinstance(ring_file, str) and ring_file else None
            ),
            # None rather than a default, so the entity can be withheld from a
            # slot that does not carry one. A slider reading an invented 0 is
            # worse than no slider (#641), and it would be a slider that looks
            # like the monitor is already silent.
            #
            # ⚠ `bool` is an `int` in Python, and a device that answered `true`
            # here would otherwise arrive as the volume 1.
            "ring_volume": (
                volume
                if isinstance(volume, int) and not isinstance(volume, bool)
                else None
            ),
        }
    cameras = {
        key: str(entry.get("MachineAddress") or "").strip() or key
        for key, entry in sorted(camera_table.items())
        if _configured(entry)
    }
    return {"vtos": vtos, "cameras": cameras}


def vto_call_number(room: str) -> str:
    """The number a VTO dials for a room, from the room as a VTH shows it.

    A villa VTH's own room is shown with a `#0` suffix for the main monitor and
    `#1`, `#2` for its extensions. The VTO's web page dials the main monitor
    without the suffix, and `9901` is what was measured on a DHI-VTO2211G-WP-S2:
    it rang the main monitor and both extensions. `9901#0` itself was not dialled.

    Only a trailing `#0` on an otherwise bare number is dropped. `9901#10` is a
    different room, and apartment numbers such as `1#1#8001#100` are passed
    through as they are, because nothing here has measured them.
    """
    room = str(room).strip()
    match = re.fullmatch(r"(\d+)#0", room)
    return match.group(1) if match else room


def _overlay_text(*parts: str) -> str:
    """Join the lines of a title or overlay, each one safe to put in a URL.

    The pipe is Dahua's line separator and has to arrive as a pipe, so the parts
    are escaped and the separator is not.

    Escaping them matters more than it looks. The text went into the URL raw,
    and yarl then encodes the query on the way out -- a space becomes "+", which
    this firmware stores literally. Measured on a DHI-NVR5464-16P-EI:

        ChannelTitle[14].Name=Channel+1    -> stored as "Channel+1"
        ChannelTitle[14].Name=Channel%201  -> stored as "Channel 1"

    So every camera name with a space in it was being written back wrong, and
    the device answers OK either way. A "#" is quieter still: yarl reads the
    rest of the value as a URL fragment and the request line never carries it,
    so "Gate#2" arrives as "Gate".
    """
    return "|".join(quote(part, safe="") for part in parts if part)


# Most of what a coordinator reads every poll carries no channel argument:
# MotionDetect, DisableLinkage, DisableEventNotify, SmartMotionDetect,
# Lighting_V2, VideoInMode, coaxialControlIO and ptz.cgi are all host-wide. An
# NVR with eleven config entries therefore asks eleven times for byte-identical
# answers, every cycle. Share them.
#
# The key is the URL, so nothing has to be classified by hand: a read that does
# carry a channel has a different URL per channel and is never shared. Only
# reads are cached; anything else drops the host's entries, because a write is
# how these values change.

# How long a shared read answers for. Two lifetimes, because the reads fall
# into two kinds.
#
# Status reads change on their own: where a PTZ camera is pointing, whether the
# siren is sounding, which day/night profile the device has switched itself to.
# Those have to be polled, so they get a lifetime short enough to only cover
# one poll's fan-out.
#
# Config reads change only when something writes them -- and a write drops this
# host's entries, so a change made through Home Assistant is reflected at once.
# Re-asking the device every poll buys nothing except load. On hardware
# measured for this, each of those calls costs two TCP connections, two HTTP
# requests and one refused login in the device's own log, because the device
# answers Connection: close and reissues its digest nonce every time. A camera
# with no dashboard open was spending most of its request budget re-reading
# settings nobody had touched.
#
# The cost is that a change made in the Dahua app or web UI, rather than
# through Home Assistant, can take up to this long to appear.
HOST_CACHE_TTL_SECONDS = 5
CONFIG_CACHE_TTL_SECONDS = 300

# getConfig is a settings read. getStatus and the rest report live state.
CONFIG_READ_MARKER = "action=getConfig"
_HOST_CACHE: dict = {}

# The processor and memory reading, per device, as a _SharedRead. Two numbers
# that describe the box, asked for by every channel of a recorder on every poll,
# so they are shared the way the config reads are -- including while the request
# is still in flight, which is the case that matters here. Cleared by
# clear_host_cache.
_HOST_SYSTEM_LOAD: dict = {}

# Short enough that a diagnostic sensor still moves, long enough that channels
# whose polls have drifted apart still share one request. The poll interval
# itself is 120s by default, so this mostly guards the within-cycle duplicates.
SYSTEM_LOAD_TTL_SECONDS = 30


def _cache_lifetime(url: str) -> int:
    """How long this URL's answer stays good for."""
    if "name=VideoAnalyseRule" in url:
        return HOST_CACHE_TTL_SECONDS
    if "name=VideoInMode" in url:
        # The active day/night profile is live state, not a setting: the camera
        # flips it on its own schedule, and every light read and write addresses
        # the Lighting row it names. Held for five minutes, a command issued in
        # that window goes to the row the camera is not rendering from, where
        # the device accepts and ignores it -- the #582/#605/#689 shape.
        return HOST_CACHE_TTL_SECONDS
    if "name=VideoInExposure" in url:
        # Dahua switches profiles internally; the selected AntiFlicker row is
        # live state and must follow that change on the next poll.
        return HOST_CACHE_TTL_SECONDS
    return (
        CONFIG_CACHE_TTL_SECONDS
        if CONFIG_READ_MARKER in url
        else HOST_CACHE_TTL_SECONDS
    )


# CGI reads are "action=getSomething". Everything else -- setConfig, reboot,
# ptz control, door open -- is a write. Unrecognised is treated as a write,
# which is the safe way round.
READ_ACTION_PREFIX = "action=get"

# How far a clock may land from what it was sent before the write is called a
# refusal. Generous on purpose: the value goes out over a round trip and the
# device's own clock is only accurate to the second, so a couple of seconds is
# the write working. Anything beyond this is the device having ignored it, or
# having read the value as a different timezone.
CLOCK_SET_TOLERANCE_SECONDS = 90

# What `NTP.Port` holds when nobody has changed it, on both devices measured
# for #436. Only used to decide whether a device with no port field at all is
# a problem: asking for the default on a device that has no field for it is
# not, and asking for 8123 is.
NTP_DEFAULT_PORT = 123

# How often a device that is being given NTP for the first time is told to ask,
# in minutes, when the caller did not say.
#
# The field has to be sent rather than left out: a device that has never had NTP
# configured has no `UpdatePeriod` either, and a server it never polls is a
# setting that looks applied and does nothing. The doorbell's own web page sends
# all five fields together for the same reason, and limits this one to 1..30.
# Ten was written to a VTO2000A and read back intact.
NTP_BOOTSTRAP_UPDATE_PERIOD_MINUTES = 10


def _same_setting(held, wanted) -> bool:
    """Whether a CGI read-back value is the one that was asked for.

    Everything a CGI read returns is a string, and a device may answer `True`
    for a boolean it was sent as `true`, so booleans compare without case.
    Everything else compares exactly once stripped.
    """
    held = str(held).strip()
    wanted = str(wanted).strip()
    if wanted.lower() in ("true", "false"):
        return held.lower() == wanted.lower()
    return held == wanted


# Fields a device has been measured setting together when one of them is
# written: the object both sit in, and the two leaf names. Only what has been
# read back off real hardware goes here. A pair that merely looks related is
# not evidence, and excusing it would let a write that damaged a setting
# report success.
_MEASURED_COUPLINGS = (
    # @defre92 on #1176, a DH-IPC-HDW2849TM-S-IL on 3.120, read from
    # `getConfig&name=VideoWidget` around the Timestamp Overlay switch:
    #   before        EncodeBlend=true   PreviewBlend=true
    #   switch off    EncodeBlend=false  PreviewBlend=false
    #   switch on     EncodeBlend=true   PreviewBlend=true
    (
        re.compile(r"VideoWidget\[\d+\]\.TimeTitle"),
        frozenset({"EncodeBlend", "PreviewBlend"}),
    ),
)


def _is_boolean_text(value) -> bool:
    return str(value).strip().lower() in ("true", "false")


def _mirrors_a_written_field(address: str, held, wanted: dict, previous) -> bool:
    """Whether a field nobody asked to change moved because the device couples it.

    #1176: writing `VideoWidget[0].TimeTitle.EncodeBlend` also sets
    `TimeTitle.PreviewBlend` to the same value, both ways, measured. The
    read-back saw a field change that nothing asked for and reported a write
    that had worked as refused. Reporting it refused undid nothing: the device
    had made both changes by the time the read-back ran.

    Every one of these has to hold, and @rroller's review is why there are
    four rather than two:

    - **a measured relationship**, in `_MEASURED_COUPLINGS`: these two leaf
      names, in the object they were measured in. Parent and value alone are
      not enough. Write `MotionDetect[0].Enable=true` and have the device
      replace `Sensitivity`, a number, with `true`: same object, the value
      written, and a setting destroyed. That passed as a mirror on the first
      version of this and must be refused;
    - the same object as the field that was written;
    - **a boolean before and after**, as the written value is. A coupled flag
      is a flag; a field that was a number and is now a boolean was damaged,
      whatever pair it is in;
    - exactly the value that field was sent. A coupling the other way round,
      one flag forced to the opposite of its partner, stays a refusal, which is
      the safe direction to be wrong in: it is today's behaviour.
    """
    parent, dot, leaf = address.rpartition(".")
    if not dot:
        return False
    for written, value in wanted.items():
        written_parent, _, written_leaf = written.rpartition(".")
        if written_parent != parent:
            continue
        if not any(
            pattern.fullmatch(parent) and {leaf, written_leaf} == pair
            for pattern, pair in _MEASURED_COUPLINGS
        ):
            continue
        if not (
            _is_boolean_text(previous)
            and _is_boolean_text(held)
            and _is_boolean_text(value)
        ):
            continue
        if _same_setting(held, value):
            return True
    return False


class DahuaWriteDeclined(ConnectionError):
    """The device answered a write with 200 and the word Error.

    A ConnectionError subclass so the handlers that already catch one keep
    working: an entity reporting "the device would not do that" is right about
    this too. A distinct type because it means something narrower -- the request
    arrived and was understood and declined, which is not a transport problem.
    """


def _is_read(url: str) -> bool:
    return READ_ACTION_PREFIX in url


# What a Dahua CGI says when it declines a write while still answering 200.
#
# Measured on a DHI-NVR5464-16P-EI. The integration's own infrared write names
# `MiddleLight[0].Light`, and channel 3 of that recorder has `NearLight` and
# `FarLight` and no middle bank at all, so:
#
#     setConfig&Lighting[3][0].Mode=Auto&Lighting[3][0].MiddleLight[0].Light=50
#       -> HTTP 200, body "Error"
#     setConfig&Lighting[6][0].Mode=Auto&Lighting[6][0].MiddleLight[0].Light=50
#       -> HTTP 403, body "Authority:check failure."   (channel 6 has the bank)
#
# So naming a field the device does not have is answered with a 200 and the word
# Error, and every write method read that as success. That is why #937's report of
# "accepted the change and did not make it" was real and why I was wrong to
# retract it: I retested with `Mode` alone, which is not what the entity sends.
WRITE_ERROR_BODY = "error"

# And what it says when it did it. Only the write fallback uses this, to answer
# the way the CGI path would have for a write it has proved landed over RPC2.
CGI_WRITE_OK_BODY = "OK"


def write_was_declined(body: str) -> bool:
    """Whether a 200 response body is the device declining the write.

    Deliberately narrow. The existing `verify_ok` demands the body be exactly
    "ok" and raises otherwise, which cannot be turned on for the 29 write methods
    that currently check nothing: a device answering an empty body, or a body
    carrying data, would start failing writes that work today. This only treats
    the one word that means failure as failure, so it can never turn a working
    write into a broken one.
    """
    if not isinstance(body, str):
        return False
    lines = body.strip().splitlines()
    if not lines:
        # An empty body is not a refusal. Several write endpoints answer with
        # nothing at all and the write lands.
        return False
    return lines[0].strip().lower() == WRITE_ERROR_BODY


def clear_host_cache(scope: str) -> None:
    """Drop the shared reads for one device, or for every device at an address.

    `scope` is either a device key ("10.0.0.1:80") or a bare address
    ("10.0.0.1"), which matches every device behind it. A write is only a reason
    to distrust what *that* device said, so the write path passes its own key;
    the connector teardown has only the address, and dropping everything behind
    it is right there because the connector is going too.
    """
    # The load reading goes too: it is keyed by device key, so match the same
    # two ways. A write is not a reason to distrust it, but a connector
    # teardown is, and this helper serves both.
    for key in [
        k for k in _HOST_SYSTEM_LOAD if k == scope or str(k).startswith(scope + ":")
    ]:
        _HOST_SYSTEM_LOAD.pop(key, None)
    stale = [k for k in _HOST_CACHE if k[0] == scope or k[0].startswith(scope + ":")]
    for key in stale:
        del _HOST_CACHE[key]


async def cancel_reads_issued_on(session) -> None:
    """Stop the reads still in flight on a session that is about to close.

    `clear_host_cache` forgets a shared read, which is all a write needs: the
    request is still wanted by whoever is waiting on it, and it finishes into
    their hands. Shutdown is the other case. There the session the read is
    using is about to be closed under it, and forgetting the task leaves it
    running against a session that is no longer there, with nobody left to
    collect what it raises:

        AssertionError: assert self._connector is not None
        RuntimeError: Session is closed
        ERROR Error doing job: AssertionError exception in shielded future

    Reported on a restart in #1043. Nothing is lost by cancelling one of these:
    the client that issued it is stopping and the answer has nowhere to go.

    **By session, not by device.** One read of one URL is shared by every entry
    on the device, and they do not share a session: there is one per
    coordinator, closed by that coordinator. Cancelling everything for the
    device would take away a read another entry is waiting on and is still
    running, which is a worse bug than the one being fixed.

    A read that has already landed is left where it is. Its answer does not
    depend on any session, and dropping it would make the next entry on this
    device ask the hardware again for something it has just been told.
    """
    if session is None:
        return

    cancelled = []

    for store in (_HOST_SYSTEM_LOAD, _HOST_CACHE):
        for key, entry in list(store.items()):
            owner = getattr(entry, "owner", None)
            if owner is None or owner is not session:
                # None is "nobody said", which must never match: a client with
                # no session of its own would otherwise cancel every read that
                # also had none.
                continue
            task = getattr(entry, "task", None)
            if task is None:
                continue
            if not task.done():
                store.pop(key, None)
                task.cancel()
                cancelled.append(task)
            elif not task.cancelled() and task.exception() is not None:
                # Reading `.exception()` is itself what marks it retrieved, so
                # the failure that was already there does not become the log
                # line this exists to remove. The entry goes with it: a read
                # that failed was never usable anyway.
                store.pop(key, None)

    if cancelled:
        await asyncio.gather(*cancelled, return_exceptions=True)


class ReadAfterClose(asyncio.CancelledError):
    """A read asked for after its client started closing.

    `cancel_reads_issued_on` stops the reads that were already out when a
    client closed. This is the other half: the reads that had not gone out
    yet. A poll is a fan-out of many reads, and the entry can stop in the
    middle of one, so a branch that has not reached its read yet will reach it
    with the session on its way out and fail the way #1043 reported.

    A `CancelledError` rather than a connection error, for the same reason
    #1064 left a cancelled waiter alone: a cancellation unwinds the poll in
    silence, while an error raises `Exception fetching information from ...`
    once per branch, which is the noise this exists to remove. It also passes
    straight through the `except Exception` handlers that would otherwise read
    it as the device's verdict: `_note_probe_refusal` would record a
    capability as absent, and the RPC2 fallback would write the transport off
    for the host. Both of those outlive the entry that is stopping.
    """


class _SharedRead:
    """One read of one URL, shared by every entry on the host that wants it.

    While the request is in flight, later callers wait on the same task rather
    than issuing their own. Once it lands, it answers again for the TTL.
    """

    __slots__ = ("expires_at", "owner", "task")

    def __init__(self, task: asyncio.Task, owner=None) -> None:
        self.task = task
        self.expires_at = None  # stamped when the request lands
        # The session the request was issued on, so that a client closing can
        # stop its own reads without touching another entry's (#1043).
        self.owner = owner

    def is_usable(self, now: float) -> bool:
        if not self.task.done():
            return True
        return self.expires_at is not None and now < self.expires_at


class EventStreamClosed(Exception):
    """The device ended the event stream.

    A long poll that returns is a failure, not a result: the connection is
    meant to stay open until we recycle it. A device that refuses
    action=attach by answering 200 and closing would otherwise leave no trace
    anywhere.
    """


def _pop_complete_multipart_part(buffer: bytes, boundary: bytes):
    """Return one complete multipart part and the bytes left after it.

    Dahua includes Content-Length on event-stream parts. Once that many payload
    bytes are buffered, the part is complete and can be delivered immediately;
    waiting for the next boundary adds up to one heartbeat interval of latency.

    Devices that omit Content-Length keep the previous next-boundary fallback.
    """
    start = buffer.find(boundary)
    if start == -1:
        return None, buffer
    if start:
        buffer = buffer[start:]

    # How far this part can possibly extend. Everything below stays inside
    # it, which is the whole of #995: the header search ran to the end of the
    # buffer, so a part whose headers run straight into its payload -- the
    # heartbeat on a DH-SD42A212TN-HNI does exactly that, with no blank line
    # -- found its separator inside the *next* part's headers. The
    # Content-Length scan below then read a range spanning both parts and
    # took the first value in it, which was the heartbeat's 9. Applied to the
    # event that followed, that delivered nine bytes of it: `Code=Cros`.
    next_boundary = buffer.find(boundary, len(boundary))
    part_limit = next_boundary if next_boundary != -1 else len(buffer)

    header_end = buffer.find(b"\r\n\r\n", len(boundary), part_limit)
    separator_len = 4
    if header_end == -1:
        header_end = buffer.find(b"\n\n", len(boundary), part_limit)
        separator_len = 2

    if header_end != -1:
        header_bytes = buffer[len(boundary) : header_end]
        payload_start = header_end + separator_len
    else:
        # Some devices (e.g. IPC-HFW5421E-Z, IPC-HFW4421E) omit the blank
        # separator line after headers. Scan header lines (`Name: value`) up
        # to part_limit so Content-Length can still locate the payload without
        # waiting for next_boundary.
        pos = len(boundary)
        if buffer[pos : pos + 2] == b"\r\n":
            pos += 2
        elif buffer[pos : pos + 1] == b"\n":
            pos += 1
        header_start = pos
        while pos < part_limit:
            nl = buffer.find(b"\n", pos, part_limit)
            if nl == -1:
                break
            line = buffer[pos:nl].rstrip(b"\r")
            if b":" not in line:
                break
            pos = nl + 1
        if pos == header_start:
            if next_boundary != -1:
                return buffer[:next_boundary], buffer[next_boundary:]
            return None, buffer
        header_bytes = buffer[header_start:pos]
        payload_start = pos

    content_length = None
    for line in header_bytes.splitlines():
        name, separator, value = line.partition(b":")
        if separator and name.strip().lower() == b"content-length":
            try:
                content_length = int(value.strip())
            except ValueError:
                content_length = None
            if content_length is not None and content_length < 0:
                content_length = None
            break

    if content_length is not None:
        part_end = payload_start + content_length
        # Found again from the payload rather than reusing the one above:
        # that one is the first boundary after this part's own, which for a
        # well-formed part is the same position, and for a payload that
        # happens to contain the boundary bytes is not.
        next_boundary = buffer.find(boundary, payload_start)

        # If the next part starts before the declared payload end, the length
        # was wrong or the payload was truncated. The multipart framing is
        # stronger evidence than a length that would consume into the next part.
        if next_boundary != -1 and next_boundary < part_end:
            return buffer[:next_boundary], buffer[next_boundary:]

        if len(buffer) < part_end:
            return None, buffer

        part = buffer[:part_end]
        remainder = buffer[part_end:]
        # Content-Length excludes the CRLF framing before the next boundary.
        if remainder.startswith(b"\r\n"):
            remainder = remainder[2:]
        elif remainder.startswith(b"\n"):
            remainder = remainder[1:]
        return part, remainder

    next_boundary = buffer.find(boundary, payload_start)
    if next_boundary == -1:
        return None, buffer
    return buffer[:next_boundary], buffer[next_boundary:]


_CONFIG_READ = re.compile(r"configManager\.cgi\?action=getConfig&name=(.+)$")

_CONFIG_WRITE = re.compile(r"configManager\.cgi\?action=setConfig&(.+)$")

# Which fields of a privacy mask row say where it is. `Rect` is the older
# four-number box and `Polygon` the newer point list; a row carries one or both,
# and a row where every one of them is zero describes no area at all.
PRIVACY_MASK_REGION_FIELDS = ("Rect[", "Polygon[")


def privacy_mask_has_a_region(config: dict, prefix: str) -> bool:
    """Whether one privacy mask row describes an area, or is an empty slot.

    `prefix` is the row, as a flat config read spells it, for example
    `table.PrivacyMasking[0][2].`. Row 2 cannot match row 21 because the index
    is bracketed and `[2]` is not a prefix of `[21]`; the trailing dot only
    makes the boundary explicit, and a break that removed it reddened nothing.

    A row of zeroes is a slot the firmware offers and nobody has drawn in.
    Enabling one is accepted and does nothing visible, which is #1184: the
    camera there serves 24 such rows while keeping its real masks elsewhere.
    """
    return any(
        str(value).strip() not in ("", "0")
        for key, value in config.items()
        if key.startswith(prefix)
        and any(field in key[len(prefix) :] for field in PRIVACY_MASK_REGION_FIELDS)
    )


def privacy_mask_row_count(config: dict, pattern: str) -> int:
    """How many mask rows a table answered with, for a message worth reading.

    Only used to say what was found when there is no mask at the index asked
    for, because "there is no mask 2" and "this table has no rows at all" send
    somebody to different places.
    """
    matcher = re.compile(pattern)
    rows = set()
    for key in config:
        match = matcher.match(key)
        if match:
            rows.add(match.group(1))
    return len(rows)


# One field of one config table, as a CGI write addresses it: a table name,
# any number of indexes, and at least one named field after that. Deliberately
# strict, because what it is deciding is whether every parameter of a URL can
# be sent over RPC2 one addressed field at a time.
_ADDRESSED_FIELD = re.compile(
    r"^[A-Za-z][A-Za-z0-9_]*(?:\[\d+\])*(?:\.[A-Za-z][A-Za-z0-9_]*(?:\[\d+\])*)+$"
)


def addressed_config_write(url: str):
    """The fields a CGI `setConfig` URL is asking to write, or None.

    A list of `(address, value)` in the order the URL named them, with each
    value percent-decoded: two of the write methods encode theirs, and the
    device is being sent the value, not its encoding.

    None unless *every* parameter is one addressed field. A URL this cannot
    read completely is one no fallback should take: writing some of what was
    asked, or guessing at a shape nothing has measured, is worse than reporting
    that the write was refused.
    """
    match = _CONFIG_WRITE.search(url)
    if match is None:
        return None
    fields = []
    for parameter in match.group(1).split("&"):
        address, separator, value = parameter.partition("=")
        if not separator or not _ADDRESSED_FIELD.match(address):
            return None
        fields.append((address, unquote(value)))
    return fields or None


def _as_cgi_text(value) -> str:
    """One leaf config value, in the text a CGI read would have given for it.

    Pulled out of `flatten_rpc2_config` so that a comparison against a CGI
    answer and the flattening itself cannot disagree about how a value is
    spelled. A JSON boolean is CGI's lower-case `true`, which is what
    `_same_setting` and every accessor in this integration compare against.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _config_table_of(address: str) -> str:
    """The config table a field address sits in.

    `Lighting_V2[0][0][1].Mode` is a field of `Lighting_V2`, which is the name
    `configManager.getConfig` and `setConfig` take.
    """
    return re.split(r"[\[.]", address, maxsplit=1)[0]


def _as_rpc2_value(held, text: str):
    """A CGI URL's text value, typed the way the device already holds it.

    CGI is text and RPC2 is JSON, so `Enable=true` has to go out as a JSON
    boolean. A device sent the *string* "true" for a boolean field answers
    `result: true` and changes nothing, which is the accepted-and-ignored shape
    #647 is about -- the worst answer available, because it looks like success.

    The type comes from what the device is holding at that address rather than
    from the spelling of the value, and anything it cannot be read as raises, so
    the caller reports the refusal instead of guessing.
    """
    if isinstance(held, bool):
        if text.strip().lower() not in ("true", "false"):
            raise ValueError("%r is not a boolean" % text)
        return text.strip().lower() == "true"
    if isinstance(held, int):
        return int(text)
    if isinstance(held, float):
        return float(text)
    if isinstance(held, str):
        return text
    raise ValueError("%s is not a value this can write" % type(held).__name__)


# One step of a field address: an array index, or a name after an optional dot.
_RPC2_FIELD_STEP = re.compile(r"\[(\d+)\]|\.?([A-Za-z_][A-Za-z0-9_]*)")


def _assign_rpc2_field(table, address: str, value) -> None:
    """Change one addressed field inside a table the device just gave us.

    `address` is a CGI field address, `Lighting[0][0].MiddleLight[0].Light`, and
    `table` is what `configManager.getConfig` returned for `Lighting`, so the
    first step of the address is the table itself and is dropped.

    Changed in place, in the answer that was read, so everything the write puts
    back is what the device said it held. Raises if the path is not there, which
    the caller has already ruled out by finding the field in the flat read, and
    which reaches the caller as the refusal rather than as a half-built table.
    """
    steps = [
        int(index) if index else key for index, key in _RPC2_FIELD_STEP.findall(address)
    ][1:]
    if not steps:
        raise ValueError("%s addresses no field of its table" % address)
    node = table
    for step in steps[:-1]:
        node = node[step]
    node[steps[-1]] = value


def _row_came_back_deeper(before, after, channel: int) -> bool:
    """Whether a VideoInMode write left one channel's row deeper than it was.

    That is what a write scoped to a channel does to a host-wide table (#1275).
    Depth is compared rather than required to be zero, so a camera that really
    reports its rows wrapped is not made to fail every write.
    """
    was = video_in_mode_row_depth(before, channel)
    now = video_in_mode_row_depth(after, channel)
    return was is not None and (now is None or now > was)


def flatten_rpc2_config(
    name: str, node, prefix: str = None, *, stringify: bool = True
) -> dict:
    """Turn RPC2's nested JSON into the flat keys the rest of the code reads.

    Every accessor in this integration reads CGI's shape --
    "table.Lighting_V2[0][1][0].Mode" -- so an RPC2 answer has to arrive
    looking identical or nothing downstream works. Verified against a live
    NVR across seven configs and 4,647 keys: same keys, same values.

    Nulls are dropped. CGI omits an absent entry entirely while RPC2 sends it
    as JSON null, and keeping those would fabricate rows -- a
    SmartMotionDetect row existing for every channel is exactly the phantom
    the capability check in #635 stopped producing.

    `stringify=False` keeps each leaf as the JSON type the device sent, under
    exactly the same keys. The write fallback needs that: it has to send a
    boolean field back as a boolean, and the flat answer every reader wants has
    already turned it into text.
    """
    out = {}
    if prefix is None:
        prefix = "table." + name
    if isinstance(node, dict):
        for key, value in node.items():
            out.update(
                flatten_rpc2_config(
                    name, value, "%s.%s" % (prefix, key), stringify=stringify
                )
            )
    elif isinstance(node, list):
        for index, value in enumerate(node):
            out.update(
                flatten_rpc2_config(
                    name, value, "%s[%d]" % (prefix, index), stringify=stringify
                )
            )
    elif node is not None:
        out[prefix] = _as_cgi_text(node) if stringify else node
    return out


def _storage_int(value) -> int:
    """The byte counts arrive as strings like '1495797858304.000000'."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def parse_storage_device_details(params: dict) -> dict:
    """What each disk *is*, from RPC2 StorageDeviceManager.getDeviceInfos.

    The CGI read behind parse_storage_disks answers state and capacity and
    nothing about the hardware. This method answers the rest, and measured on a
    DHI-NVR5464-16P-EI it is served while every health-shaped method on the same
    service is refused (268632080), so the SMART ceiling in parse_storage_disks
    stands -- this is identity, not health:

        {"device": [{"Name": "/dev/sda", "Module": "ST6000VX00232EF110",
                     "SerialNo": "ZAD3KYFP", "Firmware": "SC60", "BUS": "SATA",
                     "Media": "DISK", "PowerMode": "Active",
                     "Capacity": 6001175126016.0, "Partitions": [...]}, ...]}

    Keyed by the name the CGI read uses, so the two can be joined. Returns {}
    for anything unexpected rather than raising: this is an enhancement to a
    diagnostic sensor and must never be the reason one disappears.

    Note the capacity disagrees with the CGI's summed partitions -- 6001175126016
    against 5923181428736 for the same disk -- because one is the disk and the
    other is what is formatted on it. Both are reported, under names that say
    which is which.
    """
    if not isinstance(params, dict):
        return {}
    devices = params.get("device")
    if not isinstance(devices, list):
        return {}
    found = {}
    for device in devices:
        if not isinstance(device, dict):
            continue
        name = device.get("Name")
        if not name:
            continue
        found[str(name)] = {
            "model": str(device.get("Module") or "").strip() or None,
            "serial": str(device.get("SerialNo") or "").strip() or None,
            "firmware": str(device.get("Firmware") or "").strip() or None,
            "bus": str(device.get("BUS") or "").strip() or None,
            "power_mode": str(device.get("PowerMode") or "").strip() or None,
            "capacity_bytes": _storage_int(device.get("Capacity")),
        }
    return found


def parse_storage_disks(data: dict) -> list:
    """Per physical disk, from storageDevice.cgi getDeviceAllInfo (#745).

    The device answers with flat keys the CGI parser preserves verbatim:

        list.info[0].Name=/dev/sda
        list.info[0].State=Success
        list.info[0].HealthDataFlag=0
        list.info[0].Detail[0].IsError=false
        list.info[0].Detail[0].TotalBytes=1495797858304.000000
        list.info[0].Detail[0].UsedBytes=1495797858304.000000

    Returns one dict per physical disk: name, state, health_flag, total and used
    bytes summed across its partitions, has_error (any partition in error) and
    healthy (State is Success and no partition reports an error).

    SMART attributes -- temperature, reallocated sectors, health percentage --
    are deliberately absent: they are not served by any getSmart* action over CGI
    nor by any method in the RPC2 interface, measured on a DHI-NVR5464 and
    confirmed against the reverse-engineered RPC reference, so the web UI's SMART
    page reads them through the binary SDK rather than this API. This is the disk
    health and capacity the HTTP API does expose, which is what #745 can act on.
    """
    disks = {}
    for key, value in data.items():
        if not key.startswith("list.info[") or "]" not in key:
            continue
        try:
            index = int(key[len("list.info[") : key.index("]")])
        except (ValueError, IndexError):
            continue
        rest = key[key.index("].") + 2 :] if "]." in key else ""
        disk = disks.setdefault(
            index,
            {
                "name": None,
                "state": None,
                "health_flag": None,
                "total_bytes": 0,
                "used_bytes": 0,
                "has_error": False,
            },
        )
        if rest == "Name":
            disk["name"] = value
        elif rest == "State":
            disk["state"] = value
        elif rest == "HealthDataFlag":
            disk["health_flag"] = _storage_int(value)
        elif rest.startswith("Detail[") and rest.endswith("].IsError"):
            if str(value).lower() == "true":
                disk["has_error"] = True
        elif rest.startswith("Detail[") and rest.endswith("].TotalBytes"):
            disk["total_bytes"] += _storage_int(value)
        elif rest.startswith("Detail[") and rest.endswith("].UsedBytes"):
            disk["used_bytes"] += _storage_int(value)

    result = []
    for index in sorted(disks):
        disk = disks[index]
        if not disk["name"]:
            continue
        disk["healthy"] = (
            str(disk["state"]).lower() == "success" and not disk["has_error"]
        )
        result.append(disk)
    return result


def parse_alarm_inputs(data: dict) -> list:
    """A recorder's own alarm input terminals, from the `Alarm` config table.

    The device answers with the flat keys the CGI parser preserves verbatim:

        table.Alarm[0].Enable=true
        table.Alarm[0].Name=Alarm-in Port1
        table.Alarm[0].SensorType=NO

    Returns one dict per input -- index, name, enabled -- ordered by index.

    **The index is the array position and the device's own name is one more
    than it.** Measured on a DHI-NVR5464-16P-EI by making unwired inputs read
    active (`SensorType` NO -> NC, which makes an open circuit the alarm
    state): flipping `Alarm[3]`, whose Name is `"Alarm-in Port4"`, produced
    `Code=AlarmLocal;action=Start;index=3`, and `Alarm[14]` produced
    `index=14`. So the wire counts from zero while the web interface counts
    from one, and the name the device supplies is the only thing that says so.
    That is why the name is carried here rather than regenerated: a recorder
    whose ports are numbered differently, or renamed by its owner, still
    describes itself correctly.

    An empty dict in gives an empty list out, which is what a device without
    the table answers -- `getConfig` for a table a device does not have
    returns 200 with nothing rather than erroring.
    """
    inputs: dict = {}
    for key, value in data.items():
        if not key.startswith("table.Alarm[") or "]" not in key:
            continue
        index_text, _, rest = key[len("table.Alarm[") :].partition("]")
        if not index_text.isdigit():
            continue
        rest = rest.lstrip(".")
        # EventHandler.* is the linkage tree -- what the device itself does
        # when the input trips. None of it describes the terminal, so it is
        # skipped rather than carried into an entity.
        if rest not in ("Enable", "Name"):
            continue
        index = int(index_text)
        entry = inputs.setdefault(index, {"index": index, "name": "", "enabled": True})
        if rest == "Name":
            entry["name"] = str(value)
        else:
            entry["enabled"] = str(value).lower() == "true"
    return [inputs[index] for index in sorted(inputs)]


def parse_alarm_state_bitmask(data: dict, slots: int) -> set:
    """Which alarm inputs are active now, from `alarm.cgi?action=getInState`.

    The device answers one line, `result=8`, and the number is a bitmask over
    the input indexes: 8 is 1<<3, 16384 is 1<<14. Measured against the two
    inputs flipped above, so the bit position is the same 0-based index the
    event carries.

    `slots` bounds the scan, from `getInSlots`. Returns a set of indexes.
    An unreadable or negative mask raises ValueError: silence is not proof
    that every physical contact is inactive.

    This matters more than it looks: without it, a restart while a door is
    held open shows the sensor off until the next edge, and an edge may be
    hours away.
    """
    raw = data.get("result")
    try:
        mask = int(str(raw).strip())
    except (TypeError, ValueError) as error:
        raise ValueError("Dahua did not return a readable alarm state") from error
    if mask < 0:
        raise ValueError("Dahua returned a negative alarm state")
    return {index for index in range(max(slots, 0)) if mask & (1 << index)}


SECURITY_LIGHT_TYPE = 1

# VideoInOptions[channel].DayNightColor, the portable spelling of the Day/Night
# setting. Verified present on a DHI-NVR5464-16P-EI, a VTO, and the
# DHI-VTO2311R-WP on #687, none of which carry VideoInDayNight at all.
DAY_NIGHT_COLOR = {"Color": 0, "Brightness": 1, "BlackWhite": 2}

# The two tables a Day/Night write can land in, named so the caller can read
# back the one that moved. `async_set_video_in_day_night_mode` prefers the
# first and falls back to the second, and a camera that carries both leaves
# the loser untouched for ever (#1194).
VIDEO_IN_DAY_NIGHT = "VideoInDayNight"
VIDEO_IN_OPTIONS = "VideoInOptions"

SIREN_TYPE = 2


# Some Dahua devices append a short proprietary block after the JPEG's end-of-image
# marker. It is not part of the image and strict decoders are entitled to refuse it.
DAHUA_TRAILER_SIGNATURE = b"dhav"
JPEG_SOI = bytes((0xFF, 0xD8))
JPEG_EOI = bytes((0xFF, 0xD9))


def strip_dahua_snapshot_trailer(data: bytes) -> bytes:
    """Drop a trailing `dhav` block that some devices add after the JPEG.

    Measured on a VTO doorbell: every snapshot ends eight bytes past the
    end-of-image marker, with `dhav` and four varying bytes. The NVR channels on
    the same network end exactly at the marker, so this is per device rather than
    per request, and it is stable across fetches.

    Lenient decoders skip it, which is why this goes unnoticed. Strict ones do
    not, and a JPEG with bytes after EOI is genuinely malformed.

    Deliberately narrow: the data must look like a JPEG, must not already end at
    the marker, and what follows the marker must carry the signature. Anything
    else is returned untouched, because truncating an image on a guess is worse
    than passing on a trailer.
    """
    if not data.startswith(JPEG_SOI) or data.endswith(JPEG_EOI):
        return data
    end = data.rfind(JPEG_EOI)
    if end == -1:
        return data
    if not data[end + 2 :].startswith(DAHUA_TRAILER_SIGNATURE):
        return data
    return data[: end + 2]


JPEG_SOS = 0xDA
JPEG_COM = 0xFE
JPEG_APP0 = 0xE0
JPEG_APP15 = 0xEF

# Markers that carry a two-byte length and can appear in a JPEG header. Used to
# find where a segment really ended when it lied about where that was.
JPEG_LENGTH_BEARING_MARKERS = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC4,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
        0xDA,
        0xDB,
        0xDC,
        0xDD,
        0xDE,
        0xDF,
        0xFE,
    }
    | set(range(JPEG_APP0, JPEG_APP15 + 1))
)


def _jpeg_header_is_consistent(data: bytes) -> bool:
    """Whether every header segment's declared length lands on the next marker.

    Walks from SOI to SOS only. Entropy-coded scan data is not marker-structured
    and is never examined.
    """
    i = 2
    while i + 3 < len(data):
        if data[i] != 0xFF:
            return False
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker == JPEG_SOS:
            return True
        if marker not in JPEG_LENGTH_BEARING_MARKERS:
            return False
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if length < 2:
            return False
        i += 2 + length
    return False


def _next_length_bearing_marker(data: bytes, start: int) -> int:
    """Offset of the next plausible header marker at or after start, or -1."""
    i = start
    while i + 1 < len(data):
        if data[i] == 0xFF and data[i + 1] in JPEG_LENGTH_BEARING_MARKERS:
            return i
        i += 1
    return -1


def repair_dahua_snapshot_header(data: bytes) -> bytes:
    """Drop an ignorable header segment that declares the wrong length.

    Measured on a DH-IPC-HFW2449TL-S-PRO snapshot supplied on #575. The file
    starts and ends correctly and carries no trailer, but the first COM segment
    declares 4094 bytes and actually occupies 4702 -- 608 short. A decoder that
    trusts the length lands mid-padding on a 0x00 where a marker should be and
    loses the rest of the file:

        009e  COM  declares 4094  ->  109e  0x00, not 0xFF
             the next real marker is at 12fe

    The reporter's own tests isolate it exactly: removing that segment makes the
    file acceptable, while zeroing its payload and leaving the length alone does
    not. So the defect is the length, not the contents.

    Only COM and APPn segments are dropped. Both are ignorable by definition --
    a comment and application metadata -- so losing one costs nothing, whereas a
    quantisation table or a frame header is the image. The result is re-walked
    and the original returned unless the repair actually produced a consistent
    header, so a guess that does not pay off changes nothing.
    """
    if not data.startswith(JPEG_SOI) or _jpeg_header_is_consistent(data):
        return data

    i = 2
    while i + 3 < len(data):
        if data[i] != 0xFF:
            return data
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker == JPEG_SOS or marker not in JPEG_LENGTH_BEARING_MARKERS:
            return data
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if length < 2:
            return data
        end = i + 2 + length
        if end + 1 < len(data) and data[end] == 0xFF:
            i = end
            continue

        # This segment does not end where it says it does.
        if marker != JPEG_COM and not (JPEG_APP0 <= marker <= JPEG_APP15):
            return data
        resume = _next_length_bearing_marker(data, i + 4)
        if resume == -1:
            return data
        repaired = data[:i] + data[resume:]
        return repaired if _jpeg_header_is_consistent(repaired) else data

    return data


# A device that answers and refuses has told us something about itself. One that
# never answers has told us about this moment.
TRANSIENT_RPC2_FAILURES = (TimeoutError, aiohttp.ClientConnectionError)


def rpc2_failure_is_permanent(exception: BaseException) -> bool:
    """Whether an RPC2 failure should rule the transport out for this host.

    The verdict is permanent for the life of the process, so it has to mean
    "this device does not speak RPC2" rather than "this read did not come back".
    Every exception used to count, which made a single timeout during one busy
    moment switch a working device back to a login per call until Home Assistant
    was restarted -- silently, since the fallback works.

    Observed on a DHI-NVR5464-16P-EI: nine reads timed out within the same
    second, two hours after startup, on a host that had been serving RPC2
    perfectly well and went on being able to.
    """
    return not isinstance(exception, TRANSIENT_RPC2_FAILURES)


def lighting_scheme_illuminator_tables(
    lighting_scheme: list,
    lighting_v2: list,
    channel: int,
    profile_mode: int,
    light_index: int,
    enabled: bool,
    brightness: int,
    restore_mode: str | None = None,
) -> tuple[list, list]:
    """Build the two complete tables used by dual-light Web5 cameras.

    On IPC-Color4M-TZ, selecting WhiteMode without configuring the white
    emitter does not light it, and configuring the emitter without selecting
    WhiteMode does not light it either. Turning it off restores a captured mode.
    Without one, do not guess: only stop a still-selected white emitter.
    """
    scheme = deepcopy(lighting_scheme)
    lighting = deepcopy(lighting_v2)
    try:
        scheme_row = scheme[channel][profile_mode]
        light_row = lighting[channel][profile_mode][light_index]
    except (IndexError, KeyError, TypeError):
        raise ValueError(
            "Dahua lighting tables do not contain the selected light"
        ) from None
    if not isinstance(scheme_row, dict) or not isinstance(light_row, dict):
        raise ValueError("Dahua lighting tables contain malformed rows")
    current_mode = scheme_row.get("LightingMode")
    if not isinstance(current_mode, str) or not current_mode:
        raise ValueError("Dahua lighting scheme is missing LightingMode")
    if light_row.get("LightType") != "WhiteLight":
        raise ValueError("Selected Dahua light is not the white emitter")

    if enabled:
        scheme_row["LightingMode"] = "WhiteMode"
        light_row["Mode"] = "Manual"
        light_row["PercentOfMaxBrightness"] = brightness
        for bank_name in ("NearLight", "MiddleLight", "FarLight"):
            bank = light_row.get(bank_name, [])
            if not isinstance(bank, list):
                raise ValueError("Dahua white-emitter bank is malformed")
            for emitter in bank:
                if not isinstance(emitter, dict):
                    raise ValueError("Dahua white-emitter entry is malformed")
                emitter["Light"] = brightness
    elif restore_mode is not None:
        scheme_row["LightingMode"] = restore_mode
    elif current_mode == "WhiteMode":
        light_row["Mode"] = "Off"
    return scheme, lighting


# 1 main stream + 2 sub-streams, which is what the coordinator starts with and
# what the comment in get_max_extra_streams has always described.
DEFAULT_EXTRA_STREAMS = 2


def parse_extra_streams(value) -> int:
    """How many sub-streams the device says it has, as a usable number.

    Measured, because the shape of this answer decides how many camera
    entities get created:

        DHI-NVR5464-16P-EI (G61_NVR16PRO16P-I3)   table.MaxExtraStream=2
        VTO2000A doorbell                         table.MaxExtraStream=1

    A doorbell really does answer 1, and #237 is an AD410 owner whose log fills
    with `Error opening stream ... subtype=2` for a sub-stream that does not
    exist. So over-guessing this is not harmless -- it is a camera entity that
    404s on every attempt, for as long as the entry exists.

    Anything unreadable falls back to the common case rather than raising. The
    caller is inside the one-time init block, whose handler turns any exception
    into UpdateFailed, so a device answering a non-numeric value here would
    never finish initialising and would retry for as long as it kept saying it.
    """
    try:
        count = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_EXTRA_STREAMS
    # A negative count is not a smaller camera, it is a device talking nonsense.
    if count < 0:
        return DEFAULT_EXTRA_STREAMS
    return count


def _is_login_refused(exception: aiohttp.ClientResponseError) -> bool:
    """True when the device refused the credentials, not the endpoint.

    The identity calls below fall back to an id built from the credentials when
    magicBox.cgi answers with an error, which is how cameras that do not
    implement it at all are still supported. That fallback is right for a 404 or
    a 501 -- the device has no such endpoint -- and wrong for a 401, where the
    device understood the request perfectly and rejected the login. Synthesising
    an identity from a password the camera has just refused is how a wrong
    password came to produce a working-looking camera that never polls.

    403 deliberately keeps the fallback. It means the login was accepted and
    this account is not allowed that endpoint, which a restricted Dahua user
    really can hit, and their credentials are not wrong.
    """
    return exception.status == 401


# What aiohttp puts in `message` when it synthesises this 400 itself. The C
# parser appends the offending bytes and a caret, the pure-Python parser stops
# here, so this is a prefix rather than the whole string. It is aiohttp's own
# wording and nothing promises it is stable, which is why there is a test that
# pins it against a real aiohttp over loopback: an upgrade that changes it has
# to redden that test rather than quietly put #1176's camera back on a hash.
MANGLED_FRAMING_MESSAGE = "Data after `Connection: close`"


def refusal_is_mangled_framing(exception) -> bool:
    """True when aiohttp synthesised this 400, rather than the device sending it.

    A DH-IPC-HDW2849TM-S-IL on firmware 3.120 answers every authenticated CGI
    call with a complete 200 and then one stray header line (#1176). aiohttp
    rejects the whole exchange over those trailing bytes and raises
    `ClientResponseError` with `status = 400` -- a status the device never sent.
    Both parsers do it, so running the lenient one is not a way out.

    The status alone cannot be the test. A recorder answers a real 400 to
    `snapshot.cgi` for a channel it does not have, which is exactly why
    `CONFIG_CGI_ABSENT` lists only 404 and 501. Measured 2026-11-07 over
    loopback on aiohttp 3.14.3, two things do separate them:

        trailing data, C parser            message "Data after `Conn...  headers None
        trailing data, pure-Python parser  message 'Data after `Conn...  headers None
        a real 400, empty body             message 'Bad Request'        headers set
        a real 400 with an `Error` body    message 'Bad Request'        headers set

    The message is what this reads, because it says what actually happened.
    `headers is None` is the weaker signal: it says only that no response
    survived to carry them, which other synthesised errors also manage.
    """
    if getattr(exception, "status", None) != 400:
        return False
    return str(getattr(exception, "message", "") or "").startswith(
        MANGLED_FRAMING_MESSAGE
    )


# The four diagonals, which carry the speed in arg1 as well as in arg2.
#
# A straight move sends arg1=0 and the speed in arg2 only. A diagonal sent that
# way reached the camera with one of its two components zeroed, which is what
# #491 reported: the four straight directions and zoom steer the camera and the
# diagonals do not. ZoneMinder's Dahua driver makes the same split, straight
# moves with arg1 0 and every diagonal with arg1 and arg2 both set to the speed
# (scripts/ZoneMinder/lib/ZoneMinder/Control/Dahua.pm, moveCon* and moveRel*).
#
# Which axis arg1 names is not documented anywhere this could be checked, so
# nothing here assumes one: the diagonals get the same speed in both, which is
# right either way round.
PTZ_DIAGONAL_CODES = frozenset({"LeftUp", "RightUp", "LeftDown", "RightDown"})


class DahuaClient:
    """
    DahuaClient is the client for accessing Dahua IP Cameras. The APIs were discovered from the "API of HTTP Protocol Specification" V2.76 2019-07-25 document
    and from inspecting the camera's HTTP UI request/responses.

    events is the list of events used to monitor on the camera (For example, motion detection)
    """

    # Tests build clients with `object.__new__` and set only what the case
    # under test needs, so a read of this on an instance that skipped
    # `__init__` must not raise. One class default rather than `getattr` at
    # each use.
    _session = None

    # Set by `close()` before it awaits anything, and never cleared: a closed
    # client does not reopen. See `_refuse_if_closing`.
    _closing = False

    # Whether this device is read over DHIP because it serves no HTTP at all
    # (#949). Here for the reason above: the shared RPC2 session's tests build
    # clients with `object.__new__`, and the first version of this attribute
    # took 44 of them down with an AttributeError the moment the session was
    # acquired.
    _rpc2_over_dhip = False
    # Which device this is, address and port. Set by the constructor; a class
    # level default because much of the suite builds clients with
    # `object.__new__`, and the Lighting read keys what it has learnt by it.
    _device = None
    _require_reported_serial = False
    # Whether this device's identity came from `getSerialNo` after
    # `getSystemInfo` refused (#1128). Read by `async_setup_entry`, which
    # persists the requirement above so the next setup cannot undo it. A class
    # level default because the test suite builds clients with `object.__new__`
    # and every reader would otherwise need a getattr.
    identity_from_alternate_cgi = False
    # Whether this device's identity came over RPC2 because its CGI answers
    # were unreadable (#1176). Read by `async_setup_entry` alongside the two
    # above, so the serial it reported is adopted and then held to. Class level
    # defaults for the same reason as every flag here: much of the suite builds
    # clients with `object.__new__`, and the memo fields are read before the
    # first call as well as after it.
    identity_from_rpc2 = False
    _rpc2_identity_asked = False
    _rpc2_identity = None

    # Whether this account has been refused MotionDetect with HTTP 403, so the
    # poll stops asking (#1235). On the client because each channel builds its
    # own client and a reload builds new ones, so a reload asks again: an
    # account given more rights gets its setting back without a restart.
    _motion_detect_refused = False

    # The one session the lookups of clips' pictures share while any is under
    # way, how many are, and the lock they take turns on. See
    # `async_find_clip_stills`. Class level defaults for the reason above.
    _clip_stills_rpc2 = None
    _clip_stills_waiting = 0
    _clip_stills_lock = None

    def __init__(
        self,
        username: str,
        password: str,
        address: str,
        port: int,
        rtsp_port: int,
        session: aiohttp.ClientSession,
        use_https: bool = None,
        use_rpc2: bool = False,
        illuminator_restore_store=None,
        channel_snapshot_store=None,
        rpc2_over_dhip: bool = False,
        require_reported_serial: bool = False,
    ) -> None:
        self._username = username
        self._password = password
        # Strip trailing slashes from address to prevent malformed URLs like http://host/:80
        self._address = address.rstrip("/")
        self._port = port
        # Which device this is, as opposed to which address answers for it.
        self._device = _device_key(self._address, port)
        # One digest challenge shared by every request to this device, so a call
        # doesn't have to take a 401 before it can authenticate -- and neither
        # does the next config entry for the same NVR.
        self._digest_state = _digest_state(self._device, username)
        self._session = session
        self._rtsp_port = rtsp_port

        # Callers that do not say keep the old behaviour: HTTPS only on 443.
        if use_https is None:
            use_https = int(port) == 443
        self._use_https = use_https
        # Keyed by address so every entry for one NVR shares a single budget.
        self._host_limit = _host_limiter(self._address)
        self._rpc2_session_instance = None
        # Prototype (#636): route config reads over one RPC2 session instead of
        # a fresh digest handshake per call. Off unless the entry asks for it.
        self._use_rpc2 = use_rpc2
        # Whether this client holds a share of the host's session, and whether
        # it has given it back. Two flags rather than one because async_stop is
        # reachable three ways and a second release would close the session out
        # from under the other entries.
        self._rpc2_acquired = False
        self._rpc2_released = False
        # An indoor monitor with no web server at all (#949). Every read has to
        # go over DHIP on 5000, because there is nothing listening on the HTTP
        # port to refuse them.
        #
        # Carried as a flag from the config entry rather than discovered here.
        # The existing "this device serves no CGI" learning reads an HTTP
        # status: configManager.cgi answers 404 and _HOST_CGI_CONFIG_ABSENT
        # remembers it. A device with no HTTP answers connection-refused, which
        # is what a camera that is switched off also answers, so there is
        # nothing in it to learn from. The add flow already establishes the
        # difference, by logging in over DHIP and asking what the device is, so
        # the answer is recorded there and read here.
        self._rpc2_over_dhip = rpc2_over_dhip
        self._require_reported_serial = require_reported_serial
        # Preserve the camera's policy while the illuminator temporarily owns
        # a channel/profile. Camera config survives HA restarts, so this must.
        self._illuminator_restore_store = illuminator_restore_store
        self._channel_snapshot_store = channel_snapshot_store
        self._lighting_scheme_lock = _lighting_scheme_lock(self._device)
        # True once this device has failed to report a serial number and we have had
        # to derive its identity from the connection details instead. That derivation
        # includes the password, so the identity changes if the password does.
        self.identity_derived_from_credentials = False
        protocol = "https" if use_https else "http"
        self._base = f"{protocol}://{self._address}:{port}"

    def base_url(self) -> str:
        """The scheme, host and port this client actually talks to.

        Public because the device page's Visit link needs exactly this, and reaching
        into _base from another module is the kind of thing that survives for years
        behind a pylint disable.
        """
        return self._base

    def get_rtsp_stream_url(self, channel: int, subtype: int) -> str:
        """
        Returns the RTSP url for the supplied subtype (subtype is 0=Main stream, 1=Sub stream)
        """
        url = "rtsp://{0}:{1}@{2}:{3}/cam/realmonitor?channel={4}&subtype={5}".format(
            quote(self._username, safe=""),
            quote(self._password, safe=""),
            self._address,
            self._rtsp_port,
            channel,
            subtype,
        )
        if subtype == 3:
            # Quoted for the same reason as above: a password containing @, :
            # or / makes the URL parse as something else entirely, and the
            # error surfaces from the stream worker as "Port could not be cast
            # to integer value" rather than as anything about a password
            # (#362). This branch was missed when the main path was fixed.
            url = "rtsp://{0}:{1}@{2}".format(
                quote(self._username, safe=""),
                quote(self._password, safe=""),
                self._address,
            )

        return url

    def get_rtsp_playback_url(
        self, channel_number: int, start_time: str, end_time: str
    ) -> str:
        """The RTSP URL for a recorded clip (Dahua's cam/playback VOD).

        `channel_number` is 1-based like get_rtsp_stream_url (and, like it, must
        be the detected number, not index+1, so a device that streams on 0 is
        not broken). The times are Dahua's underscore form, YYYY_MM_DD_HH_MM_SS,
        which is what this endpoint takes. Measured on a DHI-NVR5464: the device
        serves a finite VOD that ends at end_time (ffprobe read duration=3600
        for a one-hour clip), so Home Assistant's stream plays it to the clip
        boundary rather than as an endless live feed.
        """
        return (
            "rtsp://{0}:{1}@{2}:{3}/cam/playback?channel={4}&starttime={5}&endtime={6}"
        ).format(
            quote(self._username, safe=""),
            quote(self._password, safe=""),
            self._address,
            self._rtsp_port,
            channel_number,
            start_time,
            end_time,
        )

    async def async_get_snapshot(self, channel_number: int) -> bytes:
        """
        Takes a snapshot of the camera and returns the binary jpeg data
        NOTE: channel_number is not the channel_index. channel_number is the index + 1
        so channel index 0 is channel number 1. Except for some older firmwares where channel
        and channel number are the same!
        """
        url = f"/cgi-bin/snapshot.cgi?channel={channel_number}"
        return repair_dahua_snapshot_header(
            strip_dahua_snapshot_trailer(
                await self.get_bytes(url, fresh_challenge=True)
            )
        )

    async def async_get_system_info(self, strict_auth: bool = False) -> dict:
        """
        Get system info data from the getSystemInfo API. Example response:

        appAutoStart=true
        deviceType=IPC-HDW5831R-ZE
        hardwareVersion=1.00
        processor=S3LM
        serialNumber=4X7C5A1ZAG21L3F
        updateSerial=IPC-HDW5830R-Z
        updateSerialCloudUpgrade=IPC-HDW5830R-Z:07:01:08:70:52:00:09:0E:03:00:04:8F0:00:00:00:00:00:02:00:00:600
        """
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getSystemInfo")
        except aiohttp.ClientResponseError as e:
            # strict_auth only for the config flow, which is deciding whether a
            # password is right. The coordinator shares this method, and there a
            # 401 is not proof of a wrong password: eight channels of one NVR
            # share a digest challenge, and a nonce that races between them is
            # refused exactly like a bad credential. Raising here made every
            # channel start a reauth flow at startup (#714), where before the
            # identity simply fell back and the entry carried on.
            if strict_auth and _is_login_refused(e):
                raise
            identity = await self._identity_over_rpc2_if_cgi_cannot(e)
            if identity and identity.get("serial"):
                # A monitor with no magicBox CGI still knows its own serial, and
                # so does the camera in #1176 whose answers are unreadable. The
                # hash below changes when the password does (#805).
                #
                # #1103 held this to monitors reached over DHIP, because a VTH
                # that serves HTTP answers 404 to magicBox.cgi as well and
                # those have entries today: every entity `unique_id` is built
                # from this answer, so handing them the real serial renames all
                # of them and leaves the user's automations on `_2` names.
                # @kmich reported that against his own three VTH2421F-P, and
                # also made the case for doing it properly: the generated id
                # already moved on him once, when he changed the password.
                # `migrate.py` now moves the registry with it, so the gate is
                # gone and every monitor gets the serial printed on it.
                self.identity_from_rpc2 = True
                return {"serialNumber": identity["serial"]}
            if e.status in self.CONFIG_CGI_ABSENT and (
                identity or self._rpc2_over_dhip
            ):
                # A monitor that would not name itself this time. Either it
                # still says it is a VTH, or it was identified as a DHIP
                # monitor when it was added and has no other transport to be
                # anything else on. A missing model, firmware or serial now is
                # no reason to assign it a different device identity, so this
                # retries rather than hashing: the hash would give the entry a
                # second set of entities on `_2` names and nothing would undo
                # it.
                #
                # The condition carries the whole fallback for everything
                # else. A camera whose CGI is simply absent is not a monitor,
                # has never had an identity but the hash, and must still get
                # one here or it stops setting up at all (an SL300, and every
                # `Generic RTSP` device in #583 and #728). `identity` being
                # None is how a device says it is not one of these.
                #
                # ⚠ Still gated on CONFIG_CGI_ABSENT, deliberately, so #1176's
                # camera does not reach it. This escape is right for a device
                # that has already been given a real identity and must not go
                # back to the hash. A camera whose answers are unreadable has
                # never had one, so raising here would stop it setting up at
                # all -- strictly worse than the badly identified entry it has
                # today. It falls through to the hash as before, and is held to
                # a reported serial only once it has actually given one.
                #
                # Retry the actual reads too: both identity readers
                # memoise incomplete answers.
                self._forget_identity_memos()
                raise
            # ⚠ Recorded, and this is the one that matters most. The three
            # calls that record below are cosmetic: a wrong vendor or a wrong
            # model is a label. THIS one decides the device's identity, and
            # when it falls back every entity is rebuilt under a new id the
            # next time a credential changes (#805). It recorded nothing, so
            # a dump could say `serial_is_derived_from_credentials: true` and
            # `identity_fallbacks: {}` in the same breath and leave nobody any
            # way to find out why (#1128).
            self._note_identity_fallback("getSystemInfo (serial)", e)

            # Before inventing one, ask the other way. `getSystemInfo` is not
            # the only CGI that knows the serial, and on at least one camera
            # it is the only one that refuses: @Masterz69's DH-C4K-P answers
            # `getSystemInfo` with HTTP 400 and `getSerialNo` with `sn=...`
            # (#1128). The recorder and the doorbell here answer both, so this
            # is an extra question for the devices that need it rather than a
            # replacement for the one that works.
            #
            # Worth the extra round trip precisely here, because the thing
            # being decided is the device's identity. The hash below changes
            # when the password does and every entity is rebuilt under a new
            # id (#805); a reported serial never does.
            reported = await self._serial_over_cgi()
            if reported:
                # Remembered on the entry, so a later setup that cannot read
                # it retries rather than quietly going back to the hash.
                # @rroller found that on #1141: adopt the serial, migrate the
                # registry onto it, then have `getSerialNo` refuse on the next
                # setup, and the entry comes up under the old generated id
                # while the registry still holds the real one. Every platform
                # then builds a second set of entities beside the first.
                self.identity_from_alternate_cgi = True
                return {"serialNumber": reported}

            if self._require_reported_serial:
                # An entry that has already been given a reported serial does
                # not get to fall back. Retrying an unavailable identity read
                # is recoverable; a duplicate set of entities under the old
                # generated id is not, and nothing undoes it.
                #
                # ⚠ This sits AFTER the alternate CGI rather than before it.
                # The devices that reach it are exactly the ones that need
                # that second question asked, so checking the policy first
                # would stop the read that would have satisfied it.
                self._forget_identity_memos()
                raise

            self.identity_derived_from_credentials = True
            return {"serialNumber": self.credential_hash()}

    async def _serial_over_cgi(self) -> str | None:
        """The serial from `magicBox.cgi?action=getSerialNo`, or None.

        Only ever called where the identity would otherwise be invented, so a
        device that answers `getSystemInfo` never pays for it.

        Never raises. This runs inside the branch whose whole job is to keep
        setup alive with some identity, so a second refusal has to fall
        through to the hash rather than take the entry down with it.
        """
        try:
            answer = await self.get("/cgi-bin/magicBox.cgi?action=getSerialNo")
        except Exception as error:  # pylint: disable=broad-except
            self._note_identity_fallback("getSerialNo", error)
            return None
        serial = str((answer or {}).get("sn") or "").strip()
        if not serial:
            # An empty answer is not a serial. Taking it would give every
            # device that answers this way the same identity.
            _LOGGER.debug("%s answered getSerialNo with no serial in it", self._address)
            return None
        _LOGGER.info(
            "%s would not serve getSystemInfo but named its serial through "
            "getSerialNo, so it keeps a real identity rather than one derived "
            "from its credentials",
            self._address,
        )
        return serial

    def credential_hash(self) -> str:
        """The identity this device gets when it will not state its own.

        An md5 of the address, RTSP port, username and password. Three
        fallbacks return it and the migration in `migrate.py` has to recognise
        it in the registry, so it is defined once. It was written out four
        times, and a copy that normalised the address differently would match
        nothing and silently migrate nobody.

        It is a poor identity and #805 is why: it changes when the password
        does, so the same device comes back as a new one and every entity is
        rebuilt under a new id. Anything that can state a real serial should.
        """
        not_hashed_id = (
            f"{self._address}_{self._rtsp_port}_{self._username}_{self._password}"
        )
        return md5(not_hashed_id.encode("UTF-8")).hexdigest()

    def _note_identity_fallback(self, what: str, exception) -> None:
        """Say why this device's identity had to be invented.

        `Generic RTSP` and firmware `1.0` are not device types. They are what
        this client returns when magicBox.cgi answers with an HTTP error, and
        they reach the user as a device page naming a camera nobody has, with
        most entities unavailable and **nothing in the log saying why**. #583
        is that, on a 2014 IPC-HFW4300S-V2, and the same unanswered question
        sits under #728 and #767.

        The status is the useful half. A 400 is the device saying it does not
        serve that action, which is a fact about the firmware; a 401 is it
        refusing the credentials, which is a different problem wearing the same
        device page.

        ⚠ Called by the identity-DERIVING calls as well as the cosmetic ones,
        and they are the ones worth having. A wrong vendor or model is a label.
        A serial that falls back becomes an md5 of address, RTSP port, username
        and password, so the same camera returns as a new device the next time
        any of those changes (#805) and the old record stays behind as a
        duplicate. Those three recorded nothing, so @Masterz69's dump on #1128
        could say `serial_is_derived_from_credentials: true` and
        `identity_fallbacks: {}` three lines apart and leave no way to find out
        why.

        Once per client per question, because these are asked on every setup
        and a warning per poll would be worse than the silence it replaces.
        """
        status = getattr(exception, "status", None)
        # Self-initialising, like the coordinator's probe refusals: this runs
        # inside an except branch whose whole purpose is to keep setup alive,
        # so it must never be the thing that raises.
        seen = getattr(self, "_identity_fallbacks", None)
        if seen is None:
            seen = self._identity_fallbacks = {}
        if what in seen:
            return
        seen[what] = status
        _LOGGER.warning(
            "%s refused %s with HTTP %s, so this device is being reported as "
            "an unidentified camera. Most entities depend on that answer and "
            "will be unavailable. The credentials and the address are not "
            "necessarily wrong: a device whose CGI interface refuses this "
            "action answers the same way",
            self._address,
            what,
            status,
        )

    async def _vth_identity_over_rpc2(self) -> dict | None:
        """A VTH's model, firmware and class over RPC2, or None for anything else.

        An indoor monitor serves no CGI at all, so every identity question above
        fell back and a VTH was reported as `Generic RTSP` on firmware `1.0`. It
        does answer the same questions over RPC2. Measured on a VTH2421F-P on
        4.800.0000000.1.R, which answers 404 to magicBox.cgi:

            magicBox.getDeviceClass      {"type": "VTH"}
            magicBox.getDeviceType       {"type": "VTH2421F-P"}
            magicBox.getSoftwareVersion  {"version": {"Version": "4.800.0000000.1.R",
                                                      "BuildDate": "2025-01-23", ...}}

        getDeviceClass answers in `type`, where the CGI says `class`.

        Only a device that says it is a VTH gets this identity. Every other
        device whose CGI is absent keeps the fallback identity it has always
        had, because which entities a device gets is decided from its model,
        and an SL300 or a CGI-less VTO that has been running as `Generic RTSP`
        must not change shape under its user (see
        test_identity_fallback_is_reported.py). A VTH has never been supported,
        so nobody depends on how it looked.

        Asked once per client and remembered, including a None. Never raises:
        this runs where the client used to give up, and giving up is still what
        happens if RPC2 has no answer either.
        """
        # Self-initialising, like _identity_fallbacks: test doubles and older
        # call paths build clients without going through __init__.
        if getattr(self, "_vth_identity_asked", False):
            return getattr(self, "_vth_identity", None)
        self._vth_identity_asked = True
        self._vth_identity = None
        identity = await self._magicbox_over_rpc2(require_class="VTH")
        if identity is None:
            return None
        _LOGGER.info(
            "%s has no magicBox CGI and is a VTH; read its identity over RPC2: %s, %s",
            self._address,
            identity["type"],
            identity["version"],
        )
        self._vth_identity = {
            **identity,
            "own_video": await self._vth_own_video(),
        }
        return self._vth_identity

    async def _magicbox_over_rpc2(self, require_class: str = None) -> dict | None:
        """magicBox's class, model, firmware and serial over RPC2, or None.

        The reads only. Which devices may be asked, what is remembered and what
        is logged belong to the callers: this is shared by the VTH path above,
        which may ask only a monitor, and by `_identity_over_rpc2` below, which
        may ask anything whose CGI answers are unreadable.

        `require_class` short-circuits after the first read, so a caller that
        wants only one kind of device does not pay for the other three calls.
        That ordering is load-bearing rather than tidy: every device whose CGI
        is merely absent reaches the VTH path, and most of them are not VTHs.

        The serial matters more than it looks. Without it `async_get_system_info`
        falls back to an md5 of the address, port, username and password, which
        is #805: the identity changes when the password does and the same device
        comes back as a new one. A VTH answers magicBox.getSerialNo (measured on
        3.000.0012000.0.R: "3E0164EPAN00095"). Wrapped separately, because an
        identity without a serial is still better than no identity.

        Never raises. Both callers run where the client would otherwise give up,
        and giving up is still what happens when RPC2 has no answer either.
        """
        try:
            device_class = await self._rpc2_shared_call(
                lambda client: client.request("magicBox.getDeviceClass", params=None)
            )
            reported = (
                ((device_class.get("params") or {}).get("type") or "").strip().upper()
            )
            if require_class is not None and reported != require_class:
                return None
            device_type = await self._rpc2_shared_call(
                lambda client: client.request("magicBox.getDeviceType", params=None)
            )
            version = await self._rpc2_shared_call(
                lambda client: client.request(
                    "magicBox.getSoftwareVersion", params=None
                )
            )
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("No identity over RPC2 from %s", self._address, exc_info=True)
            return None
        model = ((device_type.get("params") or {}).get("type") or "").strip()
        firmware = rpc2_software_version(version.get("params"))
        if not model or not firmware:
            return None
        serial = None
        try:
            answer = await self._rpc2_shared_call(
                lambda client: client.request("magicBox.getSerialNo", params=None)
            )
            serial = ((answer.get("params") or {}).get("sn") or "").strip() or None
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("No serial over RPC2 from %s", self._address, exc_info=True)
        return {
            "type": model,
            "version": firmware,
            "class": reported,
            "serial": serial,
        }

    async def _identity_over_rpc2(self) -> dict | None:
        """This device's identity over RPC2, whatever kind of device it is.

        For the camera in #1176, whose CGI answers are **unreadable rather than
        absent** -- see `refusal_is_mangled_framing`. Every identity read falls
        back for it, so it reports as `Generic RTSP` on firmware `1.0` with a
        serial derived from its credentials, and its config-backed entities are
        missing entirely.

        Unlike the VTH path this does not gate on the class, and the reason the
        gate exists there does not apply here. That gate is so a device whose
        CGI is merely absent, and which has been running as `Generic RTSP` for
        years, does not change shape under its user: which entities a device
        gets is decided from its model. A device that reaches **here** has no
        working shape to preserve. Its CGI reads all come back empty, because
        `ClientResponseError` subclasses `ClientError` and every optional read
        in this integration is guarded on that, so the entities are already
        absent and the identity is already a hash.

        @defre92 measured that RPC2 answers for exactly this camera on firmware
        3.120 with the integration's own credentials -- the config-backed
        entities appeared and nothing RPC2 related was logged -- which is what
        makes this route available at all (#1176).

        Asked once per client and remembered, including a None.
        """
        if getattr(self, "_rpc2_identity_asked", False):
            return getattr(self, "_rpc2_identity", None)
        self._rpc2_identity_asked = True
        self._rpc2_identity = None
        identity = await self._magicbox_over_rpc2()
        if identity is None:
            return None
        _LOGGER.info(
            "%s answered its identity over RPC2 (%s, %s) after its CGI answers "
            "came back unreadable, so it keeps a real identity rather than one "
            "derived from its credentials",
            self._address,
            identity["type"],
            identity["version"],
        )
        self._rpc2_identity = identity
        return self._rpc2_identity

    def _forget_identity_memos(self) -> None:
        """Forget both remembered identity answers, so a retry really retries.

        Called from the two paths in `async_get_system_info` that raise rather
        than fall back. That raise is not the end of anything: the caller is the
        one-time init block in `_async_update_data`, which keeps `initialized`
        False and re-enters on the **same client** on the next refresh. Both
        `_identity_over_rpc2` and `_vth_identity_over_rpc2` remember a None, so
        without this a single RPC2 timeout on the first refresh would be
        remembered for the life of the entry and the device would never set up.

        The VTH half of this already existed and was written inline. It is a
        method now because the second memo was missed when it was added, and a
        third would be missed the same way.
        """
        self._vth_identity_asked = False
        self._vth_identity = None
        self._rpc2_identity_asked = False
        self._rpc2_identity = None

    async def _identity_over_rpc2_if_cgi_cannot(self, error) -> dict | None:
        """The identity over RPC2, when this CGI refusal says CGI cannot answer.

        Two refusals say that, and they say it about different devices:

        - **404 or 501** (`CONFIG_CGI_ABSENT`): the endpoint is not there. Only
          a monitor is asked, deliberately -- see `_vth_identity_over_rpc2`.
        - **a 400 aiohttp synthesised itself**: the endpoint answered and the
          answer could not be read (#1176). Any device is asked, because it has
          nothing readable over CGI to preserve.

        Anything else returns None without asking the device anything, and the
        caller falls back exactly as it did before.
        """
        if error.status in self.CONFIG_CGI_ABSENT:
            return await self._vth_identity_over_rpc2()
        if refusal_is_mangled_framing(error):
            _HOST_CGI_UNREADABLE.add(self._device)
            return await self._identity_over_rpc2()
        return None

    async def _vth_own_video(self) -> bool | None:
        """Whether this VTH says it has a camera of its own, or None if it does not say.

        Some indoor monitors have a camera and some do not, so the class alone
        cannot decide whether camera entities make sense. The device's own entry
        in its RemoteDevice table does. Measured on a VTH2421F-P, which has no
        camera:

            configManager.getConfig {"name": "RemoteDevice"}
              table.Local0 = {"DeviceClass": "VTH", "SupportVideo": false,
                              "VideoInputChannels": 1, ...}

        VideoInputChannels is 1 there regardless, so only SupportVideo is read.
        Only a real boolean counts; anything else is None, which changes nothing.
        The table also lists the other devices with their credentials, so nothing
        but that one flag is kept or logged.

        **Not every monitor describes itself in that table.** Measured on a
        VTH5221D on 3.000.0012000.0.R, which has no camera either:

            configManager.getConfig {"name": "RemoteDevice"}
              rows: Vto00 .. Vto19, and no Local0 at all

        So the read above answers None for it, the monitor is taken for one
        with a camera, and it gets camera entities, a Motion Detection switch
        and a `MotionDetect` read every poll. On the live device the camera
        answers 500 through Home Assistant's own proxy and the switch reads
        `off` out of a key that is not in the coordinator's data, because the
        device refuses the table it comes from.

        Where the monitor does not say, the video input table is asked
        instead. Measured on the same device:

            configManager.getConfig {"name": "MotionDetect"}  refused 268959743
            configManager.getConfig {"name": "VideoInput"}    refused 268959743
            devVideoInput.getCaps                             Method not found
            magicBox.getProductDefinition  VideoInputChannels 1

        A device that refuses the table naming its video input has no video
        input, and that is a measurement rather than an inference from the
        model name. The product definition is no help, for the same reason
        VideoInputChannels is ignored above: it claims one either way.

        Deliberately only asked when the monitor did not answer for itself. A
        VTH that carries a Local0 row has already said yes or no, and anything
        that is not a VTH never reaches here.
        """
        try:
            response = await self._rpc2_shared_call(
                lambda client: client.request(
                    "configManager.getConfig", params={"name": "RemoteDevice"}
                )
            )
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("No RemoteDevice table over RPC2 from %s", self._address)
            return None
        local = ((response.get("params") or {}).get("table") or {}).get("Local0")
        if not isinstance(local, dict) or local.get("DeviceClass") != "VTH":
            return await self._vth_refuses_video_input()
        support_video = local.get("SupportVideo")
        return support_video if isinstance(support_video, bool) else None

    async def _vth_refuses_video_input(self) -> bool | None:
        """False when this monitor refuses the VideoInput table, else None.

        The second half of `_vth_own_video`, for a monitor that does not
        describe itself in RemoteDevice. False means "it has no camera"; None
        means "it did not say", which leaves the camera entities exactly where
        they were.

        A refusal is the only answer acted on. A read that fails for any other
        reason -- the session dropped, the device was busy -- must not take a
        working camera away, so everything except an explicit refusal is None.
        """
        try:
            await self._rpc2_shared_call(
                lambda client: client.request(
                    "configManager.getConfig", params={"name": "VideoInput"}
                )
            )
        except Rpc2MethodRefused as refused:
            if rpc2_refusal_is_a_stale_login(refused):
                return None
            _LOGGER.debug(
                "%s refuses the VideoInput table, so it has no camera of its own",
                self._address,
            )
            return False
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not ask %s for its VideoInput table",
                self._address,
                exc_info=True,
            )
            return None
        return None

    async def async_get_vth_camera_links(self) -> dict:
        """This VTH's camera links, see vth_camera_links. Raises when it cannot read them."""

        def table(response):
            return (response.get("params") or {}).get("table")

        vto_info = await self._rpc2_shared_call(
            lambda client: client.request(
                "configManager.getConfig", params={"name": "VTOInfo"}
            )
        )
        cameras = await self._rpc2_shared_call(
            lambda client: client.request(
                "configManager.getConfig", params={"name": "VTHRemoteIPCInfo"}
            )
        )
        return vth_camera_links(table(vto_info), table(cameras))

    async def _async_set_vto_slot_field(
        self, vto: str, field: str, value, absent_reads_as=None
    ) -> bool:
        """Change one field of one VTOInfo slot, writing the whole table back.

        **The whole table, deliberately.** A single-field `setConfig` on a VTH
        REPLACES the table and answers `result: true` while doing it -- measured
        on a VTH5221D, where a one-key write to `VideoTalkPhoneGeneral` left one
        field of sixteen and the monitor had to be rebuilt from a copy. That is
        the opposite of the recorder convention in AGENTS.md, where a whole-table
        write is refused for size; these tables are small enough that the limit
        never applies. Measured both ways here: a VTOInfo write and the original
        written back restored the table byte for byte, twenty slots before and
        twenty after.

        Returns whether the value reads back, because a device answering OK to a
        `setConfig` it ignored is a known shape here (#946). Safe to run twice,
        as `_rpc2_shared_call` requires: it sets a value rather than toggling one.

        ⚠ The read is INSIDE the action, so a retry re-reads rather than writing
        a table captured before an expired session. That alone is not enough to
        make two concurrent writes safe, and this docstring used to claim it
        was: rroller paused both initial reads on #1124 after each had copied
        the same table, and the second write put the first's old `LinkIPC`
        back while answering True for its own `RingVolume`. Reading inside the
        action prevents a stale SESSION, not a lost UPDATE. The device-scoped
        lock below is what prevents that, and it is shared by every caller and
        every client for the device.

        ⚠ `absent_reads_as` is what a MISSING key means on the readback, and it
        differs per field rather than being a convenience: an absent `LinkIPC`
        means no camera, so writing "" to a slot that answers without the key at
        all has landed. An absent `RingVolume` means nothing of the sort, so it
        is left as None and never matches.
        """

        async def write(client):
            current = await client.request(
                "configManager.getConfig", params={"name": "VTOInfo"}
            )
            table = (current.get("params") or {}).get("table")
            if not isinstance(table, dict) or not isinstance(table.get(vto), dict):
                raise ValueError(f"VTOInfo has no slot {vto}")
            table[vto][field] = value
            await client.request(
                "configManager.setConfig",
                params={"name": "VTOInfo", "table": table, "options": []},
            )
            check = await client.request(
                "configManager.getConfig", params={"name": "VTOInfo"}
            )
            slot = ((check.get("params") or {}).get("table") or {}).get(vto)
            return isinstance(slot, dict) and slot.get(field, absent_reads_as) == value

        # ⚠ Outside `_rpc2_shared_call`, so the lock covers the retry too: a
        # second attempt re-reads, and releasing between attempts would let the
        # other writer in between this one's read and its write. Same placement
        # as the VideoTalkPhoneGeneral writer below.
        lock = _HOST_VTO_INFO_LOCKS.setdefault(self._device, asyncio.Lock())
        async with lock:
            return await self._rpc2_shared_call(write)

    async def async_set_vth_camera_link(self, vto: str, camera: str) -> bool:
        """Make calls from VTOInfo slot `vto` open on camera slot `camera`; "" for none.

        Measured on a VTH2421F-P: answered `result: true`, read back, and the
        next call opened on the camera, on the main monitor and both extensions.
        Writing the original value back restored the table byte for byte.
        """
        return await self._async_set_vto_slot_field(
            vto, "LinkIPC", camera, absent_reads_as=""
        )

    async def async_set_vth_vto_ring_volume(self, vto: str, volume: int) -> bool:
        """Set the ring volume a monitor uses for calls from VTOInfo slot `vto`.

        Asked for in #949 and measured on two VTH5221D (3.000.0012000.0.R) with
        the owner listening: 70 down to 10 on both and the doorbell rang audibly
        quieter, while `VideoTalkPhoneGeneral.RingVolume` stayed at 70. So this
        is a different setting from the monitor-wide volume beside it, not a
        second name for it.
        """
        return await self._async_set_vto_slot_field(vto, "RingVolume", int(volume))

    async def async_set_vth_vto_ring_tone(self, vto: str, ring_file: str) -> bool:
        """Set the tone a monitor rings with for calls from VTOInfo slot `vto`.

        Only a file somebody has heard play (`VTH_RING_TONES`). The monitor
        accepts any path, answers `result: true`, reads it back intact, and
        rings in silence if the file is not there. So a path this does not
        know raises here and nothing is sent.

        The same whole-table write the ring volume and the camera link make.
        """
        heard = {path for tones in VTH_RING_TONES.values() for path in tones.values()}
        if ring_file not in heard:
            raise ValueError(
                "%r is not a ring tone that has been heard to play, and a monitor "
                "given a file it does not have rings silently" % (ring_file,)
            )
        return await self._async_set_vto_slot_field(vto, "RingFile", ring_file)

    async def async_get_video_talk_phone_general(self) -> dict:
        """An indoor monitor's call settings, flat, or {} if it has none.

        `VideoTalkPhoneGeneral` carries the do-not-disturb flag and the four
        volumes. Measured on a VTH5221D (3.000.0012000.0.R): sixteen keys,
        with `SilenceEnable` a real boolean and the volumes plain integers.
        A device without the table answers empty rather than erroring, which
        is why every caller gates on the key it reads rather than on this
        returning something.
        """
        return await self.async_get_config(VTH_PHONE_TABLE)

    async def async_probe_video_talk_phone_general(self) -> dict:
        """Read VideoTalkPhoneGeneral strictly, letting a refusal raise.

        The same read as above, same URL and so the same shared cache entry,
        without the `ClientResponseError` swallow. For the poll, which carries
        the previous answer when a read fails: the lenient form turns an HTTP
        400, 403 or 500 into `{}`, so the handler never runs and a monitor's
        do not disturb switch and its four volumes go unknown on one refused
        read (the shape @rroller found on #1201).

        The capability probe reads through here as well, as of the retry it
        was enrolled in: it still judges on the keys that came back, because a
        monitor without the table answers emptily rather than erroring, and
        what the strict form adds there is the record. A refusal arriving as
        `{}` leaves nothing in the dump saying the monitor refused or with what
        status, and both forms leave a refusal un-retried either way (#1213).
        """
        return await self.get(
            "/cgi-bin/configManager.cgi?action=getConfig&name=" + VTH_PHONE_TABLE
        )

    async def async_set_video_talk_phone_field(self, field: str, value) -> None:
        """Change one field of a monitor's call settings, writing the whole table.

        **The whole table, deliberately, and this is the opposite of the rule
        everywhere else here.** AGENTS.md says a write addresses one field,
        because a recorder refuses a whole-table `setConfig` for size
        (`errCode 287638033, "Request length error!"`). On a VTH that rule is
        destructive: measured on a VTH5221D, `setConfig` with a single key
        answered `result: true` and **replaced the table**, leaving one key of
        sixteen and dropping the other fifteen, including the ring file and
        every volume. The monitor had to be rebuilt from a copy read
        beforehand. These tables are small, so the size limit that forces the
        one-field rule elsewhere never applies.

        So: read, change one key, write it all back. Proved both ways on the
        hardware -- `SilenceEnable` and `RingVolume` each took, nothing else
        moved, and writing the original back restored the table byte for byte.

        The read is inside the action so a retried call re-reads rather than
        writing a table captured before an expired session, and so two writes
        racing cannot put back a copy made before the other.
        """

        async def write(rpc2):
            params = await rpc2.get_config({"name": VTH_PHONE_TABLE})
            table = (params or {}).get("table")
            if not isinstance(table, dict):
                raise ValueError(f"{self._address} does not serve {VTH_PHONE_TABLE}")
            if field not in table:
                # Writing a key the table does not have is how a `setConfig`
                # answers OK and changes nothing, so it is refused here
                # instead of being reported as a success.
                raise ValueError(f"{self._address} has no {VTH_PHONE_TABLE}.{field}")
            wanted = dict(table)
            wanted[field] = value
            await rpc2.request(
                "configManager.setConfig",
                params={"name": VTH_PHONE_TABLE, "table": wanted},
            )

        lock = _HOST_VTH_PHONE_LOCKS.setdefault(self._device, asyncio.Lock())
        async with lock:
            await self._rpc2_shared_call(write)
            # This RPC2 write bypasses get(), which normally clears the shared
            # five-minute config cache. Refresh must see the new settings.
            clear_host_cache(self._device)

    async def async_get_audio_config(self, config_name: str) -> dict:
        """Read one audio-control table without hiding an HTTP refusal."""
        spec = AUDIO_CONTROLS.get(config_name)
        if spec is None:
            raise ValueError(f"{config_name} is not a supported Dahua audio setting")
        return await self.get(
            f"/cgi-bin/configManager.cgi?action=getConfig&name={spec[0]}"
        )

    async def async_set_audio_config(self, config_name: str, owner: int, value):
        """Write exactly one field on the already-verified owner row."""
        spec = AUDIO_CONTROLS.get(config_name)
        if spec is None:
            raise ValueError(f"{config_name} is not a supported Dahua audio setting")
        if spec[2] == "percentage":
            value = validate_audio_percentage(value)
        else:
            value = validate_audio_bool(value)

        # Readback keys include "table."; setConfig takes the field itself.
        key = audio_config_key(config_name, owner).removeprefix("table.")
        encoded = str(value).lower() if isinstance(value, bool) else str(value)
        await self._request(
            "/cgi-bin/configManager.cgi?action=setConfig&{0}={1}".format(
                key, quote(encoded, safe="")
            ),
            reject_declined=True,
        )
        clear_host_cache(self._device)

    async def async_get_ntp_config(self) -> dict:
        """The device's NTP table, or an empty one if it serves none.

        **Two shapes, and one recorder carries both at once.** Measured on a
        DHI-NVR5464-16P-EI:

            table.NTP.Address=au.pool.ntp.org            the flat one
            table.NTP.ServerList[0].Address=...          the list
            table.NTP.ServerList[1].Address=...

        Which of the two that recorder actually follows is not known, and
        nothing it reports says. `async_set_ntp_server` writes every shape the
        table has rather than guessing, which is the lesson of #458 where
        `VideoInMode` has three shapes and only one was handled.

        **A doorbell may hold no server field yet.** A VTO2000A serves this
        table with `TimeZone` and `TimeZoneDesc` and nothing else, identically
        over CGI and over RPC2. That is the device class #436 was raised
        about, which is why callers check what came back instead of assuming
        the fields are there.

        **An absent field is not a field the device refuses**, which is what
        this said until 2026-11-01 and it was wrong. The doorbell's own web
        page reads this same table, finds the same two keys, and on Save sends
        `Enable`, `Address`, `Port`, `UpdatePeriod` and `TimeZone` together --
        creating by writing what the read does not report. Measured on the
        VTO2000A at 192.168.0.232: the five fields were written through that
        page and read back here intact, so the table reports what has been
        stored rather than what the firmware will accept.
        """
        return await self.async_get_config("NTP")

    @staticmethod
    def ntp_server_slots(table: dict) -> list[str]:
        """The key prefixes this table already holds a server on, in write order.

        Empty means the device is holding no NTP server field, which is a real
        answer and not a failed read. It does not mean the device will not take
        one: see `async_get_ntp_config`.
        """
        slots = []
        if "table.NTP.Address" in table:
            slots.append("NTP")
        if "table.NTP.ServerList[0].Address" in table:
            slots.append("NTP.ServerList[0]")
        return slots

    async def async_set_ntp_server(
        self, address: str, port: int = 123, update_period: int = None
    ) -> None:
        """Point the device's clock at an NTP server, and check it took.

        Every shape the table has is written, for the reason in
        `async_get_ntp_config`. `ServerList[1]` is left alone, so a device
        following the list keeps whatever fallback it had.

        **A table holding no server at all is given one.** This used to refuse,
        on the reading that a field the table does not report is a field the
        device does not have. The doorbell in #436 is the case, and it is the
        one case where refusing guaranteed the setting could never be reached
        from Home Assistant: the device has no server field until something
        writes one, and the rule was never to write a field that is not there.

        So that table is bootstrapped the way the device's own page does it,
        with `Enable`, `Address`, `Port` and `UpdatePeriod` sent together.
        `TimeZone` is not: the page rewrites it and this does not, because the
        device already holds the right one and nothing here was asked to
        change it.

        A device that genuinely refuses the fields still says so, in whichever
        of its two voices: outright, as HTTP 200 carrying `Error`, which `get`
        raises on, or by taking the write and changing nothing, which the
        read-back below catches (#937, #647). What is no longer done is
        deciding on the device's behalf that it would have refused.

        **Read back, because this family says no in two voices.** A refused
        write comes back as HTTP 200 with the body `Error`, which `get` already
        catches, and a field the device does not have comes back as 200 with
        nothing changed at all, which only a read-back can see (#937, #647).
        """
        if not address or not address.strip():
            raise ValueError("an NTP server address is required")
        address = address.strip()

        table = await self.async_get_ntp_config()
        if not table:
            raise ValueError(
                f"{self._address} serves no NTP table at all, so there is nothing to point "
                f"at {address}"
            )
        slots = self.ntp_server_slots(table)
        # A table that holds no server yet gets the flat shape, which is the
        # one the doorbell's own page writes. The list shape is not invented:
        # a device that wanted a ServerList would be reporting one.
        bootstrap = not slots
        if bootstrap:
            slots = ["NTP"]

        # Only fields this table actually has, except when bootstrapping, where
        # by definition it has none of them. A `setConfig` naming a field the
        # device does not serve is refused outright for the whole request, so
        # on a table that already holds a server, asking for one it does not
        # have would lose the fields that would have worked.
        wanted = {}
        if bootstrap or "table.NTP.Enable" in table:
            wanted["NTP.Enable"] = "true"
        for slot in slots:
            wanted[f"{slot}.Address"] = address
            if bootstrap or f"table.{slot}.Port" in table:
                wanted[f"{slot}.Port"] = str(int(port))
            if slot != "NTP" and f"table.{slot}.Enable" in table:
                wanted[f"{slot}.Enable"] = "true"
        if update_period is not None:
            if not bootstrap and "table.NTP.UpdatePeriod" not in table:
                raise ValueError(
                    f"{self._address} has no NTP.UpdatePeriod field, so the poll interval "
                    "cannot be set on it"
                )
            wanted["NTP.UpdatePeriod"] = str(int(update_period))
        elif bootstrap:
            wanted["NTP.UpdatePeriod"] = str(NTP_BOOTSTRAP_UPDATE_PERIOD_MINUTES)
        if int(port) != NTP_DEFAULT_PORT and not [
            key for key in wanted if key.endswith(".Port")
        ]:
            raise ValueError(
                f"{self._address} has no NTP port field, so it cannot be pointed at port "
                f"{int(port)}"
            )

        await self.get(
            "/cgi-bin/configManager.cgi?action=setConfig&"
            + "&".join(
                "{0}={1}".format(key, quote(value, safe=""))
                for key, value in wanted.items()
            )
        )

        # ⚠ Every requested field, not just the address. @rroller found on
        # #1139 that checking the address alone reports success for a write
        # the device ignored entirely, whenever the address it already held
        # was the one being asked for: Enable could stay false, the port could
        # stay 123, the poll interval could stay 60, and Home Assistant said
        # it was done. A clock left pointed at the wrong UDP port, reported as
        # set, is worse than a refusal.
        written = await self.async_get_ntp_config()
        refused = []
        for key, value in sorted(wanted.items()):
            held = written.get(f"table.{key}")
            if held is None:
                refused.append(f"{key} is not in the table it read back")
            elif not _same_setting(held, value):
                refused.append(f"{key} is {str(held)!r}, not {value!r}")
        if refused:
            raise DahuaWriteDeclined(
                "{0} took the NTP write and did not apply all of it: {1}".format(
                    self._address, "; ".join(refused)
                )
            )

    async def async_set_device_time(self, when) -> None:
        """Set the device's own clock. `when` is a naive local datetime.

        **Local time, and measured rather than assumed.** On a VTO2000A at
        firmware 3.120.0000.0.R the clock moved by exactly the 299 seconds it
        was sent, and no daylight saving shift was applied on top of it, so
        what goes on the wire is the device's local time and not UTC. The
        device keeps its own `NTP.TimeZone` and its `Locales` DST table, and
        this touches neither.

        **The whole box, not one channel.** A clock belongs to an address.
        Calling this against one channel of a recorder sets the recorder's
        clock and every channel with it, which is what the service
        description has to say.

        **Read back.** `result: true` from a device that changed nothing is a
        shape this family has, so the answer is not taken as consent.
        """
        stamp = when.strftime("%Y-%m-%d %H:%M:%S")

        async def write(rpc2):
            await rpc2.request("global.setCurrentTime", params={"time": stamp})

        await self._rpc2_shared_call(write)

        async def read(rpc2):
            answer = await rpc2.request("global.getCurrentTime", params=None)
            return ((answer.get("params") or {}) or {}).get("time")

        now_on_device = await self._rpc2_shared_call(read)
        if not now_on_device:
            # The clock was set and the device would not say what it now
            # reads. Not worth failing the call over: the write itself was
            # acknowledged, and the next read will show it.
            _LOGGER.debug("%s set its clock but would not read it back", self._address)
            return
        try:
            landed = datetime.datetime.strptime(now_on_device, "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            _LOGGER.debug(
                "%s answered its clock as %r, which is not a time",
                self._address,
                now_on_device,
            )
            return
        out_by = abs((landed - when).total_seconds())
        if out_by > CLOCK_SET_TOLERANCE_SECONDS:
            raise DahuaWriteDeclined(
                f"{self._address} answered the clock write and still reads {now_on_device}, {out_by:.0f}s "
                f"from the {stamp} it was sent"
            )

    def vth_own_video(self) -> bool | None:
        """For a VTH identified over RPC2: whether it has a camera. None otherwise.

        Only reports what the identity questions already found. It never asks
        anything itself, so an ordinary camera is never sent to RPC2 by it.
        """
        vth = getattr(self, "_vth_identity", None)
        return vth.get("own_video") if vth else None

    async def get_device_type(self) -> dict:
        """
        getDeviceType returns the device type. Example response:
        type=IPC-HDW5831R-ZE
        ...
        Some cams might return...
        type=IP Camera
        """
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getDeviceType")
        except aiohttp.ClientResponseError as e:
            identity = await self._identity_over_rpc2_if_cgi_cannot(e)
            if identity:
                return {"type": identity["type"]}
            self._note_identity_fallback("getDeviceType", e)
            return {"type": "Generic RTSP"}

    async def async_get_device_class(self) -> str:
        """What the device calls itself, rather than what its model name looks like.

        Measured 2026-09-25 on two devices on one network:

            VTO2000A doorbell            class=VTO
            DHI-NVR5464-16P-EI recorder  class=NVR

        Every doorbell capability in this integration is currently decided by a
        model-name prefix (`is_doorbell` matches VTO, AD, DB6, DB2X, AV-V), which
        fails for every rebadge nobody has added yet. This is the device's own
        answer to the same question.

        Returns "" when the device does not answer, which is treated as no
        information rather than as a denial: the caller keeps its model-name
        match. A device that has not implemented getDeviceClass is not thereby
        saying it is not a doorbell.
        """
        try:
            result = await self.get("/cgi-bin/magicBox.cgi?action=getDeviceClass")
        except aiohttp.ClientResponseError as e:
            # A VTH answers this over RPC2 only, and so does a device whose
            # CGI answers are unreadable (#1176). Anything else raises exactly
            # as before, so the caller still records the refusal.
            #
            # The class comes back from RPC2 already stripped and upper-cased,
            # the same shape the CGI answer is given below, so a caller cannot
            # tell which transport answered.
            identity = await self._identity_over_rpc2_if_cgi_cannot(e)
            if identity and identity.get("class"):
                return identity["class"]
            raise
        return (result.get("class") or "").strip().upper()

    async def get_software_version(self) -> dict:
        """
        get_software_version returns the device software version (also known as the firmware version). Example response:
        version=2.800.0000016.0.R,build:2020-06-05
        """
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getSoftwareVersion")
        except aiohttp.ClientResponseError as e:
            identity = await self._identity_over_rpc2_if_cgi_cannot(e)
            if identity:
                return {"version": identity["version"]}
            self._note_identity_fallback("getSoftwareVersion", e)
            return {"version": "1.0"}

    async def get_machine_name(self) -> dict:
        """get_machine_name returns the device name. Example response: name=FrontDoorCam"""
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getMachineName")
        except aiohttp.ClientResponseError as e:
            if _is_login_refused(e):
                raise
            # The model is a better name than a hash of the credentials,
            # and it is what the add form showed when the monitor was added.
            # Ungated with the serial above: a device name is cosmetic and
            # does not rename an entity_id that already exists, but holding
            # the two apart would have left a monitor called after its
            # serial and named after its credentials.
            identity = await self._identity_over_rpc2_if_cgi_cannot(e)
            if identity:
                return {"name": identity["type"]}
            self._note_identity_fallback("getMachineName", e)
            self.identity_derived_from_credentials = True
            return {"name": self.credential_hash()}

    async def get_vendor(self) -> dict:
        """get_vendor returns the vendor. Example response: vendor=Dahua"""
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=getVendor")
        except aiohttp.ClientResponseError as e:
            self._note_identity_fallback("getVendor", e)
            return {"vendor": "Generic RTSP"}

    async def reboot(self) -> dict:
        """Reboot over CGI, or over RPC2 where CGI cannot carry it.

        Measured on an SL300: magicBox.reboot answers result=true and the device
        only then goes down, so this returns before the connection drops rather
        than having to treat a dropped request as a success.

        **One press must never send two reboots**, and a reboot has nothing to
        read back, so which transport carries it is decided before anything is
        sent wherever it can be:

        - **A device a read has already shown to answer CGI unreadably**
          (`_HOST_CGI_UNREADABLE`, #1176's DH-IPC-HDW2849TM-S-IL on 3.120) is
          asked over RPC2 and CGI is not tried. Its owner pressed the button on
          the CGI path: the press raised and the camera stayed up.
        - **404 or 501** means the request did not arrive anywhere that could
          act on it, so the same request is made over RPC2. The SL300's path.
        - **An unreadable answer from a device not known to give them** says
          nothing about whether the reboot was taken. The stray bytes come after
          a complete answer, so the device may well be on its way down. Nothing
          more is sent, and the press reports that the outcome is unknown. (This
          used to go on to RPC2, and a device that had already taken the first
          request was then asked to reboot a second time.)
        """
        if self._device in _HOST_CGI_UNREADABLE:
            _LOGGER.debug(
                "CGI answers on %s cannot be read; rebooting over RPC2 only",
                self._address,
            )
            await self._rpc2_shared_call(
                lambda client: client.request("magicBox.reboot")
            )
            return {"result": True}
        try:
            return await self.get("/cgi-bin/magicBox.cgi?action=reboot")
        except aiohttp.ClientResponseError as cgi_error:
            if refusal_is_mangled_framing(cgi_error):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="reboot_outcome_unknown",
                    translation_placeholders={"device": str(self._address)},
                ) from cgi_error
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            _LOGGER.debug(
                "magicBox.cgi answered %s on %s; rebooting over RPC2",
                cgi_error.status,
                self._address,
            )
            await self._rpc2_shared_call(
                lambda client: client.request("magicBox.reboot")
            )
            return {"result": True}

    async def get_max_extra_streams(self) -> int:
        """get_max_extra_streams returns the max number of sub streams supported by the camera"""
        try:
            result = await self.get(
                "/cgi-bin/magicBox.cgi?action=getProductDefinition&name=MaxExtraStream"
            )
        except aiohttp.ClientResponseError:
            # No such endpoint on this device. Assume the standard 2, which is
            # what this comment has always said -- the code returned 3.
            return DEFAULT_EXTRA_STREAMS
        return parse_extra_streams(result.get("table.MaxExtraStream"))

    async def async_get_encode_caps(self) -> dict:
        """What the encoder may be set to, for every channel at once.

        `encode.cgi?action=getConfigCaps` is the only read that says what a
        stream *can* carry rather than what it carries now. Measured on a
        DHI-NVR5464-16P-EI it answers for all channels in one 44 KB reply, so
        this is deliberately host-wide and deliberately not called per channel.

        It is also deliberately not called at setup or in the poll. Nothing
        needs it until somebody opens the repair that offers to change a codec,
        and the fan-out there has no `return_exceptions`, so a read this large
        with no entity depending on it has no business in either
        (#1006, and the gather note in AGENTS.md).

        Returns {} rather than raising, like `async_get_config`: a device with
        no such endpoint has nothing to offer, and that is an answer.
        """
        try:
            return await self.get("/cgi-bin/encode.cgi?action=getConfigCaps")
        except aiohttp.ClientResponseError:
            return {}

    async def async_set_stream_compression(
        self, channel: int, stream_index: int, compression: str
    ) -> bool:
        """Set one stream's video codec, one field, one stream.

        The address mirrors `parse_stream_codecs`' index convention: stream 0 is
        `MainFormat[0]`, stream n is `ExtraFormat[n-1]`.

        One field deliberately. A whole-table `setConfig` over RPC2 is refused
        for size on at least one recorder, and naming any key the table does not
        have makes the device decline the whole write while still answering 200
        (#818, and the `Error` body note above). `verify_ok` is what turns that
        declined write into a failure here instead of a success the caller
        believes.

        Answering True means the device accepted the write, which is not the
        same as the stream having changed. The caller reads it back; see
        `async_recheck_stream_codecs`.

        Measured on a DHI-NVR5464-16P-EI, channel 11, both directions, with
        ffprobe on the stream rather than a read of the config: H.264 to
        H.265 gave `codec_name:hevc` and back again gave `codec_name:h264`.
        So this firmware does follow the write. That is one firmware, which
        is why the read back stays.
        """
        if stream_index == 0:
            address = f"Encode[{channel}].MainFormat[0].Video.Compression"
        else:
            address = (
                f"Encode[{channel}].ExtraFormat[{stream_index - 1}].Video.Compression"
            )
        url = f"/cgi-bin/configManager.cgi?action=setConfig&{address}={compression}"
        return await self.get(url, True)

    async def async_get_alarm_output_slots(self) -> dict:
        """Return the number of physical alarm-output slots reported by the device."""
        return await self.get("/cgi-bin/alarm.cgi?action=getOutSlots")

    async def async_get_alarm_output_state(self, slots: int = 1) -> dict:
        """Return the physical alarm-output state, one key per output.

        **The multi-output encoding is a bitmask, and it is now measured.**
        This used to be capped at a single output because it was not: forcing
        `AlarmOut[5].Mode = 1` on a DHI-NVR5464-16P-EI with six relays makes
        `getOutState` answer `result=32`, which is 1<<5, and returning it to 0
        makes it answer `result=0` again. The same shape as `getInState`,
        where terminal 3 read 8 and terminal 14 read 16384.

        A one-output device is unaffected by construction: its only possible
        answers are 0 and 1, and 1<<0 is 1, so the key this produces for
        output 0 is byte for byte what it produced before.
        """
        try:
            data = await self.get("/cgi-bin/alarm.cgi?action=getOutState")
            active = parse_alarm_state_bitmask(data, slots)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            # Not a getConfig, so it cannot go through async_get_config, but it
            # is read in the same fan-out and a refusal must not fail it. Empty
            # rather than a guessed state: the switch reads the keys below, and
            # inventing 0 would report an output as off while it is on.
            return {}
        return {
            "status.AlarmOut[%d]" % index: ("1" if index in active else "0")
            for index in range(max(slots, 1))
        }

    async def async_get_alarm_output_names(self) -> dict:
        """What the device calls each relay, keyed by output index.

        Worth reading even though it is usually useless: every one of the six
        on the recorder measured is named `"Beep"`, which is the factory
        default for all of them rather than a description of any one. But an
        owner who renames a relay to "Gate" in the web interface should see
        "Gate" here, and nothing else can tell us that.
        """
        data = await self.async_get_config("AlarmOut")
        names = {}
        for key, value in data.items():
            match = re.fullmatch(r"table\.AlarmOut\[(\d+)\]\.Name", key)
            if match:
                names[int(match.group(1))] = str(value)
        return names

    async def async_set_alarm_output_state(self, output: int, enabled: bool) -> dict:
        """Force one alarm output on or off.

        AlarmOut.Mode is a three-state control mode, not a boolean: 0 is Auto,
        1 is Manual/Force ON, and 2 is Close/Force OFF.
        """
        mode = 1 if enabled else 2
        url = (
            "/cgi-bin/configManager.cgi?action=setConfig&"
            f"AlarmOut[{output}].Mode={mode}"
        )
        return await self.get(url)

    async def async_get_coaxial_control_io_status(self, channel: int = 1) -> dict:
        """
        async_get_coaxial_control_io_status returns the the current state of the speaker and white light.
        Note that the "white light" here seems to also work for cameras that have the red/blue flashing alarm light
        like the IPC-HDW3849HP-AS-PV.

        Example response:

        status.status.Speaker=Off
        status.status.WhiteLight=Off
        """
        url = f"/cgi-bin/coaxialControlIO.cgi?action=getStatus&channel={channel}"
        return await self.get(url)

    async def async_get_lighting_v2(self) -> dict:
        """
        async_get_lighting_v2 will fetch the status of the camera light (also known as the illuminator)
        NOTE: this is not the same as the infrared (IR) light. This is the white visible light on the camera
        Not all cameras have this feature.

        Example response:
        table.Lighting_V2[0][2][0].Correction=50
        table.Lighting_V2[0][2][0].LightType=WhiteLight
        table.Lighting_V2[0][2][0].MiddleLight[0].Angle=50
        table.Lighting_V2[0][2][0].MiddleLight[0].Light=100
        table.Lighting_V2[0][2][0].Mode=Manual
        table.Lighting_V2[0][2][0].PercentOfMaxBrightness=100
        table.Lighting_V2[0][2][0].Sensitive=3
        """
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=Lighting_V2"
        return await self.get(url)

    async def async_get_machine_name(self) -> dict:
        """
        async_get_lighting_v1 will fetch the status of the IR light (InfraRed light)

        Example response:
        table.General.MachineName=Cam4
        """
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=General.MachineName"
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError as e:
            # Named rather than bare, so the status survives. This one
            # discarded the exception entirely, so not even the log said what
            # the device had answered.
            self._note_identity_fallback("General.MachineName", e)
            self.identity_derived_from_credentials = True
            return {"table.General.MachineName": self.credential_hash()}

    async def async_get_config(self, name) -> dict:
        """async_get_config gets a config by name"""
        # example name=Lighting[0][0]
        url = f"/cgi-bin/configManager.cgi?action=getConfig&name={name}"
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError:
            return {}

    async def async_probe_encode(self) -> dict:
        """The encoder table, strictly: a refusal raises rather than reading empty.

        `async_get_config` turns an HTTP 400, 403 or 500 into `{}`, which is
        indistinguishable from a device that answered and has no audio fields.
        The first should be asked again and the second should not, so the
        capability probe needs the refusal to reach it.

        Same URL as `async_get_config("Encode")`, so the two share one entry in
        the host read cache and this costs no extra request.
        """
        return await self.get("/cgi-bin/configManager.cgi?action=getConfig&name=Encode")

    async def async_set_encode_audio_value(
        self,
        channel: int,
        format_type: str,
        format_index: int,
        field: str,
        value: bool | str,
    ) -> dict:
        """Set one Encode audio field without replacing the rest of the table."""
        if format_type not in ("MainFormat", "ExtraFormat"):
            raise ValueError("Unsupported encoder format")
        # Whatever index the device reported, rather than a ceiling written
        # here. Discovery keeps every `table.Encode[c].*.AudioEnable` key the
        # device serves and the platform's regex matches any number, so a
        # device reporting MainFormat[3] gets a switch, and a ceiling of 2
        # meant that switch raised on every press while reading a real value
        # (#997 review). The check that is left is the one that catches a
        # caller passing something that is not an index at all.
        if not isinstance(format_index, int) or format_index < 0:
            raise ValueError("Unsupported encoder format index")
        if field == "AudioEnable":
            if not isinstance(value, bool):
                raise ValueError("AudioEnable must be a boolean")
            wire_value = str(value).lower()
            field_path = field
        elif field == "Audio.AudioSource":
            if value not in ("Coaxial", "BNC"):
                raise ValueError("Unsupported audio source")
            wire_value = quote(value, safe="")
            field_path = field
        else:
            raise ValueError("Unsupported encoder audio field")

        address = f"Encode[{int(channel)}].{format_type}[{format_index}].{field_path}"
        url = f"/cgi-bin/configManager.cgi?action=setConfig&{address}={wire_value}"
        try:
            return await self.get(url, verify_ok=True)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            # A device that serves no /cgi-bin/ config path at all, such as an
            # SL300 answering 404 to every one of them. The read already falls
            # back to RPC2, so discovery gives that device these controls and
            # polls them; without this the controls exist, show a real value
            # and fail on every press (#997 review).
            #
            # Field-addressed rather than the read-modify-write in
            # `_rpc2_set_config_value`. Two reasons, and both rule that one
            # out here: the field is nested two levels below the per-channel
            # key it assigns, and `Encode` is of the size a recorder refuses
            # with `errCode 287638033, "Request length error!"`, which is why
            # the per-channel IVS rules are written one field at a time.
            #
            # Not measured on hardware: nobody in #997 has a device that
            # serves Encode over RPC2 while refusing CGI. It is the same call
            # the cloud switch and the IVS rules make, and a device that will
            # not take it answers with a refusal the user sees, which is
            # better than a control that silently cannot work.
            _LOGGER.debug(
                "configManager.cgi answered %s on %s; setting %s over RPC2",
                cgi_error.status,
                self._address,
                address,
            )
            return await self._rpc2_set_config_field(address, value)

    async def async_get_config_lighting(self, channel: int, profile_mode) -> dict:
        """
        async_get_config_lighting will fetch the status of the IR light (InfraRed light)
        profile_mode: = 0=day, 1=night, 2=normal scene

        Example response:
        table.Lighting[0][0].Correction=50
        table.Lighting[0][0].MiddleLight[0].Angle=50
        table.Lighting[0][0].MiddleLight[0].Light=50
        table.Lighting[0][0].Mode=Auto
        table.Lighting[0][0].Sensitive=3

        **One request per channel, whichever profile is asked for (#1232).**
        The channel's whole table is read, `Lighting[<channel>]`, and this
        profile's rows are handed back from it. Setup asks about two profiles
        of every channel, the live one for the infrared light and 2 for
        whether the channel has profiles at all, and the poll then reads the
        live one again. Asked for by profile those were two requests a
        channel, and on a 19 channel recorder that answers each in six to
        eight seconds they were about two minutes of a three minute start.
        Asked for by channel they are one URL, and the read cache answers the
        second and third.

        Measured on a DHI-NVR5464-16P-EI (channels 0, 1, 3, 6, 11, 12) and a
        VTO2000A: the rows `Lighting[ch]` returns for profile 0 and for
        profile 2 are identical to what `Lighting[ch][0]` and `Lighting[ch][2]`
        return, and a channel with no profile 2 simply has no such rows.

        **The direct read is still the authority** (review of #1247, twice).
        The channel read is used for what it carries and for nothing else:
        rows it returns for the profile are that profile's rows. The read
        this always made, `Lighting[ch][p]`, is made whenever the channel
        read cannot give them:

        - it failed. A timeout or a dropped connection on the channel read
          must not become a failed poll on a device whose direct read works,
          so the failure is logged and the direct read is tried. Its own
          failure raises as it always did.
        - it returned nothing for the channel. No firmware has been seen to
          answer `Lighting[ch][p]` and not `Lighting[ch]`, but one that did
          would otherwise lose its infrared light here.
        - it returned rows for the channel and none for this profile. A
          channel read that holds only the day rows would otherwise read as
          having no night profile. The first version believed the omission
          once any channel on the device had shown the profile, and a
          recorder whose channel 0 carries a night row and whose channel 1
          leaves it out read channel 1 as having none. So the omission is
          never believed: the direct read is asked, for this channel, every
          time. If it has rows the channel read left out, that profile of
          that channel is read directly from then on (`_LIGHTING_LEFT_OUT`).

        So the saving is one request for each channel that has the profile
        asked about. A channel without it costs two, as it did before #1232,
        and a device with no Lighting table costs one request more than
        before.

        What comes back for a profile the channel does not have is what the
        direct read answers, unchanged: one line,
        `Error: Error -1 getting param in name=Lighting[0][2]`, which the
        parser turns into a dict of one junk key.
        """
        try:
            known = (self._device, int(channel), str(profile_mode))
            channel_rows = f"table.Lighting[{channel}]["
            profile_rows = f"{channel_rows}{profile_mode}]."
            left_out = False
            if known not in _LIGHTING_LEFT_OUT:
                try:
                    table = await self.async_get_config(f"Lighting[{channel}]")
                except aiohttp.ClientResponseError:
                    # The device's own answer, which `async_get_config` reads
                    # as empty. One that reaches here is handled below as it
                    # always was.
                    raise
                except (TimeoutError, aiohttp.ClientError) as failed:
                    _LOGGER.debug(
                        "Lighting[%s] could not be read on %s (%s); asking for "
                        "profile %s directly",
                        channel,
                        self._address,
                        type(failed).__name__,
                        profile_mode,
                    )
                    table = {}
                rows = {
                    key: value
                    for key, value in table.items()
                    if key.startswith(profile_rows)
                }
                if rows:
                    return rows
                left_out = any(key.startswith(channel_rows) for key in table)
            direct = await self.async_get_config(f"Lighting[{channel}][{profile_mode}]")
            if left_out and any(key.startswith(profile_rows) for key in direct):
                _LIGHTING_LEFT_OUT.add(known)
                _LOGGER.debug(
                    "Lighting[%s] on %s left out profile %s, which the direct "
                    "read has; reading that profile of that channel directly "
                    "from now on",
                    channel,
                    self._address,
                    profile_mode,
                )
            return direct
        except aiohttp.ClientResponseError as e:
            if e.status == 400:
                # Some cams/dvrs/nvrs might not support this option.
                # We'll just return an empty response to not break the integration.
                return {}
            raise e

    async def async_get_config_motion_detection(self) -> dict:
        """
        async_get_config_motion_detection will fetch the motion detection status (enabled or not)
        Example response:
        table.MotionDetect[0].DetectVersion=V3.0
        table.MotionDetect[0].Enable=true

        A refused or absent table reads as no keys at all, which the motion
        switch reports as unknown (#1235). No refusal escapes into the poll's
        gather, which has no `return_exceptions`. It used to answer
        `Enable=false` for channel 0 instead, which was a made-up "off".

        A 403 is remembered for this client, so it is not asked again until a
        reload. In #1235 an account without the rights was refused on every
        poll, on both cameras, for days. Any other refusal is asked again next
        time, as before. The URL is the one `async_get_config` builds, so it
        shares that read's cache entry.
        """
        if self._motion_detect_refused:
            return {}
        try:
            return await self.get(
                "/cgi-bin/configManager.cgi?action=getConfig&name=MotionDetect"
            )
        except aiohttp.ClientResponseError as error:
            if error.status == 403:
                self._motion_detect_refused = True
                _LOGGER.info(
                    "%s refused this account its motion detection setting "
                    "(HTTP 403), so it is not asked again until the integration "
                    "is reloaded, and the Motion Detection switch shows unknown. "
                    "An account in a group without config rights is the usual "
                    "cause",
                    self._address,
                )
            return {}

    async def async_get_video_analyse_rules_for_amcrest(self):
        """
        returns the VideoAnalyseRule and if they are enabled or not.
        Example output:
          table.VideoAnalyseRule[0][0].Enable=false
        """
        try:
            return await self.async_get_config("VideoAnalyseRule[0][0].Enable")
        except aiohttp.ClientResponseError:
            return {"table.VideoAnalyseRule[0][0].Enable": "false"}

    async def async_get_ivs_rules(self):
        """
        returns the IVS rules and if they are enabled or not. [0][1] means channel 0, rule 1
        table.VideoAnalyseRule[0][1].Enable=true
        table.VideoAnalyseRule[0][1].Name=IVS-1
        """
        return await self.async_get_config("VideoAnalyseRule")

    async def async_probe_ivs_rules(self) -> dict:
        """Read VideoAnalyseRule strictly, letting a refusal raise.

        The same read as `async_get_ivs_rules`, same URL and so the same shared
        cache entry, without the `ClientResponseError` swallow. For the poll,
        which has to tell a device that answered an empty table from one that
        refused: the lenient form turns an HTTP 400, 403 or 500 into `{}`, the
        poll wrapper's handler never runs, and the rules it was holding are
        dropped on one bad read (the shape @rroller found on #1201).

        The capability probe keeps the lenient form deliberately. It judges on
        the keys that came back, so a device without the table answering
        emptily is an answer there rather than something to carry.
        """
        return await self.get(
            "/cgi-bin/configManager.cgi?action=getConfig&name=VideoAnalyseRule"
        )

    async def async_get_remote_ivs_rules(self, channel: int) -> dict:
        """Read an NVR channel's remote rules in the coordinator's flat shape."""
        async with self._request_slot(), asyncio.timeout(TIMEOUT_SECONDS):
            table = await self._rpc2_shared_call(
                lambda client: client.async_get_remote_ivs_rules(channel)
            )
        return flatten_rpc2_config(
            "RemoteVideoAnalyseRule",
            table,
            f"table.RemoteVideoAnalyseRule[{channel}]",
        )

    async def async_set_remote_ivs_rule_by_id(
        self, channel: int, rule_id: str, enabled: bool
    ) -> None:
        """Write a remote rule through the shared authenticated RPC2 session."""
        async with _remote_ivs_lock(self._device, channel), self._request_slot():
            async with asyncio.timeout(TIMEOUT_SECONDS):
                await self._rpc2_shared_call(
                    lambda client: client.async_set_remote_ivs_rule_by_id(
                        channel, rule_id, enabled
                    )
                )

    async def async_set_ivs_rule_by_id(self, channel: int, rule_id: str, enabled: bool):
        """Resolve the rule just before writing, bypassing the shared read cache."""
        table = await self._request(
            "/cgi-bin/configManager.cgi?action=getConfig&name=VideoAnalyseRule"
        )
        index = ivs_rule_index(table, channel, rule_id)
        if index is None:
            raise ValueError(
                f"IVS rule {rule_id} is missing or ambiguous on channel {channel}"
            )
        return await self.async_set_ivs_rule(channel, index, enabled)

    async def async_set_all_ivs_rules(self, channel: int, enabled: bool):
        """
        Sets all IVS rules to enabled or disabled
        """
        rules = await self.async_get_ivs_rules()
        # Supporting up to a max of 11 rules. Just because 11 seems like a high enough number
        rules_set = []
        for index in range(10):
            rule = f"table.VideoAnalyseRule[{channel}][{index}].Enable"
            if rule in rules:
                rules_set.append(
                    f"VideoAnalyseRule[{channel}][{index}].Enable={str(enabled).lower()}"
                )

        if len(rules_set) > 0:
            url = "/cgi-bin/configManager.cgi?action=setConfig&" + "&".join(rules_set)
            return await self.get(url, True)

    async def async_set_ivs_rule(self, channel: int, index: int, enabled: bool):
        """Sets and IVS rules to enabled or disabled. This also works for Amcrest smart motion detection"""
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoAnalyseRule[{channel}][{index}].Enable={str(enabled).lower()}"
        return await self.get(url, True)

    async def async_enabled_smart_motion_detection(self, channel: int, enabled: bool):
        """Enables or disabled smart motion detection for Dahua devices (doesn't work for Amcrest)

        SmartMotionDetect is indexed by channel, like MotionDetect. Writing to
        [0] from every channel of an NVR set channel one's option no matter
        which camera the switch belonged to.
        """
        url = f"/cgi-bin/configManager.cgi?action=setConfig&SmartMotionDetect[{channel}].Enable={str(enabled).lower()}"
        try:
            return await self.get(url, True)
        except aiohttp.ClientResponseError as cgi_error:
            # Same absent CGI as the ordinary motion toggle, and this switch is
            # offered on such devices -- an SL300 serves a SmartMotionDetect table
            # with Enable true while its CGI path answers 404.
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            _LOGGER.debug(
                "configManager.cgi answered %s on %s; setting SmartMotionDetect "
                "over RPC2",
                cgi_error.status,
                self._address,
            )
            return await self._rpc2_set_config_value(
                "SmartMotionDetect", channel, "Enable", bool(enabled)
            )

    async def async_set_smart_motion_sensitivity(self, channel: int, sensitivity: str):
        """Set this channel's smart motion sensitivity (Low, Middle or High).

        The same per-channel SmartMotionDetect table and the same CGI-then-RPC2
        fallback as the Enable write, so it is indexed by channel for the same
        reason: writing [0] from every channel set one camera's value for all of
        them. The field is a word on the wire; measured Sensitivity=Middle on a
        DHI-NVR5464-16P-EI.
        """
        url = f"/cgi-bin/configManager.cgi?action=setConfig&SmartMotionDetect[{channel}].Sensitivity={sensitivity}"
        try:
            return await self.get(url, True)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            _LOGGER.debug(
                "configManager.cgi answered %s on %s; setting SmartMotionDetect "
                "Sensitivity over RPC2",
                cgi_error.status,
                self._address,
            )
            return await self._rpc2_set_config_value(
                "SmartMotionDetect", channel, "Sensitivity", sensitivity
            )

    async def async_set_light_global_enabled(self, enabled: bool):
        """Turns the blue ring light on/off for Amcrest doorbells"""
        url = f"/cgi-bin/configManager.cgi?action=setConfig&LightGlobal[0].Enable={str(enabled).lower()}"
        return await self.get(url, True)

    async def async_get_smart_motion_detection(self) -> dict:
        """
        Gets the status of smart motion detection. Example output:
        table.SmartMotionDetect[0].Enable=true
        table.SmartMotionDetect[0].ObjectTypes.Human=true
        table.SmartMotionDetect[0].ObjectTypes.Vehicle=false
        table.SmartMotionDetect[0].Sensitivity=Middle
        """
        # Same as async_get_disarming_linkage, and for the same reason. This
        # one also answers for a table that only exists where the recorder
        # recognises the camera model, so a refusal is an ordinary answer here.
        return await self.async_get_config("SmartMotionDetect")

    async def async_probe_smart_motion_detection(self) -> dict:
        """The SmartMotionDetect table, strictly: a refusal raises.

        For the capability probe, which has to tell three answers apart and
        cannot from `{}`: a 403 or a 400 is the device saying no, a 200 with
        no rows is the table not being there, and a 500 is the device failing
        to answer this once (#1243 review). `async_probe_encode` is the same
        idea for the encoder table.

        Same URL as `async_get_smart_motion_detection`, so the two share one
        entry in the host read cache. The poll keeps the lenient read: its
        gather has no `return_exceptions`.
        """
        return await self.get(
            "/cgi-bin/configManager.cgi?action=getConfig&name=SmartMotionDetect"
        )

    async def async_get_video_color(self, fresh: bool = False) -> dict:
        """The picture adjustments per channel. Example output:
        table.VideoColor[0][0].Brightness=50
        table.VideoColor[0][0].Contrast=50
        table.VideoColor[0][0].Saturation=50
        table.VideoColor[0][0].Hue=50

        Index [channel][profile]. Picture numbers retain their established
        profile-0 contract; Style resolves the active Day, Night or General row.
        """
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=VideoColor"
        if fresh:
            _HOST_CACHE.pop((self._device, self._username, url), None)
        return await self.get(url)

    async def async_get_video_image_control(
        self, table: str = VIDEO_IMAGE_CONTROL_TABLE
    ) -> dict:
        """Read the camera's image orientation and mirror controls.

        Most cameras keep them in `VideoImageControl`. A doorbell keeps the
        same three fields in `VideoInOptions` instead and serves an empty
        `VideoImageControl`, so the caller says which table it found them in.
        """
        if table not in VIDEO_IMAGE_CONTROL_TABLES:
            raise ValueError("Unsupported image control table")
        url = f"/cgi-bin/configManager.cgi?action=getConfig&name={table}"
        return await self.get(url)

    async def async_set_video_image_control(
        self,
        channel: int,
        field: str,
        value: bool,
        table: str = VIDEO_IMAGE_CONTROL_TABLE,
    ):
        """Write one supported image control field on its channel row."""
        if field not in {"Flip", "Mirror"}:
            raise ValueError("Unsupported VideoImageControl field")
        if table not in VIDEO_IMAGE_CONTROL_TABLES:
            raise ValueError("Unsupported image control table")
        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&{table}[{channel}].{field}={'true' if value else 'false'}"
        )
        return await self.get(url)

    async def async_set_video_color(self, channel: int, field: str, value: int):
        """Set one picture adjustment on a channel's general profile (0-100)."""
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoColor[{channel}][0].{field}={int(value)}"
        return await self.get(url)

    async def async_set_video_color_style(
        self, channel: int, active_profile_index: int, value: str
    ):
        """Set one supported wire Style on the active VideoColor profile."""
        if type(channel) is not int or channel < 0:
            raise ValueError("Unsupported VideoColor channel")
        if type(active_profile_index) is not int or active_profile_index < 0:
            raise ValueError("Unsupported VideoColor profile")
        if value not in VIDEO_COLOR_STYLE_VALUE_BY_OPTION.values():
            raise ValueError("Unsupported VideoColor Style")
        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&VideoColor[{channel}][{active_profile_index}].Style={value}"
        )
        return await self.get(url)

    async def async_set_exposure_anti_flicker(
        self, channel: int, active_profile_index: int, value: int
    ) -> dict:
        """Set AntiFlicker on the selected channel's active exposure profile."""
        if type(channel) is not int or channel < 0:
            raise ValueError("Unsupported VideoInExposure channel")
        if type(active_profile_index) is not int or active_profile_index < 0:
            raise ValueError("Unsupported VideoInExposure profile")
        if type(value) is not int or value not in EXPOSURE_ANTI_FLICKER_OPTION_BY_VALUE:
            raise ValueError("Unsupported AntiFlicker value")

        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&VideoInExposure[{channel}][{active_profile_index}].AntiFlicker={value}"
        )
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            return await self._rpc2_set_config_field(
                f"VideoInExposure[{channel}][{active_profile_index}].AntiFlicker",
                value,
            )

    async def async_set_exposure_compensation(
        self, channel: int, active_profile_index: int, value: int
    ) -> dict:
        """Set Compensation on the selected channel's active exposure profile."""
        if type(channel) is not int or channel < 0:
            raise ValueError("Unsupported VideoInExposure channel")
        if type(active_profile_index) is not int or active_profile_index < 0:
            raise ValueError("Unsupported VideoInExposure profile")
        if (
            type(value) is not int
            or value < EXPOSURE_COMPENSATION_MIN
            or value > EXPOSURE_COMPENSATION_MAX
        ):
            raise ValueError("Unsupported Compensation value")

        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&VideoInExposure[{channel}][{active_profile_index}].Compensation={value}"
        )
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            return await self._rpc2_set_config_field(
                f"VideoInExposure[{channel}][{active_profile_index}].Compensation",
                value,
            )

    async def async_set_exposure_mode(
        self, channel: int, active_profile_index: int, value: int
    ) -> dict:
        """Set Mode on the selected channel's active exposure profile."""
        if type(channel) is not int or channel < 0:
            raise ValueError("Unsupported VideoInExposure channel")
        if type(active_profile_index) is not int or active_profile_index < 0:
            raise ValueError("Unsupported VideoInExposure profile")
        if type(value) is not int or value not in EXPOSURE_MODE_OPTION_BY_VALUE:
            raise ValueError("Unsupported Exposure Mode value")

        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&VideoInExposure[{channel}][{active_profile_index}].Mode={value}"
        )
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            return await self._rpc2_set_config_field(
                f"VideoInExposure[{channel}][{active_profile_index}].Mode",
                value,
            )

    async def async_set_legacy_exposure_mode(self, channel: int, value: int) -> dict:
        """Set the legacy VideoInOptions ExposureMode field."""
        if type(channel) is not int or channel < 0:
            raise ValueError("Unsupported VideoInOptions channel")
        if (
            type(value) is not int
            or value not in LEGACY_EXPOSURE_MODE_VALUE_BY_OPTION.values()
        ):
            raise ValueError("Unsupported legacy Exposure Mode value")

        return await self.get(
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&VideoInOptions[{channel}].ExposureMode={value}"
        )

    async def async_get_exposure_anti_flicker_config(self, fresh: bool = False) -> dict:
        """Read VideoInExposure without hiding a refused or unavailable table."""
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=VideoInExposure"
        if fresh:
            _HOST_CACHE.pop((self._device, self._username, url), None)
        return await self.get(url)

    async def async_set_motion_region(
        self, channel: int, region: int, field: str, value: int
    ):
        """Set one motion region's `Sensitive` or `Threshold` (0-100).

        One field per write, which is not merely tidy here. The recorder
        refuses a whole `setConfig` as soon as any named key is one it does not
        carry, so a write that sent both fields would fail entirely on a device
        that has only one of them -- which is how #1115's doorbell could not
        turn motion detection off at all.

        Measured on a DHI-NVR5464-16P-EI: the recorder's own web UI writes the
        number it displays straight into this field, on a 0 to 100 scale.
        """
        url = f"/cgi-bin/configManager.cgi?action=setConfig&MotionDetect[{channel}].MotionDetectWindow[{int(region)}].{field}={int(value)}"
        return await self.get(url)

    async def async_get_storage_device_info(self) -> dict:
        """The recorder's disks: state, capacity and error flags (#745).

        storageDevice.cgi getDeviceAllInfo is the only storage read the HTTP API
        serves on the recorders measured; the SMART attribute table is not
        reachable here. Parsed by parse_storage_disks.
        """
        url = "/cgi-bin/storageDevice.cgi?action=getDeviceAllInfo"
        return await self.get(url)

    async def async_get_alarm_input_config(self) -> dict:
        """The recorder's alarm input terminals (#1090), strictly.

        Host level, not per channel: `Alarm` is the box's own table of physical
        terminals and takes no channel. Parsed by parse_alarm_inputs.

        Strict, like `async_probe_encode` and for the same reason: its one
        caller is a capability probe, and `async_get_config` turns an HTTP 400,
        403 or 500 into `{}`, which is indistinguishable from a box that
        answered and has no terminals. Both leave the capability off and
        neither is re-asked, so what the strictness buys is the record: the
        dump says the box refused, and with what status, instead of saying it
        has no terminals. That is the distinction #1213 turned up.

        Same URL as `async_get_config("Alarm")`, so it shares one entry in the
        host read cache and costs no extra request.
        """
        return await self.get("/cgi-bin/configManager.cgi?action=getConfig&name=Alarm")

    async def async_get_alarm_input_slots(self) -> int:
        """How many alarm input terminals the device has, or 0.

        `alarm.cgi?action=getInSlots` answers `result=16` on a
        DHI-NVR5464-16P-EI. Judged on what came back: a device without the
        action answers something this cannot read as a number, and 0 is then
        the honest answer rather than a guess.
        """
        data = await self.get("/cgi-bin/alarm.cgi?action=getInSlots")
        try:
            return max(int(str(data.get("result")).strip()), 0)
        except (TypeError, ValueError):
            return 0

    async def async_get_alarm_input_state(self, slots: int) -> set:
        """Which alarm inputs are active right now, as a set of indexes.

        One request for every terminal on the box, which is why this is read on
        one coordinator rather than per channel. Parsed by
        parse_alarm_state_bitmask.
        """
        data = await self.get("/cgi-bin/alarm.cgi?action=getInState")
        return parse_alarm_state_bitmask(data, slots)

    async def async_get_storage_device_details(self) -> dict:
        """What each disk is, by name. RPC2 only; {} when it cannot be read.

        There is no CGI form of this, so a recorder with RPC2 switched off keeps
        the state and capacity it already had and gains nothing, which is why
        the caller treats an empty answer as "nothing more to say" rather than
        as a failure.
        """
        params = await self._async_rpc2_value("StorageDeviceManager.getDeviceInfos")
        return parse_storage_device_details(params)

    async def async_get_ptz_position(self, fresh: bool = False) -> dict:
        """
        Gets the status of PTZ, from the device rather than the shared read
        when `fresh`: a preset sent over RPC2 does not clear that read, so
        what it holds can predate the press. Example output:
        status.Action=Preset
        status.MoveStatus=Idle
        status.PTS=0
        status.Postion[0]=91.600000
        status.Postion[1]=-2.600000
        status.Postion[2]=1.000000
        status.PresetID=2
        status.Sequence=0
        status.UTC=0
        status.ZoomStatus=Idle
        """
        url = "/cgi-bin/ptz.cgi?action=getStatus"
        if fresh:
            _HOST_CACHE.pop((self._device, self._username, url), None)
        return await self.get(url)

    async def async_get_ptz_presets(self, channel: int) -> dict:
        """The preset positions this channel actually holds.

        Returned raw so the caller can tell an empty answer from a refusal: a
        camera that does not implement this answers exactly like one with no
        presets, and those must not be treated the same.
        """
        url = f"/cgi-bin/ptz.cgi?action=getPresets&channel={channel}"
        return await self.get(url)

    @staticmethod
    def parse_ptz_preset_ids(data: list) -> list[int]:
        """Return sorted positive preset IDs from ptz.getPresets."""
        preset_ids: set[int] = set()
        if not isinstance(data, list):
            return []
        for preset in data:
            if not isinstance(preset, dict):
                continue
            value = preset.get("Index")
            if isinstance(value, bool):
                continue
            try:
                preset_id = int(value)
            except (TypeError, ValueError):
                continue
            if preset_id > 0:
                preset_ids.add(preset_id)
        return sorted(preset_ids)

    @property
    def use_rpc2(self) -> bool:
        """Return whether RPC2 access is enabled for this client."""
        return self._use_rpc2

    def _rpc2_key(self):
        return (self._device, self._username)

    def _note_request(self, url: str) -> None:
        """Count a request that is about to be sent. See request_tally.py.

        Called at each place a request leaves this client, after the read
        cache, so what is counted is what the device was actually asked.
        `getattr` because much of the suite builds clients with
        `object.__new__`, and a client that cannot say which device it is
        counts nothing.
        """
        request_tally.note(
            getattr(self, "_device", None), request_tally.request_name(url)
        )

    async def _shared_rpc2(self) -> "_SharedRpc2Session":
        """This host's RPC2 session, logged in on first use.

        The login future is registered before it is awaited, so eleven channels
        of one NVR waking together share the one in flight instead of each
        starting another -- the same move _SharedRead makes for reads.

        The reference is taken here rather than in the constructor. A refcount
        can survive a failed setup; a task started in a synchronous constructor
        cannot, and that is the leak #620 was about.
        """
        # A closing client has already given its reference back, so a login
        # taken here would be one nobody is left to release, on a device that
        # logs every one of them (#577).
        self._refuse_if_closing()

        key = self._rpc2_key()
        holder = _HOST_RPC2.get(key)
        if holder is None:
            session = self._new_rpc2_session()
            client = DahuaRpc2Client(
                self._username,
                self._password,
                self._address,
                self._port,
                self._rtsp_port,
                session,
                self._use_https,
                dhip_transport=self._new_dhip_transport(),
            )
            # Counted with the CGI requests, so the dump shows a device
            # whose reads moved to RPC2 as that and not as a device asked less.
            device = getattr(self, "_device", None)
            client.on_request = lambda method, params=None: request_tally.note(
                device, request_tally.rpc2_request_name(method, params)
            )
            holder = _SharedRpc2Session(session, client, None)
            _HOST_RPC2[key] = holder
        if not self._rpc2_acquired:
            holder.refs += 1
            self._rpc2_acquired = True

        if holder.task is None:
            holder.task = asyncio.ensure_future(holder.client.login())
        try:
            response = await asyncio.shield(holder.task)
        except DhipLoginRefused as refused:
            note_rpc2_login_refused(self._device, holder)
            if holder.task is not None and holder.task.done():
                holder.task = None
            # Use the same auth path as CGI so the coordinator can request
            # corrected credentials once the host's refusal budget is spent.
            url = URL(self._base + "/RPC2_Login")
            raise aiohttp.ClientResponseError(
                aiohttp.RequestInfo(url, "POST", CIMultiDict(), url),
                (),
                status=401,
                message="DHIP login refused",
            ) from refused
        except Exception as failed:
            # Only the device declining the login itself. A dropped
            # connection or a timeout has shown it no password.
            if (
                isinstance(failed, Rpc2MethodRefused)
                and failed.method == RPC2_LOGIN_METHOD
            ):
                note_rpc2_login_refused(self._device, holder)
            # Clear the login, not the holder: the entries still hold
            # references to it, and the next read should try again.
            if (
                _HOST_RPC2.get(key) is holder
                and holder.task is not None
                and holder.task.done()
            ):
                holder.task = None
            raise

        note_rpc2_login(self._device, holder)

        if keepalive_needs_starting(holder.keepalive):
            interval = (response.get("params") or {}).get(
                "keepAliveInterval", RPC2_KEEPALIVE_FALLBACK_SECONDS
            )
            try:
                interval = max(float(interval) - RPC2_KEEPALIVE_MARGIN_SECONDS, 5.0)
            except (TypeError, ValueError):
                interval = (
                    RPC2_KEEPALIVE_FALLBACK_SECONDS - RPC2_KEEPALIVE_MARGIN_SECONDS
                )
            holder.keepalive = asyncio.ensure_future(_rpc2_keepalive(holder, interval))
        return holder

    async def _rpc2_shared_call(self, action):
        """Run one call on the shared RPC2 session, retrying an expired login once.

        The device gives a session a fixed lifetime -- measured at about half an
        hour on a DHI-NVR5464-16P-EI, whatever the keepalive does -- so every
        caller of the shared session meets an expired one sooner or later. Two of
        the ten callers handled that, each with its own copy of the teardown, and
        the eight that did not included the remote IVS read on the poll path: one
        routine expiry there failed the refresh and took every entity on the host
        unavailable until the next poll, twice an hour, for ever.

        `action` is called with the RPC2 client and must be safe to run twice. A
        refusal is the device declining to act, so nothing it refused happened.
        """
        for attempt in (1, 2):
            holder = await self._shared_rpc2()
            login_task = getattr(holder, "task", None)
            try:
                answer = await action(holder.client)
            except Rpc2MethodRefused as exc:
                if attempt == 2 or not rpc2_refusal_is_a_stale_login(exc):
                    raise
                await drop_stale_rpc2_login(holder, login_task)
            else:
                note_rpc2_answer(holder, login_task)
                return answer
        raise RuntimeError("Dahua RPC2 shared call did not return")

    # Direct-camera CoaxialControlIO RPC2 calls use channel 0, matching the
    # camera WebUI requests. Legacy CGI uses 1-based channel 1 for standalone
    # cameras; this protocol difference is intentional, not an off-by-one error.
    async def _direct_coaxial_rpc2(self, method: str, *args, channel: int = 0):
        """Retry one direct-camera call after a confirmed expired RPC2 login."""
        return await self._rpc2_shared_call(
            lambda client: getattr(client, method)(channel, *args)
        )

    async def async_get_product_definition_rpc2(
        self, name: str | None = None
    ) -> dict | list | None:
        """Read camera feature definitions using the existing shared RPC2 login."""
        return await self._rpc2_shared_call(
            lambda client: client.get_product_definition(name)
        )

    async def async_get_cloud_upgrade_info(self) -> dict:
        """Read the firmware the device's own cloud check last found, over RPC2.

        Local to the device -- no Dahua server is contacted from here. Raises
        if the firmware serves no ``_DHCloudUpgrade_`` table.
        """
        return await self._rpc2_shared_call(
            lambda client: client.get_cloud_upgrade_info()
        )

    async def async_get_coaxial_control_io_caps_rpc2(self) -> dict[str, bool]:
        """Probe a direct camera on channel zero, independently of config transport."""
        return await self._direct_coaxial_rpc2("get_coaxial_control_io_caps")

    async def async_get_coaxial_control_io_status_rpc2(self, channel: int = 0) -> dict:
        """Read direct-camera deterrence state in the coordinator's CGI shape."""
        status = await self._direct_coaxial_rpc2(
            "get_coaxial_control_io_status", channel=channel
        )
        return {
            "status.Speaker": "On" if status.speaker else "Off",
            "status.WhiteLight": "On" if status.white_light else "Off",
        }

    async def async_set_coaxial_control_state_rpc2(
        self, dahua_type: int, enabled: bool, off_io: int = 2
    ) -> dict:
        """Write direct-camera deterrence on channel zero."""
        if off_io != 2:
            return await self._direct_coaxial_rpc2(
                "set_coaxial_control_state", dahua_type, enabled, off_io
            )
        return await self._direct_coaxial_rpc2(
            "set_coaxial_control_state", dahua_type, enabled
        )

    async def _rpc2_get_config(
        self, name: str, *, allow_missing=False, as_table=False
    ) -> dict:
        """A config read over the shared session, in CGI's shape.

        One retry, because the failure this expects is an expired session and
        the answer to that is to log in again. A second failure means RPC2 is
        not going to work here, so it says so and the caller falls back.

        `as_table=True` hands back the device's nested answer instead of the
        flat one. Only the write fallback asks for that, because it needs each
        field's JSON type and the flat shape has already spelled every value as
        text. It shares this method rather than calling the session itself so
        that the stale-login retry above is not reimplemented beside it.
        """
        for attempt in (1, 2):
            try:
                holder = await self._shared_rpc2()
                login_task = getattr(holder, "task", None)
                try:
                    params = await holder.client.get_config({"name": name})
                except Rpc2MethodRefused as exc:
                    if rpc2_refusal_is_a_stale_login(exc) and attempt == 1:
                        # The shared login went stale under us -- a reboot of
                        # the device is enough to do it, and so is the session
                        # simply ageing out. Drop it so the next pass logs in
                        # again. Without this the refusal reached _request,
                        # which read it as "does not serve this table" and
                        # stopped asking RPC2 for it for the life of the
                        # process. This cannot go through _rpc2_shared_call:
                        # allow_missing has to tell an absent table apart from
                        # an expired session, and only this frame knows which.
                        await drop_stale_rpc2_login(holder, login_task)
                        continue
                    # Only a refusal of the table read can establish absence;
                    # a failed login or expired session must still propagate.
                    if allow_missing and exc.code in RPC2_TABLE_ABSENT_CODES:
                        return {}
                    raise
                table = params.get("table")
                if as_table:
                    return table

                flat = flatten_rpc2_config(name, table)
                if name != "VideoInMode" or not isinstance(table, list):
                    return flat

                resolved_channels = {
                    channel
                    for channel in range(len(table))
                    if resolve_video_in_mode_table_owner(table, channel) is not None
                }
                rejected_channels = set(range(len(table))) - resolved_channels

                return canonicalize_video_in_mode(
                    flat,
                    resolved_channels=resolved_channels,
                    rejected_channels=rejected_channels,
                )
            except Rpc2MethodRefused:
                # The device answered. Logging in again cannot change its mind
                # about a table it does not serve, and dropping the shared
                # session to retry costs a login for nothing.
                raise
            except Exception:  # pylint: disable=broad-except
                holder = _HOST_RPC2.get(self._rpc2_key())
                if holder is not None:
                    holder.task = None
                if attempt == 2:
                    raise
        return {}

    async def _rpc2_set_config_field(self, name: str, value) -> dict:
        """Write one addressed config field over RPC2, on the shared session.

        The narrow sibling of `_rpc2_set_config_value` below, which reads the
        whole table and puts it back. Use this one where the field can be
        addressed directly: it sends no credentials or neighbouring settings
        back to the device, and it is not refused for size.

        Clears the device's shared read cache, as the CGI write path in `get`
        does. A device reached this way serves no /cgi-bin/ config path, so its
        `getConfig` reads were answered over RPC2 and cached under the CGI URL
        for CONFIG_CACHE_TTL_SECONDS. Without this a switch writes, refreshes,
        reads back the answer from before the write and snaps to its old state
        for five minutes, which looks exactly like a device refusing the
        change. The cloud connection switch has the same fallback and had the
        same hole.
        """

        async def write(client):
            return await client.set_config_field(name, value)

        # Not a read-modify-write itself, and it takes the device's config-write
        # lock anyway: a whole-table put-back that is already in flight read this
        # table before this field changed, so without the lock it would send that
        # copy afterwards and quietly undo this write. Outside
        # `_rpc2_shared_call`, so the stale-login retry inside it stays in the
        # same transaction.
        async with self._config_write_lock:
            clear_host_cache(self._device)
            return await self._rpc2_shared_call(write)

    async def _rpc2_set_config_value(
        self, name: str, channel: int, key: str, value
    ) -> dict:
        """Set one field of one config table over RPC2, read-modify-write.

        configManager.setConfig replaces the whole table, so the table is read
        first and put back with one field changed -- writing a table built from
        scratch would silently drop every setting it did not know about.

        The table is per channel on some tables and a bare object on others
        (MotionDetect is a one-element list on an SL300, General is an object), so
        both shapes are handled rather than assumed.

        Read and write go inside one retryable action, not two. If the session
        expires between them, the table in hand was read on a session that no
        longer exists, so the retry has to read it again -- putting back a stale
        table would undo whatever changed in between.
        """

        async def read_modify_write(client):
            response = await client.get_config({"name": name})
            # This firmware returns the table at the top level; older ones nest it
            # under params, and _rpc2_get_config reads it the same way.
            table = response.get("table")
            if table is None:
                table = (response.get("params") or {}).get("table")
            if isinstance(table, list):
                if channel >= len(table):
                    raise ConnectionError(
                        "%s has no channel %d in its %s table (%d entries)"
                        % (self._address, channel, name, len(table))
                    )
                table[channel][key] = value
            elif isinstance(table, dict):
                table[key] = value
            else:
                raise ConnectionError(
                    "%s returned no %s table to write to over RPC2"
                    % (self._address, name)
                )
            await client.set_configs([(name, table)])

        # One of these at a time per device, like the fallback below. Both read
        # a table and put it back, so two at once lose one of the two changes
        # whichever pair of them it is. Outside `_rpc2_shared_call` so that the
        # re-read its stale-login retry performs is inside the same transaction.
        async with self._config_write_lock:
            await self._rpc2_shared_call(read_modify_write)
        _LOGGER.debug(
            "Set %s[%d].%s = %r over RPC2 on %s",
            name,
            channel,
            key,
            value,
            self._address,
        )
        return {"result": True}

    async def async_get_lighting_scheme(self) -> dict:
        """Which emitter the camera is willing to use, on Smart Dual Light models.

        Deliberately not part of the poll. This is read when a light command is
        given -- rare, and user initiated -- rather than on every poll for the
        sake of a warning most devices never need.

        CGI first, because that is what a camera answers and it costs no login.
        RPC2 when CGI will not answer: a recorder refuses
        getConfig&name=LightingScheme with 400 -- measured on a
        DHI-NVR5464-16P-EI and on the recorder in #647 -- while the same table
        reads perfectly over RPC2 on that second device.

        That gap is the whole reason the warning exists. #647's white light was
        held off by LightingMode=AIMode for weeks, the camera accepted every
        write and lit nothing, and the check that would have said so could not
        run because the only transport it tried was the one that recorder
        refuses.

        Judged by what comes back, not by whether something was raised:
        _request returns {} for a table a device does not have, and that is not
        a scheme.
        """
        try:
            over_cgi = await self._request(
                "/cgi-bin/configManager.cgi?action=getConfig&name=LightingScheme",
                allow_rpc2=False,
            )
            if over_cgi:
                return over_cgi
        except aiohttp.ClientResponseError:
            # CGI status alone cannot establish absence: some firmware uses
            # 500 for an unsupported table. Let the RPC2 table read decide;
            # login, session and transport failures there still propagate.
            pass
        return await self._rpc2_get_config("LightingScheme", allow_missing=True)

    @property
    def _config_write_lock(self) -> asyncio.Lock:
        """This device's RPC2 config writes, one transaction at a time.

        Looked up rather than held on the instance, because it is reached from
        `_rpc2_set_config_field` and `_rpc2_set_config_value`, and much of the
        suite builds a client with `object.__new__` and sets only the attributes
        the call under test needs. An attribute assigned in `__init__` would
        raise on every one of those, and the dict lookup is the same object
        every time for a given device, which is the whole point of it.
        """
        return _rpc2_config_write_lock(self._device)

    @asynccontextmanager
    async def _lighting_lock(self):
        """This device's lighting tables, and its RPC2 config writes behind them.

        The lighting paths read LightingScheme and Lighting_V2 and put them
        back, which is the same transaction `_rpc2_fallback_write` performs, on
        tables a CGI `setConfig` URL also reaches. `_lighting_scheme_lock` keeps
        the lighting writers from interleaving with each other and says nothing
        about anyone else, so the device-wide config-write lock is taken here as
        well, and both are held for the whole read-modify-write.

        **The request slot is taken in the middle, and that ordering is load
        bearing.** The one rule the config-write lock has to obey is that
        nothing holds it while waiting for a slot, because every CGI config
        write does the opposite: `_request` is already inside a slot when it
        takes the lock, and it cannot give the slot back. Measured, with the
        config lock taken before the slot: two fallback writes held both slots
        waiting for the lock while a lighting writer held the lock waiting for
        a slot, and nothing released anything. Both writes timed out after the
        inner budget and the device was never written. So the slot comes first
        and the config lock after it, and this method is the only place that
        order is expressed the other way round.

        Holding the slot while waiting for the config lock costs a queued read
        the slot for the length of one RPC2 transaction, bounded by
        MAX_QUEUE_WAIT_SECONDS as every other slot wait is.

        None of these methods calls `get`, `_rpc2_set_config_field` or
        `_rpc2_set_config_value` while holding either lock -- checked, because an
        `asyncio.Lock` is not reentrant and a nested write would hang rather
        than fail.
        """
        async with self._lighting_scheme_lock, self._request_slot():
            async with self._config_write_lock:
                yield

    async def async_set_lighting_scheme_illuminator(
        self,
        channel: int,
        enabled: bool,
        brightness: int,
        profile_mode: int,
        light_index: int,
    ) -> dict:
        """Control a white emitter that needs LightingScheme and Lighting_V2.

        The IPC-Color4M-TZ physically requires both complete tables in one
        Web5/RPC2 transaction. This user command opens the shared RPC2 session
        even when RPC2 polling is disabled. Partial CGI writes are accepted but
        do not light the emitter.
        """
        async with self._lighting_lock(), asyncio.timeout(TIMEOUT_SECONDS):
            restore_store = self._illuminator_restore_store
            if restore_store is None:
                raise RuntimeError("Dahua illuminator recovery storage is unavailable")
            scheme_params = await self._rpc2_shared_call(
                lambda client: client.get_config({"name": "LightingScheme"})
            )
            lighting_params = await self._rpc2_shared_call(
                lambda client: client.get_config({"name": "Lighting_V2"})
            )
            profile = int(profile_mode)
            try:
                current_mode = scheme_params["table"][channel][profile]["LightingMode"]
            except (IndexError, KeyError, TypeError):
                raise ValueError(
                    "Dahua lighting tables do not contain the selected scheme"
                ) from None
            if not isinstance(current_mode, str) or not current_mode:
                raise ValueError("Dahua lighting scheme is missing LightingMode")

            restore_mode = await restore_store.async_get(channel, profile)
            scheme, lighting = lighting_scheme_illuminator_tables(
                scheme_params.get("table"),
                lighting_params.get("table"),
                channel,
                profile,
                light_index,
                enabled,
                brightness,
                restore_mode if current_mode == "WhiteMode" else None,
            )
            if enabled and current_mode != "WhiteMode":
                # This must finish before the persistent camera write. Keep the
                # recovery value even if that write later fails: part of the
                # multicall may already have selected WhiteMode.
                await restore_store.async_set(channel, profile, current_mode)
            clear_host_cache(self._device)
            # Both tables are complete replacements already computed above, and
            # this method holds _lighting_scheme_lock, so nothing here changes
            # between a refused attempt and its retry.
            response = await self._rpc2_shared_call(
                lambda client: client.set_configs(
                    [
                        ("LightingScheme", scheme),
                        ("Lighting_V2", lighting),
                    ]
                )
            )
            if not enabled:
                await restore_store.async_remove(channel, profile)
                if current_mode == "WhiteMode" and restore_mode is None:
                    _LOGGER.warning(
                        "Turned off Dahua white emitter for channel %s profile %s "
                        "but could not restore its previous lighting mode because "
                        "no saved recovery state exists",
                        channel,
                        profile,
                    )
            return response

    async def async_reconcile_lighting_scheme_restore_modes(self) -> None:
        """Discard stale recovery state after confirming current camera modes."""
        restore_store = self._illuminator_restore_store
        if restore_store is None:
            return
        async with self._lighting_lock(), asyncio.timeout(TIMEOUT_SECONDS):
            keys = await restore_store.async_keys()
            if not keys:
                return
            scheme_params = await self._rpc2_shared_call(
                lambda client: client.get_config({"name": "LightingScheme"})
            )
            for channel, profile in keys:
                try:
                    current_mode = scheme_params["table"][channel][profile][
                        "LightingMode"
                    ]
                except (IndexError, KeyError, TypeError):
                    raise ValueError(
                        "Dahua lighting tables do not contain the selected scheme"
                    ) from None
                if not isinstance(current_mode, str) or not current_mode:
                    raise ValueError("Dahua lighting scheme is missing LightingMode")
                if current_mode != "WhiteMode":
                    await restore_store.async_remove(channel, profile)

    async def async_force_channel_scoped_white_light(
        self, channel: int, enabled: bool, brightness: int
    ) -> None:
        """Force a recorder channel's white light on or off over channel-scoped RPC2.

        The #959 fix for cameras whose LightingScheme answers per channel. ON
        writes Lighting_V2 (WhiteLight Manual + brightness) and then switches
        every scene to WhiteMode and disables its schedule: configure first, arm
        last, so a half-applied ON never leaves a scene armed over an
        unconfigured row, and any failure before the scene write leaves the
        camera in its untouched original mode. OFF reads the tables back and
        merges the saved original onto them, the scene table first so the camera
        is disarmed before its old WhiteLight row goes back. The merge puts a
        scene back only where it is still WhiteMode and a WhiteLight row back
        only where it is still Manual, so a scene the user changed while the
        light was on is preserved (@jays3l33t, #959). Both halves read back and
        check the modes converged on what was written.

        The pre-takeover tables are the only recovery copy and live in the
        channel snapshot store. Saved only on the first ON, so a second ON
        cannot overwrite the true original with an already-forced state; removed
        only after a restore verifies, so a failed OFF is retried on the next
        OFF or at startup. Shapes handled in white_light_override; recipe
        measured in #959 (jays3l33t's, confirmed on a DHI-NVR5464 / VSIPP).
        """
        store = self._channel_snapshot_store
        if store is None:
            raise RuntimeError("Dahua channel snapshot storage is unavailable")

        def read(name):
            return self._rpc2_shared_call(
                lambda client: client.get_config(
                    {"name": name, "onlyLocal": False, "channel": channel}
                )
            )

        def write(name, table):
            return self._rpc2_shared_call(
                lambda client: client.set_config(name, table, channel=channel)
            )

        async with self._lighting_lock(), asyncio.timeout(TIMEOUT_SECONDS):
            if enabled:
                scheme = (await read("LightingScheme")).get("table")
                lighting = (await read("Lighting_V2")).get("table")
                if wlo.lighting_shape(scheme, lighting) is None:
                    raise ValueError(
                        "Dahua lighting tables for channel %s are not a shape this "
                        "white-light override can drive" % channel
                    )
                if await store.async_get(channel) is None:
                    await store.async_set(
                        channel,
                        {"LightingScheme": scheme, "Lighting_V2": lighting},
                    )
                scheme_on, lighting_on = wlo.build_on(scheme, lighting, brightness)
                # Clear before writing so the verification read-backs below are
                # cache misses that reflect what the camera actually took. A
                # reorder that left this after the writes would make the checks
                # read the pre-write cache and pass vacuously.
                clear_host_cache(self._device)
                await write("Lighting_V2", lighting_on)
                back = (await read("Lighting_V2")).get("table")
                if not all(mode == "Manual" for mode in wlo.white_light_modes(back)):
                    raise ConnectionError(
                        "Dahua did not accept the Lighting_V2 white-light write "
                        "on channel %s" % channel
                    )
                await write("LightingScheme", scheme_on)
                back_scheme = (await read("LightingScheme")).get("table")
                if not wlo.is_forced_on(back_scheme, back):
                    raise ConnectionError(
                        "Dahua did not accept the LightingScheme WhiteMode write "
                        "on channel %s" % channel
                    )
                return

            snapshot = await store.async_get(channel)
            if snapshot is None:
                return
            orig_scheme = snapshot.get("LightingScheme")
            orig_lighting = snapshot.get("Lighting_V2")
            # Read what the camera reports now so a scene the user changed while
            # the light was on is not clobbered by the snapshot. Clear first so
            # this read is fresh rather than the pre-override copy.
            clear_host_cache(self._device)
            cur_scheme = (await read("LightingScheme")).get("table")
            cur_lighting = (await read("Lighting_V2")).get("table")
            if wlo.lighting_shape(cur_scheme, cur_lighting) is not None and len(
                cur_scheme
            ) == len(orig_scheme):
                target_scheme, target_lighting = wlo.build_restore(
                    cur_scheme, cur_lighting, orig_scheme, orig_lighting
                )
            else:
                # Current tables unreadable or a different shape, so a merge
                # cannot be trusted. Put the whole saved original back, which
                # still disarms every scene.
                target_scheme, target_lighting = orig_scheme, orig_lighting
            # Scene table first so the camera is disarmed before the old
            # WhiteLight row goes back (disarmed, a stale row is ignored).
            await write("LightingScheme", target_scheme)
            await write("Lighting_V2", target_lighting)
            # Clear again so the verification reads reflect the writes, not the
            # current-state reads taken just above.
            clear_host_cache(self._device)
            back_scheme = (await read("LightingScheme")).get("table")
            back_lighting = (await read("Lighting_V2")).get("table")
            if not wlo.modes_match(
                back_scheme, back_lighting, target_scheme, target_lighting
            ):
                raise ConnectionError(
                    "Dahua did not restore channel %s lighting to its saved state; "
                    "keeping the snapshot for another attempt" % channel
                )
            await store.async_remove(channel)

    async def async_get_lighting_schemes(self, channel: int) -> list[str] | None:
        """The illumination modes this channel's camera reports having.

        Read-only setup probe. Returns the device's own spellings, or None
        where the camera does not offer the dual-light solution, so a channel
        this was not built for simply gets no entity. Any refusal is a no:
        a capability question must never be the thing that fails setup.
        """
        try:
            return await self._rpc2_shared_call(
                lambda client: client.get_lighting_schemes(channel)
            )
        except Exception as error:  # pylint: disable=broad-except
            _LOGGER.debug(
                "No lighting scheme capability on channel %s", channel, exc_info=error
            )
            return None

    async def async_get_channel_lighting_scheme(self, channel: int) -> dict:
        """Read this channel's scene modes for the illumination selector."""
        async with self._request_slot(), asyncio.timeout(TIMEOUT_SECONDS):
            response = await self._rpc2_shared_call(
                lambda client: client.get_config(
                    {"name": "LightingScheme", "onlyLocal": False, "channel": channel}
                )
            )
        table = response.get("table")
        if (
            not isinstance(table, list)
            or not table
            or not all(
                isinstance(profile, dict)
                and isinstance(profile.get("LightingMode"), str)
                and bool(profile["LightingMode"])
                for profile in table
            )
        ):
            raise ValueError("The channel did not return its LightingScheme scenes")
        return flatten_rpc2_config(
            "LightingScheme", table, "table.LightingScheme[%d]" % channel
        )

    async def async_set_channel_scoped_lighting_scheme(
        self, channel: int, mode: str
    ) -> None:
        """Write one illumination mode to every scene of a recorder channel.

        Every scene rather than the live one. Resolving which scene is live
        means reading `VideoInMode`, which carries three different shapes on
        one recorder (#458), and getting that resolution wrong is most of
        what #959 was. Setting all nine needs no resolution and matches what
        the camera's own interface does.

        Refused outright while the white-light override owns the channel: its
        restore reverts a scene only where it is still `WhiteMode`, so a mode
        chosen here would be silently undone by the next Illuminator OFF, or
        overwritten by the snapshot replayed at startup. Sharing
        `_lighting_scheme_lock` keeps the two from interleaving once past
        that check.

        Measured on a DHI-NVR5464-16P-EI driving a VSIPP-6DIRMD-I3: all three
        of `InfraredMode`, `WhiteMode` and `AIMode` write and read back, and
        the original restores cleanly.
        """

        def read():
            return self._rpc2_shared_call(
                lambda client: client.get_config(
                    {"name": "LightingScheme", "onlyLocal": False, "channel": channel}
                )
            )

        async with self._lighting_lock(), asyncio.timeout(TIMEOUT_SECONDS):
            store = self._channel_snapshot_store
            if store is not None and await store.async_get(channel) is not None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="lighting_scheme_held_by_illuminator",
                )
            scheme = (await read()).get("table")
            if not isinstance(scheme, list) or not scheme:
                raise ValueError(
                    "Dahua channel %s does not serve a LightingScheme table" % channel
                )
            wanted = [dict(profile) for profile in scheme]
            for profile in wanted:
                profile["LightingMode"] = mode
            await self._rpc2_shared_call(
                lambda client: client.set_config(
                    "LightingScheme", wanted, channel=channel
                )
            )
            # Cleared so the check below is a real read rather than the copy
            # that was cached before the write.
            clear_host_cache(self._address)
            back = (await read()).get("table") or []
            got = {
                profile.get("LightingMode")
                for profile in back
                if isinstance(profile, dict)
            }
            if (
                len(back) != len(wanted)
                or not all(
                    isinstance(profile, dict) and profile.get("LightingMode") == mode
                    for profile in back
                )
                or got != {mode}
            ):
                # Accepted and ignored is a refusal here. These devices answer
                # OK to writes they do not act on, so the read-back is the
                # only thing that distinguishes the two.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="lighting_scheme_not_accepted",
                    translation_placeholders={
                        "mode": mode,
                        "got": ", ".join(sorted(str(value) for value in got)),
                    },
                )

    async def async_channel_scoped_white_light_supported(self, channel: int) -> bool:
        """Whether this channel's LightingScheme + Lighting_V2 answer per channel
        in a shape the white-light override can drive (#959).

        A read-only setup probe used only to decide routing. Channel-scoped,
        because a recorder refuses the channel-less read of these tables. Any
        refusal or unexpected shape means no, so a camera this was not built for
        stays on its existing path; a probe failure must never fail setup.
        """
        try:
            scheme = (
                await self._rpc2_shared_call(
                    lambda client: client.get_config(
                        {
                            "name": "LightingScheme",
                            "onlyLocal": False,
                            "channel": channel,
                        }
                    )
                )
            ).get("table")
            lighting = (
                await self._rpc2_shared_call(
                    lambda client: client.get_config(
                        {"name": "Lighting_V2", "onlyLocal": False, "channel": channel}
                    )
                )
            ).get("table")
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Channel-scoped lighting probe failed on %s channel %s",
                self._address,
                channel,
                exc_info=True,
            )
            return False
        return wlo.lighting_shape(scheme, lighting) is not None

    def _new_dhip_transport(self):
        """The socket a no-HTTP monitor is read over, or None for everything else.

        Built here rather than in the transport, so the auth budget it spends
        is this host's: `async_record_host_auth_refusal` is the same counter
        the polls, the CGI event stream and the doorbell listener share, and
        a VTH enforces `LockLoginEnable` with `LockLoginTimes: 5` and
        `LoginFailLockTime: 300` (measured on 3.000.0012000.0.R). A transport
        that reconnects and re-logs in on its own schedule is exactly how #729
        happened on the other transports, and locking this device out locks its
        owner out of correcting it.
        """
        if not self._rpc2_over_dhip:
            return None

        # Imported here, not at the top: host.py imports this module, so the
        # other direction is a cycle. The counter is host state rather than
        # client state, which is why it lives there.
        from .host import (
            MAX_AUTH_REFUSALS,
            async_record_host_auth_refusal,
            host_auth_budget_exhausted,
        )

        def refused(reason) -> bool:
            return (
                async_record_host_auth_refusal(self._address, "dhip transport")
                >= MAX_AUTH_REFUSALS
            )

        return DhipTransport(
            self._address,
            self._username,
            self._password,
            on_login_refused=refused,
            login_allowed=lambda: not host_auth_budget_exhausted(self._address),
        )

    @staticmethod
    def _new_rpc2_session() -> aiohttp.ClientSession:
        """Use an isolated RPC2 session whose cookie jar accepts IP hosts."""
        # The unsafe cookie jar is load bearing: RPC2 sets a cookie against a
        # bare IP, which the default jar drops. enable_cleanup_closed is not --
        # aiohttp ignores it on every Python Home Assistant now runs on and
        # warns once per connector for the trouble, which is why the shared
        # connector dropped it too.
        #
        # SSL_CONTEXT and not ssl=False. Neither verifies the certificate, but
        # ssl=False keeps Python's own cipher list, which has no RSA key
        # exchange. An XVR5116HS-I3 accepts nothing else, so every CGI request
        # reached it over HTTPS and no RPC2 one did (#1301). Imported here
        # because host.py imports this module.
        from .host import SSL_CONTEXT

        return aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=SSL_CONTEXT),
            cookie_jar=aiohttp.CookieJar(unsafe=True),
        )

    def _rpc2_session(self) -> aiohttp.ClientSession:
        """Returns this client's RPC2 session, building it on first use.

        Sessions are meant to be long lived. Creating one per call also built a
        connector and a connection pool each time, and threw them away again.
        """
        if self._rpc2_session_instance is None or self._rpc2_session_instance.closed:
            self._rpc2_session_instance = self._new_rpc2_session()
        return self._rpc2_session_instance

    def _refuse_if_closing(self) -> None:
        """Refuse a read this client is no longer in a position to make.

        Between the flag below and `cancel_reads_issued_on`, every read of a
        closing client falls on one side or the other, and that partition is
        the point of setting the flag synchronously. A read registered before
        the flag is in the cache when the sweep runs, so the sweep stops it. A
        read asked for after the flag never starts. Nothing in `get` awaits
        between this check and registering the entry, so there is no third
        case.

        Checking `self._session.closed` instead would leave one: `close()`
        awaits three times before the coordinator closes the session, and a
        read issued during those awaits sees a session that is open, registers
        itself after the sweep has already passed, and fails exactly as
        reported.
        """
        if self._closing:
            raise ReadAfterClose(f"{self._address} is closing")

    async def close(self) -> None:
        """Releases anything this client owns. Safe to call more than once.

        The release is guarded by its own flag rather than by whether a socket
        closed cleanly: a failed close must not leave a second call able to
        decrement the host's refcount again.
        """
        # Before the first await, so that no read can be registered after the
        # sweep below has looked for it. See `_refuse_if_closing`.
        self._closing = True

        # First, because everything below takes away what a read in flight is
        # using. A read that outlives the session it was issued on fails in a
        # way nobody is waiting for (#1043).
        await cancel_reads_issued_on(self._session)

        if self._rpc2_acquired and not self._rpc2_released:
            self._rpc2_released = True
            await _release_rpc2(self._rpc2_key())
        session = self._rpc2_session_instance
        self._rpc2_session_instance = None
        if session is not None and not session.closed:
            await session.close()

    async def async_get_ptz_preset_ids(self, channel_index: int) -> list[int]:
        """Read the real preset IDs exposed by Web5.0 RPC2."""
        session = self._rpc2_session()
        rpc2 = DahuaRpc2Client(
            self._username,
            self._password,
            self._address,
            self._port,
            self._rtsp_port,
            session,
            self._use_https,
        )
        try:
            async with asyncio.timeout(5):
                presets = await rpc2.async_get_ptz_presets(channel_index)
            ids = self.parse_ptz_preset_ids(presets)
            if presets and not ids:
                raise ValueError("Dahua RPC2 preset response contains no valid IDs")
            return ids
        finally:
            try:
                async with asyncio.timeout(3):
                    logout_ok = await rpc2.logout()
                if not logout_ok:
                    _LOGGER.debug("RPC2 logout reported failure after preset discovery")
            except Exception:
                _LOGGER.debug(
                    "RPC2 logout failed after preset discovery", exc_info=True
                )

    async def async_goto_preset_rpc2(self, channel: int, position: int) -> dict:
        """Go to a real preset through the hardware-validated RPC2 contract."""
        session = self._rpc2_session()
        rpc2 = DahuaRpc2Client(
            self._username,
            self._password,
            self._address,
            self._port,
            self._rtsp_port,
            session,
            self._use_https,
        )
        try:
            async with asyncio.timeout(5):
                return await rpc2.async_goto_preset_position(channel, position)
        finally:
            try:
                async with asyncio.timeout(3):
                    logout_ok = await rpc2.logout()
                if not logout_ok:
                    _LOGGER.debug("RPC2 logout reported failure after GotoPreset")
            except Exception:
                _LOGGER.debug("RPC2 logout failed after GotoPreset", exc_info=True)

    async def _async_privacy_mode_rpc2(self, action, description: str):
        """Run one privacy-mode operation over this client's RPC2 session."""
        session = self._rpc2_session()
        rpc2 = DahuaRpc2Client(
            self._username,
            self._password,
            self._address,
            self._port,
            self._rtsp_port,
            session,
            self._use_https,
        )
        try:
            async with asyncio.timeout(5):
                return await action(rpc2)
        finally:
            try:
                async with asyncio.timeout(3):
                    logout_ok = await rpc2.logout()
                if not logout_ok:
                    _LOGGER.debug("RPC2 logout reported failure after %s", description)
            except Exception:
                _LOGGER.debug("RPC2 logout failed after %s", description, exc_info=True)

    async def async_privacy_mode_over_cgi(self):
        """(row index, enabled) for this camera's LeLensMask, or None.

        Judged by what comes back rather than by an exception, for the reason
        async_detect_lighting_support gives: async_get_config swallows a
        ClientResponseError and returns {}, and a device can also answer 200
        with an empty body for a table it does not have -- a recorder on #669
        does exactly that for VideoAnalyseRule. Neither of those is "privacy
        mode is off", so only a response actually carrying the key counts.

        The index is returned, and not assumed, because the write has to reach
        the row the state was read from. Accepting any row while always writing
        row 0 would be a control that reports one thing and changes another on
        any device that reports more than one -- the shape of #679, #683 and
        #689. Which row a device uses is not something I can check: neither of
        mine carries this table at all.

        Lowest index first, so the answer does not depend on dict ordering.
        """
        data = await self.async_get_config("LeLensMask")
        if not data:
            return None
        for key in sorted(data):
            match = re.match(r"table\.LeLensMask\[(\d+)\]\.Enable$", key)
            if match:
                return int(match.group(1)), str(data[key]).strip().lower() == "true"
        return None

    async def async_get_privacy_mode(self) -> bool:
        """Return True if the camera's lens privacy mask is enabled.

        CGI first. The RPC2 route came first historically, but #379 has a camera
        -- an IP4M-1041W -- whose LeLensMask is readable and writable over CGI
        while RPC2 answers `Authority:check failure`, which looks like a
        permissions problem and is not one. Plain CGI is also what the Amcrest
        integration uses for this, and it costs no login of its own, where the
        RPC2 path logs in and out around every call.

        RPC2 stays as the fallback: it is the route the feature was built and
        verified on, and a camera that answers only there must keep working.
        """
        over_cgi = await self.async_privacy_mode_over_cgi()
        if over_cgi is not None:
            return over_cgi[1]
        return await self._async_privacy_mode_rpc2(
            lambda rpc2: rpc2.async_get_privacy_mode(), "privacy mode read"
        )

    async def async_set_privacy_mode(self, enabled: bool) -> None:
        """Enable or disable the camera's lens privacy mask.

        Written over whichever transport can read it, so the write never goes
        somewhere the state is not read back from.

        The CGI write names only Enable. setConfig merges, so the camera keeps
        its own TimeSection schedule -- which is what the RPC2 path takes the
        trouble to read back and rewrite by hand.
        """
        row = await self.async_privacy_mode_over_cgi()
        if row is not None:
            url = (
                "/cgi-bin/configManager.cgi?action=setConfig"
                f"&LeLensMask[{row[0]}].Enable={str(bool(enabled)).lower()}"
            )
            await self.get(url, True)
            return
        await self._async_privacy_mode_rpc2(
            lambda rpc2: rpc2.async_set_privacy_mode(enabled), "privacy mode write"
        )

    async def async_get_light_global_enabled(self) -> dict:
        """
        Returns the state of the Amcrest blue ring light (if it's on or off)
        Example output:
        table.LightGlobal[0].Enable=true
        """
        # Same as async_get_disarming_linkage, and the most exposed of the
        # four: the poll reads this one on `is_amcrest_doorbell()` alone, which
        # is a model-name test with no probe behind it, so the first evidence
        # that a rebadge does not serve the table was the whole entry failing.
        return await self.async_get_config("LightGlobal[0].Enable")

    async def async_get_floodlightmode(self) -> int:
        """async_get_floodlightmode gets the floodlight mode as its number.

        1 motion activation, 2 manual, 3 schedule, 4 PIR. The endpoint answers
        a config table, so the mode is pulled out of whichever single key this
        firmware used; a malformed or refused answer reports 2 (manual), which
        is the mode the light entity itself writes while it is on.
        """
        try:
            config = await self.async_get_config("FloodLightMode.Mode")
        except aiohttp.ClientResponseError:
            return 2
        if isinstance(config, dict):
            if "FloodLightMode.Mode" in config:
                config = config["FloodLightMode.Mode"]
            elif len(config) == 1:
                config = next(iter(config.values()))
            else:
                for key, value in config.items():
                    if key.endswith(".Mode"):
                        config = value
                        break
        try:
            return int(str(config).strip())
        except (TypeError, ValueError):
            return 2

    async def async_set_floodlightmode(self, mode: int) -> dict:
        """async_set_floodlightmode will set the floodlight lighting control"""
        # 1 - Motion Acvtivation
        # 2 - Manual (for manual switching)
        # 3 - Schedule
        # 4 - PIR
        url = f"/cgi-bin/configManager.cgi?action=setConfig&FloodLightMode.Mode={mode}"
        return await self.get(url)

    async def async_set_lighting_v1(
        self,
        channel: int,
        enabled: bool,
        brightness: int,
        profile_mode="0",
        bank: str = "MiddleLight",
    ) -> dict:
        """async_get_lighting_v1 will turn the IR light (InfraRed light) on or off"""
        # on = Manual, off = Off
        mode = "Manual"
        if not enabled:
            mode = "Off"
        return await self.async_set_lighting_v1_mode(
            channel, mode, brightness, profile_mode, bank
        )

    async def async_set_lighting_v2_mode(
        self,
        channel: int,
        mode: str,
        brightness: int,
        profile_mode: str,
        light_index: int = 0,
        bank: str = "MiddleLight",
    ) -> dict:
        """Set the illuminator's mode and brightness, including back to Auto.

        The light entity can only say on or off, which writes Manual or Off. Off
        is not the same as automatic: it leaves the camera's own illumination
        disabled until someone puts it back, and nothing in Home Assistant could
        do that. This is the illuminator's equivalent of
        async_set_lighting_v1_mode, which infrared has had all along.

        Mode should be one of Auto, Manual or Off; On is accepted as Manual, as
        the infrared service does.
        """
        if mode.lower() == "on":
            mode = "Manual"
        # The Dahua API expects the first character capitalised.
        mode = mode.capitalize()

        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&Lighting_V2[{channel}][{profile_mode}][{light_index}].Mode={mode}"
            f"&Lighting_V2[{channel}][{profile_mode}][{light_index}].{bank}[0].Light={brightness}"
        )
        return await self.get(url)

    async def async_set_lighting_v1_mode(
        self,
        channel: int,
        mode: str,
        brightness: int,
        profile_mode="0",
        bank="MiddleLight",
    ) -> dict:
        """
        async_set_lighting_v1_mode will set IR light (InfraRed light) mode and brightness
        Mode should be one of: Manual, Off, or Auto
        Brightness should be between 0 and 100 inclusive. 100 being the brightest
        """

        if mode.lower() == "on":
            mode = "Manual"
        # Dahua api expects the first char to be capital
        mode = mode.capitalize()

        # The profile is the caller's, not a hardcoded 0. The poll reads this
        # channel's live profile, so writing to 0 wrote somewhere the state is
        # not read back from, and on a camera running night the camera is not
        # rendering from it either.
        # The bank is the caller's, not a hardcoded MiddleLight. Measured on a
        # DHI-NVR5464-16P-EI: channel 3 has NearLight and FarLight and no middle
        # bank, so naming MiddleLight made the device answer 200 with the body
        # "Error" -- accepted by every write method as success -- while channel 6
        # of the same recorder has only MiddleLight.
        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&Lighting[{channel}][{profile_mode}].Mode={mode}"
        )

        # Only write a brightness when the device has a bank to write it to. A
        # doorbell's Lighting row is Mode only, and appending a MiddleLight term
        # for a field it does not have is what the VTO2202F threw on (#963). bank
        # is None exactly when the coordinator found no bank in the row.
        if bank is not None:
            url += f"&Lighting[{channel}][{profile_mode}].{bank}[0].Light={brightness}"

        return await self.get(url)

    async def async_goto_preset_position(self, channel: int, position: int) -> dict:
        """
        async_goto_preset_position will go to a specific preset position
        Position should be between 1 and 10 inclusive.
        """

        url = f"/cgi-bin/ptz.cgi?action=start&channel={channel}&code=GotoPreset&arg1=0&arg2={position}&arg3=0"
        return await self.get(url)

    async def async_ptz_move(
        self, channel: int, code: str, speed: int, duration: float
    ) -> None:
        """Move the camera, then stop it.

        ptz.cgi has no notion of moving by an amount: a start begins the
        motion and it continues until a matching stop, so the duration is
        how far it goes. That is also why the stop is in a finally. A
        request that fails after the start would otherwise leave the
        camera turning until something else stopped it.

        A diagonal carries the speed in both arg1 and arg2, a straight move
        and a zoom in arg2 alone. See PTZ_DIAGONAL_CODES.
        """
        arg1 = speed if code in PTZ_DIAGONAL_CODES else 0
        base = (
            "/cgi-bin/ptz.cgi?action={0}&channel={1}&code={2}"
            "&arg1={3}&arg2={4}&arg3=0"
        )
        await self.get(base.format("start", channel, code, arg1, speed))
        try:
            await asyncio.sleep(duration)
        finally:
            await self.get(base.format("stop", channel, code, arg1, speed))

    async def async_set_profile_schedule_times(
        self,
        channel: int,
        day_start: datetime_time | None = None,
        night_start: datetime_time | None = None,
    ) -> ProfileScheduleTimes:
        """Set Profile Schedule times while preserving the complete VideoInMode table."""
        lock = _HOST_VIDEO_IN_MODE_LOCKS.setdefault(self._device, asyncio.Lock())
        async with lock:

            async def read_modify_write(client):
                response = await client.get_config({"name": "VideoInMode"})
                table = response.get("table")
                if table is None:
                    table = (response.get("params") or {}).get("table")
                if not isinstance(table, list):
                    raise ConnectionError("VideoInMode did not return a table")
                if channel < 0 or channel >= len(table):
                    raise ConnectionError(f"VideoInMode has no channel {channel}")
                if resolve_profile_management_table(table, channel) != "schedule":
                    raise RuntimeError("Profile Management is not in Schedule mode")
                current = resolve_profile_schedule_table(table, channel)
                if current is None:
                    raise ConnectionError(
                        "VideoInMode has no unambiguous Schedule interval"
                    )
                # A single time entity owns only its endpoint. Preserve the
                # peer from this fresh read under the lock, not a cached poll.
                requested_day = current.day_start if day_start is None else day_start
                requested_night = (
                    current.night_start if night_start is None else night_start
                )
                wanted = profile_schedule_table_with_times(
                    table, channel, requested_day, requested_night
                )
                # No `channel`: this is the host-wide table that was just read.
                # Naming a channel makes the whole list that channel's value,
                # nesting it one level deeper on every write (#1275).
                await client.set_config("VideoInMode", wanted)
                readback = await client.get_config({"name": "VideoInMode"})
                back = readback.get("table")
                if back is None:
                    back = (readback.get("params") or {}).get("table")
                actual = (
                    resolve_profile_schedule_table(back, channel)
                    if isinstance(back, list)
                    else None
                )
                if (
                    actual is None
                    or actual.day_start != requested_day
                    or actual.night_start != requested_night
                ):
                    raise RuntimeError(
                        "The camera did not apply the requested Profile Schedule"
                    )
                # The resolver looks through wrappers, so the values alone
                # cannot tell a write that nested the row from a good one.
                if _row_came_back_deeper(table, back, channel):
                    raise RuntimeError(
                        "The camera returned VideoInMode nested after the write"
                    )
                return actual

            clear_host_cache(self._device)
            result = await self._rpc2_shared_call(read_modify_write)
            clear_host_cache(self._device)
            return result

    async def async_set_profile_management(self, channel: int, option: str) -> str:
        """Set Profile Management by preserving the camera's VideoInMode table."""
        if option not in PROFILE_MANAGEMENT_VALUES_BY_OPTION:
            raise ValueError(f"Unknown profile management option: {option}")

        lock = _HOST_VIDEO_IN_MODE_LOCKS.setdefault(self._device, asyncio.Lock())
        async with lock:

            async def read_modify_write(client):
                response = await client.get_config({"name": "VideoInMode"})
                table = response.get("table")
                if table is None:
                    table = (response.get("params") or {}).get("table")
                if not isinstance(table, list):
                    raise ConnectionError("VideoInMode did not return a table")

                wanted = profile_management_table_with_option(table, channel, option)
                # Host-wide table, so no `channel` (#1275).
                await client.set_config("VideoInMode", wanted)

                readback = await client.get_config({"name": "VideoInMode"})
                back = readback.get("table")
                if back is None:
                    back = (readback.get("params") or {}).get("table")
                got = (
                    resolve_profile_management_table(back, channel)
                    if isinstance(back, list)
                    else None
                )
                if got != option:
                    raise ConnectionError(
                        f"VideoInMode accepted {option!r} but read back {got!r}"
                    )
                # As for the Schedule write: right values, wrong shape (#1275).
                if _row_came_back_deeper(table, back, channel):
                    raise ConnectionError(
                        "The camera returned VideoInMode nested after the write"
                    )
                return got

            clear_host_cache(self._device)
            result = await self._rpc2_shared_call(read_modify_write)
            clear_host_cache(self._device)
            return result

    async def async_set_video_profile_mode(self, channel: int, mode: str):
        """
        async_set_video_profile_mode will set camera's profile mode to day or night
        Mode should be one of: Day or Night
        """

        if mode.lower() == "night":
            mode = "1"
        else:
            # Default to "day", which is 0
            mode = "0"

        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoInMode[{channel}].Config[0]={mode}"
        # A Profile Management write puts the complete host-wide table back.
        # Keep this addressed write outside its read/modify/write window too.
        lock = _HOST_VIDEO_IN_MODE_LOCKS.setdefault(self._device, asyncio.Lock())
        async with lock:
            return await self.get(url, True)

    async def async_adjustfocus_v1(self, focus: str, zoom: str):
        """
        async_adjustfocus will set the zoom and focus
        """

        url = f"/cgi-bin/devVideoInput.cgi?action=adjustFocus&focus={focus}&zoom={zoom}"
        return await self.get(url, True)

    async def async_autofocus(self):
        """Trigger autofocus using the parameter-free camera CGI command."""
        return await self.get("/cgi-bin/devVideoInput.cgi?action=autoFocus", True)

    async def _async_get_privacy_mask_config(self, name: str) -> dict:
        """Resolve mask ownership from a fresh, readable table before a write."""
        url = f"/cgi-bin/configManager.cgi?action=getConfig&name={name}"
        _HOST_CACHE.pop((self._device, self._username, url), None)
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError as error:
            if error.status not in self.CONFIG_CGI_ABSENT:
                raise
            return {}

    async def async_setprivacymask(self, index: int, enabled: bool, channel: int = 0):
        """Show or hide one privacy mask, in whichever table this camera keeps it.

        Two tables can hold these, and which one drives the picture is a property
        of the firmware rather than of the model:

        * `PrivacyMasking[0][index].Enable`, which is all this used to write;
        * `VideoWidget[channel].Covers[index].EncodeBlend`, the older shape, and
          the one the camera in #1184 actually renders from.

        **Decided on what the device holds.** A mask row with no coordinates
        cannot blank any part of the picture, so a `PrivacyMasking` row whose
        `Rect` and `Polygon` are all zero is an empty slot rather than a mask,
        and the write goes to the `Covers` row of the same index instead. Where
        both describe a region `PrivacyMasking` wins, so a camera this already
        worked on is written exactly where it was written before.

        Measured on @jackouille2's camera for #1184, from the integration's own
        reads of both tables: `PrivacyMasking` carries 24 rows whose every
        `Rect` and `Polygon` value is `0`, while `VideoWidget[0].Covers` carries
        four with real coordinates, of which the one that is visible is the one
        with `EncodeBlend` true. So the old write was neither refused nor
        ignored. It enabled a mask covering nothing, and `200 OK` was the honest
        answer to it, which is why nothing in the integration could tell.

        Raises rather than writing to a slot and reporting success, because a
        service that answers OK and changes nothing is the whole of #1184.
        """
        # Index 0 and not the channel, deliberately: the first index of this
        # table has never been seen with anything else in it, nobody has
        # reported a recorder keeping masks here, and the only measurement in
        # hand is a single-channel camera. Changing it would be a guess at the
        # expense of the cameras this works on.
        masking = await self._async_get_privacy_mask_config("PrivacyMasking")
        if privacy_mask_has_a_region(masking, "table.PrivacyMasking[0][%d]." % index):
            url = (
                "/cgi-bin/configManager.cgi?action=setConfig"
                "&PrivacyMasking[0][%d].Enable=%s" % (index, str(enabled).lower())
            )
            return await self.get(url, True)

        widget = await self._async_get_privacy_mask_config("VideoWidget")
        prefix = "table.VideoWidget[%d].Covers[%d]." % (channel, index)
        if privacy_mask_has_a_region(widget, prefix):
            # `EncodeBlend` and not `PreviewBlend`: the first is burned into the
            # stream and the recording, the second only into the camera's own
            # preview. In #1184's dump the visible mask has EncodeBlend true and
            # PreviewBlend false, and the URL the reporter drove by hand sets
            # EncodeBlend.
            url = (
                "/cgi-bin/configManager.cgi?action=setConfig"
                "&VideoWidget[%d].Covers[%d].EncodeBlend=%s"
                % (channel, index, str(enabled).lower())
            )
            return await self.get(url, True)

        if not masking and not widget:
            # Both reads came back empty, which `async_get_config` also returns
            # for a refusal. Saying "no mask there" would send somebody looking
            # at their masks instead of at their connection.
            raise ValueError(
                "%s answered neither PrivacyMasking nor VideoWidget, so where it "
                "keeps privacy masks could not be read" % self._address
            )
        raise ValueError(
            "%s has no privacy mask at index %d to show or hide: PrivacyMasking "
            "has %d row(s) and none at that index describes a region, VideoWidget "
            "has %d cover(s) on channel %d. Draw the mask on the camera first, and "
            "count from 0"
            % (
                self._address,
                index,
                privacy_mask_row_count(
                    masking, r"table\.PrivacyMasking\[\d+\]\[(\d+)\]\."
                ),
                privacy_mask_row_count(
                    widget, r"table\.VideoWidget\[%d\]\.Covers\[(\d+)\]\." % channel
                ),
                channel,
            )
        )

    async def async_set_night_switch_mode(self, channel: int, mode: str):
        """
        async_set_night_switch_mode is the same as async_set_video_profile_mode when accessing the camera
        through a lorex NVR
        Mode should be one of: Day or Night
        """

        if mode.lower() == "night":
            mode = "3"
        else:
            # Default to "day", which is 0
            mode = "0"

        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoInOptions[{channel}].NightOptions.SwitchMode={mode}"
        _LOGGER.debug("Switching night mode: %s", url)
        return await self.get(url, True)

    async def async_enable_channel_title(
        self,
        channel: int,
        enabled: bool,
    ):
        """async_set_enable_channel_title will enable or disables the camera's channel title overlay"""
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{channel}].ChannelTitle.EncodeBlend={str(enabled).lower()}"
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could enable/disable channel title")

    async def async_enable_time_overlay(self, channel: int, enabled: bool):
        """async_set_enable_time_overlay will enable or disables the camera's time overlay"""
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{channel}].TimeTitle.EncodeBlend={str(enabled).lower()}"
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not enable/disable time overlay")

    async def async_enable_text_overlay(self, channel: int, group: int, enabled: bool):
        """async_set_enable_text_overlay will enable or disables the camera's text overlay"""
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{channel}].CustomTitle[{group}].EncodeBlend={str(enabled).lower()}"
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not enable/disable text overlay")

    async def async_enable_custom_overlay(
        self, channel: int, group: int, enabled: bool
    ):
        """async_set_enable_custom_overlay will enable or disables the camera's custom overlay"""
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{channel}].UserDefinedTitle[{group}].EncodeBlend={str(enabled).lower()}"
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not enable/disable customer overlay")

    async def async_set_video_widget_overlay(
        self, channel: int, field: str, enabled: bool
    ):
        """Show or hide one VideoWidget overlay by its field name.

        The switch platform carries one field per entity, and the three
        visibility fields are spelled differently by the table, so the field is
        passed whole rather than rebuilt from a group number. The specific
        `async_enable_*` methods above remain for the services. This used to
        need a branch per overlay in the entity.
        """
        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            "&VideoWidget[{0}].{1}={2}".format(channel, field, str(enabled).lower())
        )
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not set video overlay visibility")

    async def async_get_remote_devices(self) -> dict:
        """Read the recorder's camera slots.

        Host wide, and only meaningful on a recorder. A standalone camera
        either has no such table or reports nothing useful, and the caller
        treats an empty answer as "nothing to offer".
        """
        return await self.get(
            "/cgi-bin/configManager.cgi?action=getConfig&name=RemoteDevice"
        )

    async def async_get_video_widget(self) -> dict:
        """Read the overlay configuration.

        One table for the whole device, indexed by channel, so the channels
        of a recorder share this read. It is a getConfig, so the shared
        cache answers it and a write from here drops that cache.
        """
        return await self.get(
            "/cgi-bin/configManager.cgi?action=getConfig&name=VideoWidget"
        )

    async def async_get_channel_title(self) -> dict:
        """Read the channel title table, letting refusals raise.

        The title entity's poll and its capability probe share this read. It is
        strict for the same reason `async_probe_video_in_options` is: a 403 from
        a restricted account must be recorded as a refusal and must let the
        poll keep the last value, not look like a device with no such table.
        The URL carries no channel, so the shared cache answers it once for
        every channel of a recorder.
        """
        return await self.get(
            "/cgi-bin/configManager.cgi?action=getConfig&name=ChannelTitle"
        )

    async def async_set_service_set_channel_title(
        self, channel: int, text1: str, text2: str
    ):
        """async_set_service_set_channel_title sets the channel title"""
        text = _overlay_text(text1, text2)
        url = f"/cgi-bin/configManager.cgi?action=setConfig&ChannelTitle[{channel}].Name={text}"
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not set text")

    async def async_set_service_set_text_overlay(
        self, channel: int, group: int, *lines: str
    ):
        """async_set_service_set_text_overlay sets the video text overlay

        Variadic because the number of lines is the device's to decide, not
        ours (#312). Dahua joins them with a pipe and imposes its own cap:
        four on some models, five on one recorder's UI, fourteen on the camera
        in that issue. A device given more than it has answers the write with
        `Error`, which the check below turns into a raise, so the limit
        surfaces as a failed action rather than as a silently shorter overlay.
        """
        text = _overlay_text(*lines)
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{channel}].CustomTitle[{group}].Text={text}"
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not set text")

    async def async_set_service_set_custom_overlay(
        self, channel: int, group: int, text1: str, text2: str
    ):
        """async_set_service_set_custom_overlay sets the customer overlay on the video"""
        text = _overlay_text(text1, text2)
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoWidget[{channel}].UserDefinedTitle[{group}].Text={text}"
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not set text")

    async def async_get_lighting_scheme_mode(
        self, channel: int, profile_mode: str
    ) -> str | None:
        """Return the live LightingMode, falling back to RPC2 when needed."""

        channel_index = int(channel)
        profile_index = int(profile_mode)

        # This uses _request directly (or RPC2), bypassing get's shared cache
        # so restore capture always observes a fresh configuration.
        data = await self.async_get_lighting_scheme()
        if not data:
            return None

        key = f"table.LightingScheme[{channel_index}]" f"[{profile_index}].LightingMode"

        mode = data.get(key)

        if not isinstance(mode, str) or not mode:
            raise ValueError(
                "LightingScheme has no LightingMode for "
                f"channel={channel_index}, profile={profile_index}"
            )

        return mode

    async def async_set_lighting_scheme(
        self, channel: int, profile_mode: str, mode: str
    ) -> str:
        """Set LightingScheme through CGI setConfig.

        CGI setConfig is persistent, so the caller is responsible for
        restoring the original mode.
        """

        channel_index = int(channel)
        profile_index = int(profile_mode)

        previous_mode = await self.async_get_lighting_scheme_mode(
            channel_index,
            str(profile_index),
        )
        if previous_mode is None:
            raise ValueError("This device does not expose LightingScheme")

        if previous_mode == mode:
            return previous_mode

        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&LightingScheme[{channel_index}]"
            f"[{profile_index}].LightingMode={mode}"
        )

        await self.get(url)

        # Make the next getConfig observe the value just written.
        clear_host_cache(self._address)

        return previous_mode

    async def async_set_lighting_v2(
        self,
        channel: int,
        enabled: bool,
        brightness: int,
        profile_mode: str,
        light_index: int = 0,
        bank: str = "MiddleLight",
    ) -> dict:
        """Control one Lighting_V2 white-light entry."""

        mode = "Manual" if enabled else "Off"

        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&Lighting_V2[{channel}][{profile_mode}]"
            f"[{light_index}].Mode={mode}"
        )

        # Brightness is meaningful only when turning the light on.
        # Some cameras expose WhiteLight as NearLight rather than MiddleLight.
        if enabled:
            if bank not in ("NearLight", "MiddleLight"):
                bank = "MiddleLight"

            url += (
                f"&Lighting_V2[{channel}][{profile_mode}]"
                f"[{light_index}].{bank}[0].Light={brightness}"
            )

        _LOGGER.debug("Setting Lighting_V2 illuminator: %s", url)
        return await self.get(url)

    async def async_get_uptime_last(self) -> int:
        """Return camera uptime from RPC2 magicBox.getUpTime."""

        if not self._use_rpc2:
            raise RuntimeError("RPC2 is disabled")

        for attempt in (1, 2):
            holder = await self._shared_rpc2()
            login_task = getattr(holder, "task", None)

            try:
                async with asyncio.timeout(5):
                    response = await holder.client.request(
                        method="magicBox.getUpTime",
                        params=None,
                    )

            except Rpc2MethodRefused as refused:
                if attempt == 1 and rpc2_refusal_is_a_stale_login(refused):
                    # The session died under us, which is exactly what a reboot
                    # does. Drop it and ask again on a new one.
                    await drop_stale_rpc2_login(holder, login_task)
                    continue

                # The device answered, and the answer was no. Its session is
                # fine, so leaving it alone is the whole point: a recorder that
                # does not serve this method refuses it on every poll, and
                # tearing the login down each time made the next read on any
                # path log in again. Measured at two extra logins per poll
                # cycle on a DHI-NVR5464-16P-EI, which serves the method name
                # and refuses it with code 268632080 (#1039, #577).
                raise

            except Exception:
                # No answer at all: a timeout, a dropped connection, a reboot
                # ending the read mid-flight. This is the case the retry exists
                # for, and the login we were holding went with it.
                await drop_stale_rpc2_login(holder, login_task)

                if attempt == 2:
                    raise

                continue

            info = (response.get("params") or {}).get("info") or {}

            value = info.get("Last")

            if value is None:
                # Outside the handler deliberately. A device that answers in a
                # shape we do not understand still has a working session, and
                # asking again on a fresh login would get the same shape back.
                raise RuntimeError("magicBox.getUpTime returned no Last value")

            return int(value)

        raise RuntimeError("Unable to read camera uptime")

    async def _async_rpc2_value(self, method: str, timeout: float = 5.0) -> dict:
        """One parameterless RPC2 getter, over the shared session.

        Through `_rpc2_shared_call` rather than with its own retry, which is the
        difference between this and `async_get_uptime_last` next door. That one
        drops the shared login on *any* exception, and a device that simply does
        not implement a method has a perfectly good session -- so a refusal
        there spends a fresh login for every channel that asks, on a device that
        will never answer. `rpc2_refusal_is_a_stale_login` is the discriminator
        the repo already settled that question with.

        A read is safe to run twice, which is what `_rpc2_shared_call` asks of
        its action.
        """
        if not self._use_rpc2:
            raise RuntimeError("RPC2 is disabled")

        async def ask(client):
            async with asyncio.timeout(timeout):
                response = await client.request(method=method, params=None)
            return response.get("params") or {}

        return await self._rpc2_shared_call(ask)

    async def async_get_system_load(self) -> dict:
        """The device's processor and memory: {"usage": %, "free": b, "total": b}.

        Shared per device the way `get` shares a config read, and for a
        stronger reason than those have. A recorder is one entry with a
        coordinator per channel (#827) and they refresh *concurrently* -- setup
        gathers them all -- so "answer, then remember it for a while" would
        collapse nothing on the cycle that matters: twelve channels would each
        find nothing remembered and ask, twenty-four requests for two numbers
        that describe the box. Registering the task before awaiting it is what
        makes the other eleven wait on the first one's answer instead.

        The CGI reads get this from `get` for nothing, which is why the disk
        read (`storageDevice.cgi`, one `self.get`) needs none of this. These two
        are RPC2 calls and do not pass through there at all.

        Keyed on the device rather than the address, for the reason every shared
        read here is: two boxes behind one IP on different ports are not each
        other (#664).
        """
        self._refuse_if_closing()

        now = time.monotonic()
        entry = _HOST_SYSTEM_LOAD.get(self._device)
        if entry is None or not entry.is_usable(now):
            # Registered before it is awaited, which is the whole point: the
            # other eleven channels reach this line while the first one's
            # request is still in flight and wait on it rather than asking.
            entry = _SharedRead(
                asyncio.ensure_future(self._async_read_system_load()), self._session
            )
            _HOST_SYSTEM_LOAD[self._device] = entry

        # Shielded so that one channel's cancelled refresh -- a reload, a
        # timeout -- does not take the reading away from the others.
        answer = await asyncio.shield(entry.task)

        # Stamped only once it lands. A refusal leaves the expiry unset, so
        # is_usable rejects it and the next poll asks the device again rather
        # than being told no for the rest of the TTL.
        if _HOST_SYSTEM_LOAD.get(self._device) is entry and entry.expires_at is None:
            entry.expires_at = time.monotonic() + SYSTEM_LOAD_TTL_SECONDS

        return dict(answer)

    async def _async_read_system_load(self) -> dict:
        """The two reads behind async_get_system_load.

        One caller per shared read reaches here, the same arrangement `get` and
        `_request` have.
        """
        usage = await self.async_get_cpu_usage()
        memory = await self.async_get_memory_info()
        return {"usage": usage, **memory}

    async def async_get_cpu_usage(self) -> int:
        """The recorder's processor load, as a percentage.

        `magicBox.getCPUUsage` answers `{"usage": 28}`. Measured on a
        DHI-NVR5464-16P-EI, where it agreed with what the device reports over
        ONVIF to within one point.

        RPC2 only: there is no CGI form of this, so a device with RPC2 switched
        off has no processor sensor. That is why it is probed rather than
        assumed.
        """
        params = await self._async_rpc2_value("magicBox.getCPUUsage")
        usage = params.get("usage")
        if usage is None:
            raise RuntimeError("magicBox.getCPUUsage returned no usage")
        return int(usage)

    async def async_get_memory_info(self) -> dict:
        """The recorder's memory, as {"free": bytes, "total": bytes}.

        `magicBox.getMemoryInfo` answers both as floats -- 540459008.0 of
        1239031808.0 on the recorder this was measured against -- so they are
        returned as ints and the percentage is worked out from them rather than
        read from the device, which does not offer one.
        """
        params = await self._async_rpc2_value("magicBox.getMemoryInfo")
        free, total = params.get("free"), params.get("total")
        if free is None or total is None:
            raise RuntimeError("magicBox.getMemoryInfo returned no free/total")
        return {"free": int(free), "total": int(total)}

    async def async_get_lighting_v2_live_state(
        self,
        channel: int,
        profile_mode: str,
        light_index: int,
    ):
        """Read one Lighting_V2 row directly from the camera."""

        url = "/cgi-bin/configManager.cgi?" "action=getConfig&name=Lighting_V2"

        # This read captures the configuration immediately before HA
        # overrides the illuminator, so discard any old shared snapshot.
        clear_host_cache(self._address)

        data = await self.get(url)

        base = f"table.Lighting_V2[{channel}]" f"[{profile_mode}][{light_index}]"

        mode = data.get(f"{base}.Mode")

        near_key = f"{base}.NearLight[0].Light"
        middle_key = f"{base}.MiddleLight[0].Light"

        if near_key in data:
            bank = "NearLight"
            value = data.get(near_key)
        elif middle_key in data:
            bank = "MiddleLight"
            value = data.get(middle_key)
        else:
            bank = "MiddleLight"
            value = None

        try:
            brightness = int(value) if value is not None else None
        except (TypeError, ValueError):
            brightness = None

        if mode is None:
            raise RuntimeError(
                "Could not read live Lighting_V2 state "
                f"for channel={channel} "
                f"profile={profile_mode} "
                f"index={light_index}"
            )

        return mode, bank, brightness

    async def async_set_lighting_v2_raw(
        self,
        channel: int,
        profile_mode: str,
        light_index: int,
        mode: str,
        bank: str = "MiddleLight",
        brightness=None,
    ) -> dict:
        """Write an exact Lighting_V2 mode and optional brightness."""

        url = (
            "/cgi-bin/configManager.cgi?action=setConfig"
            f"&Lighting_V2[{channel}][{profile_mode}]"
            f"[{light_index}].Mode={mode}"
        )

        if brightness is not None:
            if bank not in ("NearLight", "MiddleLight"):
                bank = "MiddleLight"

            url += (
                f"&Lighting_V2[{channel}][{profile_mode}]"
                f"[{light_index}].{bank}[0].Light={brightness}"
            )

        _LOGGER.debug("Setting raw Lighting_V2: %s", url)
        return await self.get(url)

    # async def async_set_lighting_v2_for_flood_lights(self, channel: int, enabled: bool, brightness: int, profile_mode: str) -> dict:
    async def async_set_lighting_v2_for_flood_lights(
        self, channel: int, enabled: bool, profile_mode: str
    ) -> dict:
        """
        async_set_lighting_v2_for_floodlights will turn on or off the flood light on the camera. If turning on, the brightness will be used.
        brightness is in the range of 0 to 100 inclusive where 100 is the brightest.
        NOTE: While the flood lights do support an auto or "smart" mode, the api does not handle this change properly.
              If one wishes to make the change back to auto, it must be done in the 'Amcrest Smart Home' smartphone app.

        profile_mode: 0=day, 1=night, 2=scene
        """

        # on = Manual, off = Off
        mode = "Manual"
        if not enabled:
            mode = "Off"
        url_base = "/cgi-bin/configManager.cgi?action=setConfig"
        mode_cmnd = f"Lighting_V2[{channel}][{profile_mode}][1].Mode={mode}"
        # brightness_cmnd = f'Lighting_V2[{channel}][{profile_mode}][1].MiddleLight[0].Light={brightness}'
        # url = f'{url_base}&{mode_cmnd}&{brightness_cmnd}'
        url = f"{url_base}&{mode_cmnd}"
        _LOGGER.debug("Switching light: %s", url)
        return await self.get(url)

    async def async_set_lighting_v2_for_amcrest_doorbells(self, mode: str) -> dict:
        """
        async_set_lighting_v2_for_amcrest_doorbells will turn on or off the white light on Amcrest doorbells
        mode: On, Off, Flicker
        """
        mode = mode.lower()
        cmd = "Off"
        if mode == "on":
            cmd = "ForceOn&Lighting_V2[0][0][1].State=On"
        elif mode in ("strobe", "flicker"):
            cmd = "ForceOn&Lighting_V2[0][0][1].State=Flicker"

        url = f"/cgi-bin/configManager.cgi?action=setConfig&Lighting_V2[0][0][1].Mode={cmd}"
        _LOGGER.debug("Turning doorbell light on: %s", url)
        return await self.get(url)

    async def async_set_video_in_day_night_mode(
        self, channel: int, config_type: str, mode: str
    ):
        """
        async_set_video_in_day_night_mode will set the video dan/night config. For example to see it to Color or Black
        and white.

        config_type is one of  "general", "day", or "night"
        mode is one of: "Color", "Brightness", or "BlackWhite". Note Brightness is also known as "Auto"
        """

        # Map the input to the Dahua required integer: 0=day, 1=night, 2=general
        if config_type == "day":
            config_no = 0
        elif config_type == "night":
            config_no = 1
        else:
            # general
            config_no = 2

        # Map the mode
        if mode is None or mode.lower() == "auto" or mode.lower() == "brightness":
            mode = "Brightness"
        elif mode.lower() == "color":
            mode = "Color"
        elif mode.lower() == "blackwhite":
            mode = "BlackWhite"

        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoInDayNight[{channel}][{config_no!s}].Mode={mode}"
        try:
            value = await self.get(url)
            if "OK" in value or "ok" in value:
                # Which table took the write, so the caller can read back the
                # one that moved. A camera carrying both tables writes here and
                # leaves VideoInOptions untouched, and reading the other one is
                # #1194: the picture follows and the select says Auto for ever.
                return VIDEO_IN_DAY_NIGHT
        except (aiohttp.ClientResponseError, DahuaWriteDeclined):
            # The same two shapes as the motion fallback above: a device may
            # refuse this table with a status, or answer 200 with `Error`,
            # which `get` raises as a declined write. Only the first was
            # caught, so the second left this method before the VideoInOptions
            # form below could be tried.
            pass

        # Plenty of devices do not have VideoInDayNight at all. Measured:
        # a DHI-NVR5464-16P-EI answers 400 Bad Request, a VTO answers "Unknown
        # error", and the DHI-VTO2311R-WP on #687 answers 400 -- while all three
        # carry VideoInOptions[channel].DayNightColor, which is what their own
        # web UI writes.
        #
        # Note this key is not profile scoped: VideoInOptions also carries
        # NightOptions.DayNightColor and NormalOptions.DayNightColor, and the
        # bare one is the setting the web UI exposes and the one verified to
        # work. So config_type has no effect on this path, and saying so is
        # better than picking a profile on a guess.
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VideoInOptions[{channel}].DayNightColor={DAY_NIGHT_COLOR[mode]}"
        value = await self.get(url)
        if "OK" not in value and "ok" not in value:
            raise Exception("Could not set Day/Night mode")
        # The fallback took it, so this device's Day/Night lives here whatever
        # the other table reports. A caller that had decided otherwise is told,
        # rather than being left reading a table the write no longer goes to.
        return VIDEO_IN_OPTIONS

    async def async_set_wide_dynamic_range(self, channel: int, mode: int, level: int):
        """Set the WDR mode and level together.

        Mode 0 (off) only sticks when the level is also 0: the Intelbras fork
        recorded that mode 0 alone was ignored while the level stayed at 50, on
        both of the cameras it validated. The caller owns that rule, because it
        is the one that reads the existing level; this method only writes what
        it was given, so the URL carries both fields in one request.
        """
        query = (
            "VideoInOptions[{0}].WideDynamicRangeMode={1}"
            "&VideoInOptions[{0}].WideDynamicRange={2}"
        ).format(channel, int(mode), int(level))
        return await self.get("/cgi-bin/configManager.cgi?action=setConfig&" + query)

    async def async_get_video_in_options(self, fresh: bool = False) -> dict:
        """The VideoInOptions table, including Day/Night and image controls.

        Read whole, because neither narrower spelling works: measured on a
        DHI-NVR5464-16P-EI and a VTO, both `name=VideoInOptions[0]` and
        `name=VideoInOptions[0].DayNightColor` return an empty 200.

        It is a host-wide getConfig, so the shared read cache answers it for
        every channel of a recorder and holds it for CONFIG_CACHE_TTL_SECONDS --
        one fetch per five minutes per host rather than one per poll. A write
        clears that cache for the device, so setting the mode is reflected on
        the next read rather than up to five minutes later.

        Let HTTP failures reach the coordinator's carry-forward wrapper. An
        error converted to an empty table would discard its last known state.
        """
        return await self.async_probe_video_in_options(fresh=fresh)

    async def async_probe_video_in_options(self, fresh: bool = False) -> dict:
        """Read VideoInOptions for a capability probe, letting refusals raise.

        `async_get_config` turns an HTTP refusal into `{}`, which loses the
        distinction between a failed read and a successful empty response.
        Both the capability probe and the poll need that distinction: the
        former records the refusal, and the latter keeps its last known state.
        The shared URL lets both callers use the same cached request.
        """
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=VideoInOptions"
        if fresh:
            _HOST_CACHE.pop((self._device, self._username, url), None)
        return await self.get(url)

    async def async_probe_video_in_day_night(self, fresh: bool = False) -> dict:
        """Read VideoInDayNight strictly, letting refusals raise.

        The same reason `async_probe_video_in_options` above exists.
        `async_get_config` turns an HTTP refusal into `{}`, which loses the
        difference between "this device refused the table" and "the table
        came back empty". Both callers here need that difference: the probe
        records a refusal rather than recording no capability, and the poll
        keeps the row it already had rather than dropping the select to
        unknown on one bad read (@rroller on #1201).
        """
        url = "/cgi-bin/configManager.cgi?action=getConfig&name=" + VIDEO_IN_DAY_NIGHT
        if fresh:
            _HOST_CACHE.pop((self._device, self._username, url), None)
        return await self.get(url)

    async def async_get_video_in_mode(self, fresh: bool = False) -> dict:
        """
        async_get_video_in_mode will return the profile mode (day/night)
        0 means config for day,
        1 means config for night, and
        2 means config for normal scene.

        table.VideoInMode[0].Config[0]=2
        table.VideoInMode[0].Mode=0
        table.VideoInMode[0].TimeSection[0][0]=0 00:00:00-24:00:00
        """

        url = "/cgi-bin/configManager.cgi?action=getConfig&name=VideoInMode"
        if fresh:
            _HOST_CACHE.pop((self._device, self._username, url), None)
        return canonicalize_video_in_mode(await self.get(url))

    async def async_set_coaxial_control_state(
        self,
        channel: int,
        dahua_type: int,
        enabled: bool,
        off_io: int = 2,
    ) -> dict:
        """
        async_set_lighting_v2 will turn on or off the white light on the camera.

        Type=1 -> white light on the camera. this is not the same as the infrared (IR) light. This is the white visible light on the camera
        Type=2 -> siren. The siren will trigger for 10 seconds or so and then turn off. I don't know how to get the siren to play forever
        NOTE: this is not the same as the infrared (IR) light. This is the white visible light on the camera
        """

        # Most cameras use IO=2 to disable an output. Some models use IO=0;
        # callers may provide that model-specific value with off_io.
        io = 1 if enabled else off_io

        url = f"/cgi-bin/coaxialControlIO.cgi?action=control&channel={channel}&info[0].Type={dahua_type}&info[0].IO={io}"
        _LOGGER.debug("Setting coaxial control state to %s: %s", io, url)
        return await self.get(url)

    async def async_set_nvr_coaxial_control_state(
        self, channel: int, dahua_type: int, enabled: bool
    ) -> dict:
        """Set an NVR-connected camera's coaxial deterrence state."""
        io = 1 if enabled else 2
        url = (
            f"/cgi-bin/coaxialControlIO.cgi?action=control&channel={channel}"
            f"&info[0].Type={dahua_type}&info[0].IO={io}&info[0].TriggerMode=2"
        )
        _LOGGER.debug("Setting NVR coaxial control state to %s: %s", io, url)
        return await self.get(url)

    async def async_set_disarming_linkage(self, channel: int, enabled: bool) -> dict:
        """
        async_set_disarming_linkage will set the camera's disarming linkage (Event -> Disarming in the UI)
        """

        value = "false"
        if enabled:
            value = "true"

        url = f"/cgi-bin/configManager.cgi?action=setConfig&DisableLinkage[{channel}].Enable={value}"
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError:
            # Some cameras (e.g. DH-P3D-3F-PV-P) don't support channel-indexed disarming linkage
            url = f"/cgi-bin/configManager.cgi?action=setConfig&DisableLinkage.Enable={value}"
            return await self.get(url)

    async def async_set_event_notifications(self, channel: int, enabled: bool) -> dict:
        """
        async_set_event_notifications will set the camera's disarming event notifications (Event -> Disarming -> Event Notifications in the UI)
        """

        value = "true"
        if enabled:
            value = "false"

        url = f"/cgi-bin/configManager.cgi?action=setConfig&DisableEventNotify[{channel}].Enable={value}"
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError:
            # Some cameras (e.g. DH-P3D-3F-PV-P) don't support channel-indexed event notifications
            url = f"/cgi-bin/configManager.cgi?action=setConfig&DisableEventNotify.Enable={value}"
            return await self.get(url)

    async def async_set_record_mode(self, channel: int, mode: str) -> dict:
        """
        async_set_record_mode sets the record mode.
        mode should be one of: auto, manual, or off
        """

        if mode.lower() == "auto":
            mode = "0"
        elif mode.lower() == "manual" or mode.lower() == "on":
            mode = "1"
        elif mode.lower() == "off":
            mode = "2"
        url = f"/cgi-bin/configManager.cgi?action=setConfig&RecordMode[{channel}].Mode={mode}"
        _LOGGER.debug("Setting record mode: %s", url)
        return await self.get(url)

    async def async_get_disarming_linkage(self) -> dict:
        """
        async_get_disarming_linkage will return true if the disarming linkage (Event -> Disarming in the UI) is enabled

        returns
        table.DisableLinkage.Enable=false
        """

        # Through async_get_config, not self.get: it builds this exact URL and
        # swallows a ClientResponseError. Read raw, a device that refuses the
        # table raised into the poll's fan-out, which has no return_exceptions,
        # and took every entity on the channel with it. That is #1006's shape.
        return await self.async_get_config("DisableLinkage")

    async def async_get_audio_output_count(self) -> int | None:
        """How many audio outputs the device says it has, or None if it did not say.

        `devAudioOutput.cgi?action=getCollect` answers one line, `result=N`.
        Measured (#177): `result=1` on a DH-IPC-HDW3549H-AS-PV, which has a
        speaker, on a VTO2000A, a VTO2202F and a VTO2211G, and on a
        DHI-NVR5464-16P-EI; `result=0` on an IPC-HDW2549TM-S-IL, which has a
        microphone and no speaker.

        About the device, not a channel: a recorder answers for its own audio
        output, which says nothing about the camera behind a channel.

        Raises what the request raises, so the caller can tell a refusal from
        silence. An answer with no number in it reads as None, never as 0: 0
        is the device saying it has none.
        """
        answer = await self.get("/cgi-bin/devAudioOutput.cgi?action=getCollect")
        try:
            return int(str(answer.get("result", "")).strip())
        except ValueError:
            return None

    async def async_get_cloud_connection(self) -> dict:
        """Read the device's cloud table (Dahua's easy4ip / DMSS connection).

        Host wide rather than per channel, and served under two different
        names by two different devices, which is why the caller judges on the
        key rather than on the read succeeding. Measured on a VTO2311R-WP,
        which serves both:

            table.VSP_PaaS.Enable=false     the DMSS connection itself
            table.T2UServer.Enable=false    the P2P registration beside it

        and on a VTO2000A, which answers HTTP 500 to VSP_PaaS while serving
        T2UServer and four other tables on the same request. The two are not
        the same feature: @ScratMan measured that disabling T2UServer alone
        does not stop a DMSS call, and VSP_PaaS does, so only VSP_PaaS is read
        here and a device without it gets no switch.

        Strict, unlike `async_get_config`, which turns any HTTP error into {}.
        A device answering 503 while it starts is not one without the table,
        and the probe has to be able to tell the two apart. The poll's read
        catches what this raises, because the fan-out has no
        return_exceptions.
        """
        return await self.get(
            "/cgi-bin/configManager.cgi?action=getConfig&name=VSP_PaaS"
        )

    async def async_set_cloud_connection(self, enabled: bool) -> dict:
        """Turn the device's cloud connection on or off, one field at a time.

        Addressed as `VSP_PaaS.Enable` rather than writing the table back: it
        carries the device's cloud credentials and server list, and a
        whole-table write is refused for size on at least one recorder (see
        `DahuaRpc2Client.set_config_field`).

        CGI first, with the same RPC2 fallback the smart motion writes use, so
        a device that serves no /cgi-bin/ config path at all can still be
        switched.
        """
        url = f"/cgi-bin/configManager.cgi?action=setConfig&VSP_PaaS.Enable={str(bool(enabled)).lower()}"
        try:
            return await self.get(url, True)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            _LOGGER.debug(
                "configManager.cgi answered %s on %s; setting the cloud "
                "connection over RPC2",
                cgi_error.status,
                self._address,
            )
            return await self._rpc2_set_config_field("VSP_PaaS.Enable", bool(enabled))

    async def async_get_sync_locality(self) -> dict:
        """Read what a recorder sets on a camera when the camera is added.

        Unindexed, measured on a DHI-NVR5464-16P-EI:

            table.SyncLocalityConfig.H265Enable=true
            table.SyncLocalityConfig.LanguageEnable=true
            table.SyncLocalityConfig.TimeZoneEnable=true
            table.SyncLocalityConfig.VideoStandardEnable=true

        The first is the one its web page calls "H.265 Auto Switch".

        Strict, unlike `async_get_config`, which turns any HTTP error into {}.
        A recorder answering 503 while it starts is not one without the
        setting, and the probe has to be able to tell the two apart.
        """
        return await self.get(
            "/cgi-bin/configManager.cgi?action=getConfig&name=SyncLocalityConfig"
        )

    async def async_set_h265_auto_switch(self, enabled: bool) -> dict:
        """Turn a recorder's H.265 Auto Switch on or off, that field alone.

        The other three fields of the table are the language, time zone and
        video standard, and are none of this switch's business. CGI first, with
        the same RPC2 fallback as the cloud connection above.
        """
        url = f"/cgi-bin/configManager.cgi?action=setConfig&SyncLocalityConfig.H265Enable={str(bool(enabled)).lower()}"
        try:
            return await self.get(url, True)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            _LOGGER.debug(
                "configManager.cgi answered %s on %s; setting H.265 Auto "
                "Switch over RPC2",
                cgi_error.status,
                self._address,
            )
            return await self._rpc2_set_config_field(
                "SyncLocalityConfig.H265Enable", bool(enabled)
            )

    async def async_get_external_doorbell(self) -> dict:
        """Read the doorbell's chime table (#1258).

        Measured by @prashker on an AD410, which answers

            table.ExternalDoorBell.Enable=true
            table.ExternalDoorBell.Time=0
            table.ExternalDoorBell.Type=1

        with a mechanical chime. Not every device has it: a VTO2000A answers
        HTTP 500 with the body `Error`, and a DHI-NVR5464 answers 403
        `Authority:check failure`, which is how that recorder says a table
        does not exist. So the caller judges on the key, not on the read.

        Through async_get_config, so a refusal arrives as {} rather than
        raising into the poll's fan-out, which has no return_exceptions.
        """
        return await self.async_get_config("ExternalDoorBell")

    async def async_set_doorbell_chime(self, option: str) -> dict:
        """Choose which chime the doorbell rings, or none (#1258).

        Writes Type and Time together, as one of the pairs in
        `DOORBELL_CHIME_WRITES`, each of which an AD410 has been seen to hold.
        Both fields rather than Type alone, because the digital chime's Time
        is left behind otherwise: the app's own Mechanical writes Time=0.

        The two fields are addressed one by one rather than writing the table
        back, which an AD410 edits in place: @prashker's write of `Enable`
        alone left Time and Type as they were.
        """
        if option not in DOORBELL_CHIME_WRITES:
            raise ValueError("Unsupported doorbell chime")
        chime_type, seconds = DOORBELL_CHIME_WRITES[option]
        url = f"/cgi-bin/configManager.cgi?action=setConfig&ExternalDoorBell.Type={chime_type}&ExternalDoorBell.Time={seconds}"
        return await self.get(url, verify_ok=True)

    async def async_get_intelli_tour(self) -> dict:
        """Read the AI tour plan table, every channel of it in one request.

        Measured by @MassakerGU on a DH-SDT6E432-8P-MB-A-PV1, firmware
        V3.200.0000028.0.R, a dual sensor camera that Home Assistant shows as
        two channels:

            table.IntelliTour[0]            null
            table.IntelliTour[1].Enable     true
            table.IntelliTour[1].TourPlan   ...

        So the table is indexed by channel and a channel with no tour is
        reported as nothing rather than omitted, which is why the caller judges
        on `table.IntelliTour[<channel>].Enable` being present for its own
        channel rather than on the table being non-empty.

        One request for the whole table rather than one per channel: this goes
        through the shared read cache, so a recorder's sixteen coordinators
        asking at once cost one round trip between them.

        Through async_get_config, so a refusal arrives as {} rather than
        raising into the poll's fan-out, which has no return_exceptions.
        """
        return await self.async_get_config("IntelliTour")

    async def async_set_intelli_tour(self, channel: int, enabled: bool) -> dict:
        """Start or stop one channel's AI tour plan, addressing that row only.

        Both transports measured by @MassakerGU on the SDT6E432 (#1051):

            /cgi-bin/configManager.cgi?action=setConfig&IntelliTour[1].Enable=true
            {"method": "configManager.setConfig",
             "params": {"name": "IntelliTour[1].Enable", "table": true}}

        The row is addressed rather than written back whole, which is what
        keeps the tour's own plan, its presets and its timings untouched: this
        switch starts and stops the tour and changes nothing about it. A
        whole-table write would also be refused for size on at least one
        recorder (see `DahuaRpc2Client.set_config_field`).

        CGI first with the RPC2 field write as the fallback, in that order,
        because that is the order the rest of the config writes here use and
        both were measured working on the same camera.
        """
        field = f"IntelliTour[{channel}].Enable"
        url = f"/cgi-bin/configManager.cgi?action=setConfig&{field}={str(bool(enabled)).lower()}"
        try:
            return await self.get(url, True)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            _LOGGER.debug(
                "configManager.cgi answered %s on %s; setting the tour over RPC2",
                cgi_error.status,
                self._address,
            )
            return await self._rpc2_set_config_field(field, bool(enabled))

    async def async_get_event_notifications(self) -> dict:
        """
        async_get_event_notifications will return false if the event notifications in disarmed state are enabled

        returns
        table.DisableEventNotify.Enable=false
        """

        # Same as async_get_disarming_linkage above, and for the same reason.
        return await self.async_get_config("DisableEventNotify")

    # A device answering these has no such CGI path at all, so there is
    # nothing to retry and a second transport is worth trying. Deliberately
    # NOT 400: #154 reports an intermittent 400 on a VTO whose door opened
    # anyway, and retrying that over another route could open it twice.
    # Nor 401/403, where the credentials are the problem on any transport.
    DOOR_CGI_ABSENT = (404, 501)

    # Same reasoning as DOOR_CGI_ABSENT, for the event stream: these say the
    # path is not there at all, so retrying it cannot help and a second
    # transport is the only thing that could. Not 401/403, where the
    # credentials are wrong on every transport.
    EVENT_CGI_ABSENT = (404, 501)

    # And the same for config and control endpoints. An SL300 answers 404 to every
    # /cgi-bin/ path it has, so the motion-detection toggle wrote nothing and the
    # reboot button did nothing -- both failing as though the request were wrong
    # rather than the transport.
    CONFIG_CGI_ABSENT = (404, 501)

    async def async_play_audio(
        self,
        audio: bytes,
        content_type: str,
        byte_rate: int,
        channel_number: int = 1,
    ) -> None:
        """Play a clip through the device's own speaker.

        `channel_number` is the device's own numbering, the one that goes on
        the wire, not the 0-based index the coordinator holds. Spelled out
        because this integration has got that wrong before: the number is
        usually index + 1 but some firmware uses the same value for both,
        which is what `async_device_is_zero_indexed` exists to settle (#724).

        `audio` is already in the device's format, `content_type` names it,
        and `byte_rate` is how many bytes of it make one second of sound. The
        caller supplies all three because this layer cannot know them, and the
        two candidates are a factor of four apart. Every published recipe for
        this uses A-law at 8 kHz, which is 8000 bytes a second. A VTO2000A's
        own `Encode` table reports PCM 16-bit at 16 kHz, which would be 32000
        -- but that table describes what the device's *microphone* produces,
        and nothing measured so far says the speaker consumes the same thing.
        What little there is points the other way: a push to it settled at
        about 21000 bytes a second, nearer 8 kHz than 16. Treat the speaker's
        format as unconfirmed; it is the caller's to supply precisely because
        the answer here is not in yet.

        **Paced, and the device pushes back as well.** Measured on a VTO2000A
        with the send buffer pinned to 8 KB: 194,000 bytes went out in 6.1s.
        That averages 31,683 bytes a second, but the average is mostly the
        device's buffer filling rather than its speaker draining -- the second
        half of the same push settled at about 21,000. So the device does
        apply backpressure, at a rate that has not been pinned down. Pacing
        stays because a device with a larger buffer would not push back at
        all, and #177's reporter heard only the last seconds of a long
        message, which is what that sounds like.

        **No response to wait for.** `postAudio` sends no status line at all,
        so finishing the body *is* the end of the clip and the client closes.
        Only a refusal is expected to say anything, which is what the grace
        period after the last byte is for -- including the refusal this family
        of devices gives as HTTP 200 with the body `Error`.

        **Two limits, because they catch different things.** The send is not
        bounded by the clip's own length, which would make a declared rate
        that is too high end the push part way: the device would still be
        playing and the socket would be abandoned mid-clip, which is the shape
        a VTO2000A was found hung after. Once, and the sequence there was that
        the device stopped taking bytes, the stalled session was held for about
        ten minutes, and it was then killed -- any of the three could have been
        what hung it, and nothing measured tells them apart. The design does
        not rest on knowing which: tolerating a slow drain is right under all
        three readings. Instead a device
        is allowed to drain as slowly as `AUDIO_SLOWEST_TOLERATED` times the
        declared rate before the clip is given up on, while a device that has
        stopped taking bytes altogether is cut off after
        `AUDIO_STALL_SECONDS`. A wrong rate then costs slow audio, and only a
        device that has genuinely stopped is abandoned.

        **What the stall window can and cannot see.** Three buffers sit
        between handing a piece over and the device having it: aiohttp's
        writer, which only waits once 64 KiB has built up (`LIMIT` in its
        `http_writer`), the asyncio transport, and the kernel's send buffer.
        So progress means "the socket took it", not "the device took it", and
        a clip smaller than those buffers is reported as played whether the
        device consumed it or not. Nothing here can do better: postAudio
        answers nothing at all, so there is no acknowledgement to wait for.
        Measured against a real server that stopped reading: an 8 MB push is
        noticed and raised, while a short one is not. Treat the stall window
        as the backstop that stops a long push hanging, rather than as proof
        the clip was heard.

        **Not inside `_request_slot`.** An announcement lasts as long as it
        lasts, and holding one of this host's two request slots for it would
        starve the poll of every other channel on the device. That is a trade
        rather than a freebie: the cap of two is there for the device's sake as
        much as for fairness (#577, #603), so during an announcement a device
        sees three connections instead of two. The speaker lock bounds the
        damage to one announcement at a time.
        """
        if byte_rate <= 0:
            raise ValueError("byte_rate must be a positive number of bytes a second")
        if not audio:
            return

        url = self._base + AUDIO_POST_PATH.format(channel_number)
        self._note_request(url)
        duration = len(audio) / byte_rate
        chunk = max(1, int(byte_rate // AUDIO_WRITES_PER_SECOND))

        auth = self._digest_auth()

        def authorization():
            """The header to open with, or None to go without one."""
            try:
                return auth.cached_authorization("POST", url)
            except aiohttp.ClientError:
                # A challenge this client cannot build a header from. Send
                # without one rather than failing: a device that does not ask
                # for credentials takes it anyway, and one that does will say
                # so in a 401 that the retry below can answer properly.
                _LOGGER.debug(
                    "Could not reuse %s's digest challenge for audio", self._address
                )
                return None

        async def attempt(header, may_retry):
            """Send the whole clip once.

            Returns True if the device challenged and a retry now has
            something better to send, False if this push is the end of it.

            Everything a single push needs is built in here rather than
            outside, because a retry needs its own. `body_sent` is the one
            that bites: the abandoned generator's `finally` sets it, so a
            second attempt sharing it would read "the clip has finished"
            before it had sent a byte.
            """
            # Set once the last byte has been handed to aiohttp. That moment,
            # and not the response, is what says the clip is over, so it is
            # what the waiting below is hung on.
            body_sent = asyncio.Event()
            # Whether any of it ever left. A device that cannot be reached
            # fails the wait below as well, and saying it "stopped taking
            # audio" when nothing was ever sent would point at the wrong
            # problem.
            body_started = False
            # Whether the device answered while the clip was still going out.
            # Read inside the request, where the ordering is unambiguous.
            answered_early = False
            # Whether that answer was a challenge this client can now meet.
            challenged = False
            # When the device last took something. A slow device and a dead
            # one are only told apart by this moving, so it is updated where a
            # piece has actually been handed over rather than where one was
            # prepared.
            last_progress = time.monotonic()

            async def paced_body():
                """Feeds the clip at the rate it plays at.

                Paced against a single start time rather than by sleeping a fixed
                slice per write, so a write that blocks does not stretch what
                follows it: the device hears the clip at its own speed either way.
                """
                nonlocal body_started, last_progress
                started = time.monotonic()
                sent = 0
                try:
                    while sent < len(audio):
                        piece = audio[sent : sent + chunk]
                        body_started = True
                        yield piece
                        # Control comes back here when aiohttp wants the next
                        # piece, which means the last one has gone to the socket.
                        # So this is the device taking audio, and the only place
                        # that can say so.
                        last_progress = time.monotonic()
                        sent += len(piece)
                        if sent >= len(audio):
                            # Set on handing over the last piece, not after the
                            # loop: with Content-Length declared, aiohttp writes
                            # exactly that many bytes and never asks the generator
                            # for another, so the code after this loop does not run
                            # until the generator is closed -- long after the clip
                            # is out. Waiting for that read as the device having
                            # answered before the body finished, on every clip.
                            body_sent.set()
                            return
                        behind = (sent / byte_rate) - (time.monotonic() - started)
                        if behind > 0:
                            await asyncio.sleep(behind)
                finally:
                    # The safety net for a send that was abandoned part way: it
                    # releases the waiter rather than leaving it to the timeout.
                    body_sent.set()

            headers = {
                "Content-Type": content_type,
                # Explicit, and this is load-bearing. aiohttp sends a body of
                # unknown size with `Transfer-Encoding: chunked`, and a 2018
                # embedded web server is not going to de-chunk it, so the
                # device would play the chunk-length lines as audio. Setting
                # the length here is what keeps aiohttp from choosing chunked
                # at all.
                "Content-Length": str(len(audio)),
            }
            if header:
                headers["AUTHORIZATION"] = header

            async def post():
                nonlocal answered_early, challenged
                async with self._session.post(
                    url,
                    headers=headers,
                    data=paced_body(),
                    # Its own clock. Without this the session default applies,
                    # which is a five minute total, and a long clip would be cut
                    # off mid-play by aiohttp rather than by anything here.
                    #
                    # Deliberately the looser of the two: the limits below decide
                    # when a push is given up on, and they can say why. aiohttp
                    # cutting in first would turn "playing slowly" into a bare
                    # TimeoutError, so this sits a grace period past the ceiling
                    # rather than level with it.
                    timeout=aiohttp.ClientTimeout(
                        total=(
                            duration * AUDIO_SLOWEST_TOLERATED
                            + TIMEOUT_SECONDS
                            + AUDIO_REFUSAL_GRACE_SECONDS
                            + AUDIO_PROGRESS_CHECK_SECONDS
                        ),
                        sock_connect=TIMEOUT_SECONDS,
                    ),
                ) as response:
                    # Read here, at the moment the headers land, rather than from
                    # the outcome of the race below: an answer and the last byte
                    # can both be ready in the same step of the loop, and then
                    # which future "finished first" says nothing about which
                    # actually came first.
                    answered_early = not body_sent.is_set()
                    if response.status == 401 and may_retry:
                        # Read here rather than left to `raise_for_status`,
                        # because the challenge is only in hand while the
                        # response is. A device that reissues on every call
                        # refuses the header the push opened with and says in
                        # the same breath what it would accept, which is what
                        # `curl --digest` does and this did not (#1136).
                        challenged = auth.absorb_challenge(response)
                        if challenged:
                            return
                    response.raise_for_status()
                    # A 200 is not consent. This family answers a refused write
                    # with 200 and the body `Error`, which is why every write
                    # through `get()` is checked for it; this one does not go
                    # through `get()`, so it checks for itself.
                    body = await response.text()
                    if write_was_declined(body):
                        raise DahuaWriteDeclined(
                            f"{self._address} declined the audio: {body.strip()[:80]}"
                        )

            # Two things are raced, because either can end the call and they
            # mean opposite things. The post finishing first is the device
            # answering before the clip is out, which is a refusal however
            # polite its status code. The body finishing first is the clip
            # having played, and then a refusal has only the grace period left
            # to arrive in.
            sending = asyncio.ensure_future(post())
            sent = asyncio.ensure_future(body_sent.wait())
            # The clip's own length times what a device is allowed to be out
            # by, plus a flat allowance so that a one second clip is not held
            # to a one second ceiling. Watched in slices rather than waited on
            # in one go, because a device draining slowly and a device that
            # has stopped need different answers and only the second is worth
            # abandoning quickly.
            ceiling = (
                time.monotonic() + duration * AUDIO_SLOWEST_TOLERATED + TIMEOUT_SECONDS
            )
            try:
                while True:
                    done, _ = await asyncio.wait(
                        {sending, sent},
                        timeout=AUDIO_PROGRESS_CHECK_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if done:
                        break
                    now = time.monotonic()
                    if now - last_progress > AUDIO_STALL_SECONDS:
                        raise TimeoutError(
                            f"{self._address} stopped taking audio part way through"
                            if body_started
                            else f"{self._address} never started taking the audio"
                        )
                    if now > ceiling:
                        raise TimeoutError(
                            f"{self._address} is still taking a {duration:.1f}s clip, so it is playing "
                            f"far slower than the {byte_rate} bytes a second it was sent "
                            "as"
                        )
                if sending in done:
                    # Re-raises a refusal. A 2xx gets here too, and whether
                    # that is success depends entirely on when it arrived.
                    await sending
                    if challenged:
                        # A challenge arrives before the clip is out, so it
                        # would otherwise be read as the refusal below. It is
                        # not one: the device has not turned the clip down,
                        # it has asked to be asked properly.
                        return True
                    if answered_early:
                        raise DahuaWriteDeclined(
                            f"{self._address} answered before the clip had finished, so it "
                            "played at most part of it"
                        )
                    return False
                done, _ = await asyncio.wait(
                    {sending}, timeout=AUDIO_REFUSAL_GRACE_SECONDS
                )
                if sending in done:
                    await sending
                    return challenged
                _LOGGER.debug(
                    "%s took the clip without answering, as postAudio does",
                    self._address,
                )
            finally:
                sent.cancel()
                if not sending.done():
                    sending.cancel()
                # `asyncio.wait` rather than `await sending`, because awaiting
                # a cancelled task here raises CancelledError and suppressing
                # that would swallow a cancellation aimed at *this* method: an
                # enclosing `asyncio.timeout` whose deadline lands during this
                # cleanup would then never fire. wait() reports rather than
                # raises, and leaves an outer cancel free to propagate.
                #
                # Bounded, so a library that declined to be cancelled could not
                # hold the speaker lock for ever.
                await asyncio.wait({sending}, timeout=TIMEOUT_SECONDS)

            return challenged

        _LOGGER.debug(
            "Playing %d bytes of %s on %s channel %s, about %.1fs",
            len(audio),
            content_type,
            self._address,
            channel_number,
            duration,
        )

        # Both attempts under one lock. A device that challenges would
        # otherwise let a second announcement in between the push and its
        # retry, and the two would then be interleaved on the same speaker.
        async with _speaker_lock(self._device, channel_number):
            if await attempt(authorization(), True):
                _LOGGER.debug(
                    "%s challenged the audio push, so it is being sent again "
                    "with the challenge answered",
                    self._address,
                )
                # Exactly one more, and this one may not swallow a 401. A
                # device locks out after a few refusals and the whole host
                # shares the count, so a wrong password must cost two
                # attempts per clip rather than a loop of them.
                await attempt(authorization(), False)

    async def async_access_control_open_door(self, door_id: int = 1) -> dict:
        """Open a door, over CGI, falling back to RPC2 if the CGI path is absent.

        #465's VTO answers 404 to the CGI endpoint on every channel, so on that
        firmware this has never been able to work. myhomeiot/DahuaVTO opens the
        same door over Dahua's JSON protocol instead, which that device may
        implement -- a second route is the only thing that could help.

        The fallback is not cached and not probed at setup. A remembered
        "use RPC2" would be state that can be wrong after a firmware update,
        and setup cannot probe openDoor without opening the door. One wasted
        round trip per press is nothing next to a stale decision about a lock.
        """
        url = f"/cgi-bin/accessControl.cgi?action=openDoor&UserID=101&Type=Remote&channel={door_id}"
        try:
            return await self.get(url)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.DOOR_CGI_ABSENT:
                raise
            _LOGGER.debug(
                "accessControl.cgi answered %s on %s; trying RPC2",
                cgi_error.status,
                self._address,
            )
            try:
                result = await self._async_open_door_rpc2(door_id)
            except Exception as rpc2_error:  # pylint: disable=broad-except
                # Both routes are gone. Name both, because "open door failed"
                # is not a bug report and this is the line a user will paste.
                raise ConnectionError(
                    f"Could not open door {door_id} on {self._address}: the CGI endpoint answered "
                    f"{cgi_error.status}, and RPC2 answered {rpc2_error}"
                ) from rpc2_error
            _LOGGER.info(
                "Opened door %s on %s over RPC2; this device has no "
                "accessControl CGI endpoint (it answered %s)",
                door_id,
                self._address,
                cgi_error.status,
            )
            return result

    async def _async_open_door_rpc2(self, door_id: int) -> dict:
        """One door, one session, logged out afterwards.

        A private client rather than the shared one on purpose: this is a
        one-shot user action, so it must not leave a cached session with a
        keepalive behind for someone who never enabled RPC2. Same shape as
        async_goto_preset_rpc2.

        The CGI path sends door_id as its channel and the factory counts from
        zero, so door 1 is channel 0. That mapping is inferred from
        myhomeiot/DahuaVTO, whose service defaults to channel 1 and sends 0 on
        the wire, and is consistent with #488 finding door 2 at Index 1. It is
        not verified on hardware.
        """
        session = self._rpc2_session()
        rpc2 = DahuaRpc2Client(
            self._username,
            self._password,
            self._address,
            self._port,
            self._rtsp_port,
            session,
            self._use_https,
        )
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                return await rpc2.async_open_door(max(0, door_id - 1))
        finally:
            try:
                async with asyncio.timeout(5):
                    await rpc2.logout()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug("RPC2 logout failed after openDoor", exc_info=True)

    async def async_find_recordings(
        self,
        channel: int,
        start_time: str,
        end_time: str,
        max_results: int = 200,
    ) -> list[dict]:
        """List recorded clips for a channel between two times, over RPC2.

        A private, logged-out-after client for the same reason openDoor uses
        one: browsing recordings must not leave a cached RPC2 session with a
        keepalive behind for a user who never turned RPC2 on. `channel` is
        0-based (the finder's own convention); the times are Dahua's
        "YYYY-MM-DD HH:MM:SS" form.

        A clip the recorder lists only as motion is named for the person or the
        vehicle in it, where the recorder keeps a list of those, and a clip of
        either says in `SeenFrom` when they came into view (#1316).
        """
        session = self._rpc2_session()
        rpc2 = DahuaRpc2Client(
            self._username,
            self._password,
            self._address,
            self._port,
            self._rtsp_port,
            session,
            self._use_https,
        )
        try:
            async with asyncio.timeout(FIND_RECORDINGS_TIMEOUT_SECONDS):
                records = await rpc2.async_find_recordings(
                    channel, start_time, end_time, max_results
                )
            # A list cut at its limit has lost its oldest clips, so what came
            # before the first one left is not known (#1316).
            known_from = start_time
            if len(records) >= max_results:
                known_from = min(
                    (str(record.get("StartTime") or "") for record in records),
                    default=start_time,
                )
            await self._async_name_motion_clips(rpc2, channel, records, known_from)
            return records
        finally:
            try:
                async with asyncio.timeout(5):
                    await rpc2.logout()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug("RPC2 logout failed after mediaFileFind", exc_info=True)

    async def _async_name_motion_clips(
        self,
        rpc2: DahuaRpc2Client,
        channel: int,
        records: list[dict],
        known_from: str,
    ) -> None:
        """Ask the recorder who was in its motion clips, and name them (#1316).

        On the login the clips were listed with, and only where a clip was
        recorded for motion, a person or a vehicle. A recorder that names its
        clips itself is asked too, for when each came into view. A device without
        the list refuses, and whatever goes wrong leaves the clips as they were
        listed.
        """
        window = smart_motion_window(records)
        if window is None:
            return
        try:
            async with asyncio.timeout(SMART_MOTION_TIMEOUT_SECONDS):
                detections = await rpc2.async_find_smart_motion(channel, *window)
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "%s did not list the people and vehicles on channel %s, so its "
                "motion clips keep that name and start: %r",
                self._address,
                channel,
                exception,
            )
            return
        name_motion_clips(records, detections, known_from)

    async def async_find_clip_stills(
        self, channel: int, start_time: str, end_time: str
    ) -> list[dict]:
        """List the still pictures a device holds between two times (#1316).

        The same finder as `async_find_recordings`, asked for `jpg`. Measured on
        a DHI-NVR5464: it lists one picture for every second of footage on every
        channel, two weeks back, whatever `Flags` says, and each record's
        `FilePath` is what `async_get_clip_still` fetches.

        A day of clips asks for a picture apiece, all at once, and a login for
        each would be dozens in a second on a device that logs every one. So the
        lookups that overlap share one session: it is opened by the first, each
        takes its turn, and the last one out logs it off. Nothing is left open
        between bursts, which is why `async_find_recordings` uses a session of
        its own too.
        """
        lock = self._clip_stills_lock
        if lock is None:
            lock = self._clip_stills_lock = asyncio.Lock()
        self._clip_stills_waiting += 1
        try:
            async with lock:
                rpc2 = self._clip_stills_rpc2
                if rpc2 is None:
                    rpc2 = self._clip_stills_rpc2 = DahuaRpc2Client(
                        self._username,
                        self._password,
                        self._address,
                        self._port,
                        self._rtsp_port,
                        self._rpc2_session(),
                        self._use_https,
                    )
                try:
                    async with asyncio.timeout(FIND_RECORDINGS_TIMEOUT_SECONDS):
                        return await rpc2.async_find_recordings(
                            channel,
                            start_time,
                            end_time,
                            max_results=CLIP_STILLS_PER_LOOKUP,
                            types=("jpg",),
                        )
                except BaseException:
                    # Whatever went wrong may have been the session. The next
                    # lookup starts one of its own rather than inherit it.
                    self._clip_stills_rpc2 = None
                    await self._async_clip_stills_logout(rpc2)
                    raise
        finally:
            self._clip_stills_waiting -= 1
            if not self._clip_stills_waiting:
                rpc2, self._clip_stills_rpc2 = self._clip_stills_rpc2, None
                if rpc2 is not None:
                    await self._async_clip_stills_logout(rpc2)

    @staticmethod
    async def _async_clip_stills_logout(rpc2: DahuaRpc2Client) -> None:
        try:
            async with asyncio.timeout(5):
                await rpc2.logout()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("RPC2 logout failed after a clip's picture", exc_info=True)

    async def async_get_clip_still(self, file_path: str) -> bytes:
        """Fetch one stored picture by the path the finder listed it under.

        `RPC_Loadfile` takes the path as it stands after its own name. The path
        holds square brackets, sent percent-encoded: measured on a DHI-NVR5464,
        `.../07.02.40-07.02.40%5BR%5D%5B0@0%5D%5B0%5D.jpg` answered 200 with the
        JPEG, 0.7 MB in 0.13 s. More than CLIP_STILL_MAX_BYTES is no picture
        and raises ResponseTooLarge. The size announced is not believed: see
        `_read_still`, which also says why this may return part of a picture.
        """
        return await self.get_bytes(
            "/cgi-bin/RPC_Loadfile{0}".format(quote(file_path, safe="/@")),
            max_bytes=CLIP_STILL_MAX_BYTES,
        )

    async def async_vto_call(self, room: str) -> dict:
        """Ring a room from this VTO, over RPC2, in a session of its own.

        There is no CGI route to try first: CallManager.cgi?action=startCall and
        IntervideoManager.cgi both answer 501 on a DHI-VTO2211G-WP-S2 on
        4.810.0000000.0.R, while RPC2 rings the room.

        A private client and a logout afterwards, for the reason
        _async_open_door_rpc2 gives. Logging out does not end the call: measured
        on that VTO, the room kept ringing after global.logout, so this returns as
        soon as the call has started rather than holding a session open for it.
        """
        number = vto_call_number(room)
        session = self._rpc2_session()
        rpc2 = DahuaRpc2Client(
            self._username,
            self._password,
            self._address,
            self._port,
            self._rtsp_port,
            session,
            self._use_https,
        )
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                return await rpc2.async_vto_call(number)
        finally:
            try:
                async with asyncio.timeout(5):
                    await rpc2.logout()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug("RPC2 logout failed after beginCall", exc_info=True)

    async def enable_motion_detection(self, channel: int, enabled: bool) -> dict:
        """Toggle motion detection, over CGI, falling back to RPC2 if it is absent.

        On a device with no /cgi-bin/ at all this raised a 404 out of the switch, so
        the toggle did nothing -- and the state the switch showed came from a read
        that had failed the same way, so it sat at off while the camera had
        detection enabled the whole time. Measured on an SL300, whose
        MotionDetect[0].Enable was true throughout.
        """
        try:
            return await self._enable_motion_detection_cgi(channel, enabled)
        except aiohttp.ClientResponseError as cgi_error:
            if cgi_error.status not in self.CONFIG_CGI_ABSENT:
                raise
            _LOGGER.debug(
                "configManager.cgi answered %s on %s; setting MotionDetect over RPC2",
                cgi_error.status,
                self._address,
            )
            return await self._rpc2_set_config_value(
                "MotionDetect", channel, "Enable", bool(enabled)
            )

    async def _enable_motion_detection_cgi(self, channel: int, enabled: bool) -> dict:
        """The CGI route: the two-key form first, then `Enable` on its own.

        **A refusal arrives two ways, and for a while this only heard one.**
        The fallback below was written when a declined write came back as a
        body that was simply not `OK`. Writes now go through `get()` with
        `reject_declined`, so a 200 carrying `Error` raises `DahuaWriteDeclined`
        instead, and the first `await` left the function before the second form
        could be tried. The fallback was dead for exactly the devices it was
        added for.

        Reported on #1115 against a VTO4202F-P-S2 on 4.600, with the two calls
        made by hand:

            setConfig&MotionDetect[0].Enable=false&MotionDetect[0].DetectVersion=V3.0
              -> Error
            setConfig&MotionDetect[0].Enable=false
              -> OK, and getConfig shows it took

        and `getConfig&name=MotionDetect` on that firmware carries no
        `DetectVersion` key at all. So every toggle of the Motion Detection
        switch raised, and the switch could not be turned off.

        Both shapes fall through now. The second form is still the one that
        answers for the caller, so a device that declines both reports the
        second refusal rather than swallowing either.
        """
        url = f"/cgi-bin/configManager.cgi?action=setConfig&MotionDetect[{channel}].Enable={str(enabled).lower()}&MotionDetect[{channel}].DetectVersion=V3.0"
        try:
            response = await self.get(url)
        except DahuaWriteDeclined:
            _LOGGER.debug(
                "%s declined MotionDetect with DetectVersion; asking with Enable "
                "alone",
                self._address,
            )
        else:
            if "OK" in response:
                return response

        # Some older cameras do not support the above API, so try this one
        url = f"/cgi-bin/configManager.cgi?action=setConfig&MotionDetect[{channel}].Enable={str(enabled).lower()}"
        return await self.get(url)

    async def stream_events(self, on_receive, events: list, channel: int):
        """
        enable_motion_detection will either enable or disable motion detection on the camera depending on the supplied value

        All: Use the literal word "All" to get back all events.. or pick and choose from the ones below
        VideoMotion: motion detection event
        VideoMotionInfo: fires when there's motion. Not really sure what it is for
        NewFile:
        SmartMotionHuman: human smart motion detection
        SmartMotionVehicle：Vehicle smart motion detection
        IntelliFrame: I don't know what this is
        VideoLoss: video loss detection event
        VideoBlind: video blind detection event.
        AlarmLocal: alarm detection event.
        CrossLineDetection: tripwire event
        CrossRegionDetection: intrusion event
        LeftDetection: abandoned object detection
        TakenAwayDetection: missing object detection
        VideoAbnormalDetection: scene change event
        FaceDetection: face detect event
        HumanTrait: human attributes/appearance metadata event
        AudioMutation: intensity change
        AudioAnomaly: input abnormal
        VideoUnFocus: defocus detect event
        WanderDetection: loitering detection event
        RioterDetection: People Gathering event
        ParkingDetection: parking detection event
        MoveDetection: fast moving event
        StorageNotExist: storage not exist event.
        StorageFailure: storage failure event.
        StorageLowSpace: storage low space event.
        AlarmOutput: alarm output event.
        InterVideoAccess: access to the device's own interface, web logins and
            logouts among them. The specific action is in Data.Type, for example
            {"Type": "WebAllLogout"}. Arrives as a Pulse. Reported in #240.
        NTPAdjustTime: NTP time updates?
        TimeChange: Some event for time changes, related to NTPAdjustTime
        MDResult: motion detection data reporting event. The motion detect window contains 18 rows and 22 columns. The event info contains motion detect data with mask of every row.
        HeatImagingTemper: temperature alarm event
        CrowdDetection: crowd density overrun event
        FireWarning: fire warning event
        FireWarningInfo: fire warning specific data info

        In the example, you can see most event info is like "Code=eventcode; action=Start;
        index=0", but for some specific events, they will contain an another parameter named
        "data", the event info is like "Code=eventcode; action=Start; index=0; data=datainfo",
        the datainfo's fomat is JSON(JavaScript Object Notation). The detail information about
        the specific events and datainfo are listed in the appendix below this table.

        Heartbeat: integer, range is [1,60],unit is second.If the URL contains this parameter,
        and the value is 5, it means every 5 seconds the device should send the heartbeat
        message to the client,the heartbeat message are "Heartbeat".
        Note: Heartbeat message must be sent before heartbeat timeout
        """
        # Use codes=[All] for all codes
        if "All" in events:
            codes = "All"
        else:
            codes = ",".join(events)
        url = f"{self._base}/cgi-bin/eventManager.cgi?action=attach&codes=[{codes}]&heartbeat={EVENT_STREAM_HEARTBEAT_SECONDS}"
        if self._username is None or self._password is None:
            # Returning quietly here spun a silent sixty second retry loop that
            # never did anything and never said so.
            raise EventStreamClosed(
                "Cannot subscribe to events on %s without credentials" % self._address
            )

        response = None

        try:
            # A long poll must not inherit the session's default total
            # timeout, which tears a healthy stream down every 5 minutes.
            # Bound it on read instead, so a socket that stops delivering
            # is detected but one that keeps heartbeating is left alone.
            timeout = aiohttp.ClientTimeout(
                total=None, sock_read=EVENT_STREAM_READ_TIMEOUT_SECONDS
            )
            auth = self._digest_auth()
            # Both refusals this can meet are caught in one place, because the
            # unreadable one arrives from the request itself rather than from
            # `raise_for_status` (#1176, and the same note as on `get()` below).
            # Catching only around the status check, as this did, left the
            # fallback unreachable for that camera: a subscription it could
            # never read backed off for ever, on a device whose RPC2 works.
            try:
                self._note_request(url)
                response = await auth.request("GET", url, timeout=timeout)
                response.raise_for_status()
            except aiohttp.ClientResponseError as cgi_error:
                unreadable = refusal_is_mangled_framing(cgi_error)
                if cgi_error.status not in self.EVENT_CGI_ABSENT and not unreadable:
                    raise
                # No usable CGI event path on this device. Poll RPC2 instead,
                # which is the only transport it has left. Closing the response
                # here and returning through the finally below would skip the
                # poller, so it is closed explicitly and the poll runs in its
                # place. There is nothing to close when the refusal came from
                # the request: no response survived it.
                if response is not None:
                    response.close()
                    response = None
                if unreadable:
                    _HOST_CGI_UNREADABLE.add(self._device)
                    _LOGGER.info(
                        "The event subscription on %s came back as bytes no HTTP "
                        "parser will read, which is the whole of this device's CGI "
                        "(#1176); subscribing over RPC2 instead. Its config reads "
                        "and writes take the same route, so this is one fault "
                        "rather than three",
                        self._address,
                    )
                else:
                    _LOGGER.info(
                        "eventManager.cgi answered %s on %s, so this device has no CGI "
                        "event stream; subscribing over RPC2 instead. The same absent CGI "
                        "makes the identity and capability probes fall back, so this device "
                        "will report as Generic RTSP on firmware 1.0 and its CGI-only "
                        "entities will be missing -- see identity_fallbacks in its "
                        "diagnostics rather than reading that as a second fault",
                        cgi_error.status,
                        self._address,
                    )
                await self._stream_events_rpc2(on_receive, events, channel)
                return

            # Buffer chunks until boundary delimiters so large event payloads (e.g. ANPR JSON)
            # are never split across TCP chunk boundaries.
            boundary = b"--myboundary"
            content_type = response.headers.get("Content-Type", "")
            # Whether the device *said* this is multipart, which is a better
            # question than whether any one chunk happens to contain the
            # delimiter. See the loop below.
            declared_multipart = "boundary=" in content_type
            if "boundary=" in content_type:
                b_val = (
                    content_type.split("boundary=")[1]
                    .split(";")[0]
                    .strip()
                    .strip("\"'")
                )
                if b_val:
                    boundary = b"--" + b_val.encode()

            buffer = b""
            async for data, _ in response.content.iter_chunks():
                # Buffer multipart parts across TCP chunks. Content-Length lets
                # us deliver a complete part immediately instead of waiting for
                # the next boundary (or the next five-second heartbeat).
                # A declared multipart stream always goes through the
                # buffer. Asking whether this chunk or the buffer contains
                # the delimiter loses a boundary split across two TCP
                # chunks (#995): neither half contains it, so both were
                # handed straight to the handler and the part they belonged
                # to was never assembled. A stream that declares no
                # boundary keeps the old test, because for those the raw
                # dispatch is the only path and buffering would deliver
                # nothing at all.
                if declared_multipart or boundary in data or boundary in buffer:
                    buffer += data
                    while True:
                        complete_part, buffer = _pop_complete_multipart_part(
                            buffer, boundary
                        )
                        if complete_part is None:
                            if boundary not in buffer and len(buffer) > 131072:
                                buffer = buffer[-4096:]
                            break
                        on_receive(complete_part, channel)
                else:
                    on_receive(data, channel)

            if (
                buffer
                and buffer.startswith(boundary)
                and len(buffer.strip()) > len(boundary)
            ):
                on_receive(buffer, channel)
        finally:
            if response is not None:
                response.close()

        # Falling out of the loop means the device closed the stream on us.
        # It raises no exception, so without this the caller cannot tell a
        # refused subscription from a healthy one.
        raise EventStreamClosed(
            "Event stream to %s closed by the device" % self._address
        )

    @staticmethod
    def _emit_rpc2_event(
        on_receive, code: str, action: str, index: int, channel: int
    ) -> None:
        """Hand the CGI stream's own wire format to the CGI stream's own consumer.

        parse_event reads exactly this, and on_receive then filters on index and
        dispatches, so the sensors and the dahua_event_received bus event are
        reached by the identical path either transport is used. Keeping the format
        rather than calling deeper in is what stops this becoming a second,
        diverging event pipeline.
        """
        on_receive(
            f"Code={code};action={action};index={index}\r\n".encode(),
            channel,
        )

    async def _stream_events_rpc2(self, on_receive, events: list, channel: int):
        """Deliver events by polling RPC2, for devices that serve no CGI at all.

        Some firmware answers 404 to every /cgi-bin/ path. An SL300 was measured
        answering 404 to eventManager.cgi, magicBox.cgi and configManager.cgi
        alike, serving no web UI, and with DHIP closed -- so the multipart event
        stream this integration normally attaches to does not exist on it, and its
        binary sensors could never move no matter what the app showed.

        RPC2 does accept eventManager.attach, which returns a SID, but it offers
        nothing to read that subscription with: getNextEvent, getEvents,
        getCurrentEvents and getAlarmState all answer InterfaceNotFound
        (268632064). What does exist is eventManager.getEventIndexes, which
        reports the channels currently in a given alarm state -- {"indexes": [0]}
        while active and {} when not. So the state is polled and its edges are
        synthesised into event payloads, which is why nothing downstream changes.

        getEventIndexes takes ONE code as a string. A list is refused, and "All"
        answers {} even while a specific code reports active -- measured on the
        SL300 with seven consecutive samples where SmartMotionHuman was active and
        "All" was empty at the same instant -- so every code must be asked for
        separately, and that is what bounds the poll rate.
        """
        codes = [code for code in events if code and code != "All"]
        if not codes:
            # "All" cannot be polled, so expand it rather than watch nothing.
            codes = [code for code in ALL_EVENTS if code != "All"]

        cycle = max(
            RPC2_EVENT_POLL_SECONDS,
            len(codes) / RPC2_EVENT_MAX_REQUESTS_PER_SECOND,
        )
        if cycle > RPC2_EVENT_SLOW_CYCLE_SECONDS:
            _LOGGER.warning(
                "%s has no usable CGI event stream, so %d event types are polled over "
                "RPC2 "
                "one at a time, giving a %.0fs cycle -- %.1f requests a second. An "
                "event shorter than that cycle can be missed; select fewer event "
                "types to poll them faster",
                self._address,
                len(codes),
                cycle,
                len(codes) / cycle,
            )
        else:
            _LOGGER.debug(
                "Polling %d event types over RPC2 on %s every %.0fs -- %.1f requests "
                "a second, easing to %.1f after %ds with nothing active",
                len(codes),
                self._address,
                cycle,
                len(codes) / cycle,
                len(codes) / max(cycle, RPC2_EVENT_IDLE_POLL_SECONDS),
                RPC2_EVENT_IDLE_AFTER_SECONDS,
            )

        # Published for diagnostics, because the two log lines above are the only
        # record that this transport is in use at all and a log line is not what a
        # reporter pastes. Written before the loop so the description exists even if
        # the first cycle never completes.
        described = _HOST_RPC2_EVENT_POLL.setdefault(self._address, {})
        described.update(
            {
                "code_count": len(codes),
                "cycle_seconds": round(cycle, 1),
                "idle_after_seconds": RPC2_EVENT_IDLE_AFTER_SECONDS,
                "eased_cycle_seconds": max(cycle, RPC2_EVENT_IDLE_POLL_SECONDS),
            }
        )

        # Inherited, not fresh: a Start whose Stop was lost to a transport
        # failure or the scheduled recycle is still owed one, and the first
        # inactive snapshot below is what pays it.
        active: set[tuple[str, int]] = _HOST_RPC2_EVENT_STATE.setdefault(
            self._address, set()
        )

        # A code that is no longer polled can never be observed inactive again,
        # so anything left active under one would stay on forever.
        for code, index in sorted({(c, i) for c, i in active if c not in codes}):
            active.discard((code, index))
            self._emit_rpc2_event(on_receive, code, "Stop", index, channel)
            _LOGGER.debug(
                "%s is no longer polled for %s; clearing its stale active state",
                self._address,
                code,
            )

        attached_to = None
        # How many cycles in a row each code has been refused. Consecutive, so a
        # successful read clears it: a code refused once an hour is a device under
        # load, not a device that does not know it.
        #
        # Local, so it lives for this stream lifetime, which is the same scope the
        # `codes` list above has: a recycle rebuilds the selection and a code
        # dropped in the last lifetime is asked for again in this one. That was
        # already true before there was a count. The lifetime is
        # EVENT_STREAM_MAX_LIFETIME_SECONDS (an hour) against a cycle of a couple
        # of seconds, so a device that refuses a code every time still reaches the
        # limit within the first few seconds of each lifetime. `active` is the one
        # thing here that is deliberately inherited across a recycle, because an
        # unpaid Stop is owed whoever takes over; a refusal count is not owed to
        # anyone.
        refusals: dict[str, int] = {}
        # When the device last had anything active, or None while it does. Only
        # a run of quiet cycles eases the rate off; one Start restores it.
        idle_since = None if active else time.monotonic()

        while True:
            holder = await self._shared_rpc2()
            login_task = getattr(holder, "task", None)
            try:
                if attached_to is not login_task:
                    # The subscription belongs to the login, so a new login needs
                    # a new attach. Without this a recovered session polls a SID
                    # the device has already forgotten.
                    # "All" here and one code per poll below is not a
                    # contradiction: the attach is what makes the device willing
                    # to report at all, and getEventIndexes is only how the
                    # result is read back -- it takes a single code, and "All"
                    # answers empty even while a specific code is active.
                    await holder.client.request(
                        "eventManager.attach", {"codes": ["All"]}
                    )
                    attached_to = login_task

                started = time.monotonic()
                answered = 0
                for code in list(codes):
                    try:
                        response = await holder.client.request(
                            "eventManager.getEventIndexes", {"code": code}
                        )
                    except Rpc2MethodRefused as refused:
                        if rpc2_refusal_is_a_stale_login(refused):
                            raise
                        refusals[code] = refusals.get(code, 0) + 1
                        if refusals[code] < RPC2_EVENT_REFUSALS_BEFORE_DROPPING:
                            # Not yet. A refusal is not necessarily "I do not know
                            # this code": a recorder with every channel competing
                            # for it refuses plenty of things it will serve on the
                            # next cycle, and dropping the code on the first one
                            # lost that event type until Home Assistant restarted.
                            _LOGGER.debug(
                                "%s refused %s (%s); %d of %d before it is dropped",
                                self._address,
                                code,
                                refused,
                                refusals[code],
                                RPC2_EVENT_REFUSALS_BEFORE_DROPPING,
                            )
                            continue
                        # Refused every cycle: this device does not know this code.
                        # Asking again for the life of the entry buys nothing.
                        codes.remove(code)
                        # Dropping it means it can never be observed inactive
                        # again, so release anything it is still holding on the
                        # way out or that Start is owed a Stop forever.
                        for index in sorted({i for c, i in active if c == code}):
                            active.discard((code, index))
                            self._emit_rpc2_event(
                                on_receive, code, "Stop", index, channel
                            )
                        _LOGGER.debug(
                            "%s does not report %s over RPC2 (%s); no longer polling it",
                            self._address,
                            code,
                            refused,
                        )
                        continue

                    # Answered, so whatever it refused before was passing. Cleared
                    # here rather than left to decay, or a code refused once per
                    # hundred cycles would still reach the limit and be dropped.
                    refusals.pop(code, None)
                    answered += 1

                    indexes = set()
                    for raw in (response.get("params") or {}).get("indexes") or []:
                        try:
                            indexes.add(event_index_channel(code, int(raw)))
                        except (TypeError, ValueError):
                            continue

                    for index in sorted(indexes - {i for c, i in active if c == code}):
                        active.add((code, index))
                        self._emit_rpc2_event(on_receive, code, "Start", index, channel)
                    for index in sorted({i for c, i in active if c == code} - indexes):
                        active.discard((code, index))
                        self._emit_rpc2_event(on_receive, code, "Stop", index, channel)

                if not codes:
                    raise EventStreamClosed(
                        "%s reports none of the selected event types over RPC2"
                        % self._address
                    )

                # Something answered, so the transport is healthy even if the
                # device is quiet. Say so, or a camera with nothing happening is
                # indistinguishable from a dead stream and gets backed off.
                #
                # Guarded on something having answered, which used not to need
                # saying: a refusal dropped the code there and then, so a cycle
                # that got through the loop had by definition been answered. Now
                # that a refusal is tolerated for a few cycles, a cycle where the
                # device refused everything reaches here, and a heartbeat would
                # report the transport healthy on the strength of that.
                if answered:
                    on_receive(RPC2_EVENT_HEARTBEAT, channel)

                # Anything active means the fast cycle, immediately -- the point
                # of easing off is to be cheap while nothing is happening, not to
                # be slow once something is.
                if active:
                    idle_since = None
                elif idle_since is None:
                    idle_since = time.monotonic()

                # A completed cycle, which is the one fact that distinguishes a poller
                # that is working from one that described itself and then died. Its age
                # is what diagnostics reports.
                described["last_cycle"] = time.monotonic()
                described["eased_off"] = bool(
                    idle_since is not None
                    and time.monotonic() - idle_since >= RPC2_EVENT_IDLE_AFTER_SECONDS
                )

                wait = cycle
                if (
                    idle_since is not None
                    and time.monotonic() - idle_since >= RPC2_EVENT_IDLE_AFTER_SECONDS
                ):
                    wait = max(cycle, RPC2_EVENT_IDLE_POLL_SECONDS)

                await asyncio.sleep(max(0.0, wait - (time.monotonic() - started)))

            except Rpc2MethodRefused as refused:
                if not rpc2_refusal_is_a_stale_login(refused):
                    raise EventStreamClosed(
                        "RPC2 event poll on %s was refused: %s"
                        % (self._address, refused)
                    ) from refused
                # Expired login. Drop it so the next cycle logs in again, unless
                # another caller has already replaced it.
                _LOGGER.debug(
                    "RPC2 login on %s expired; logging in again", self._address
                )
                if holder.task is login_task:
                    holder.task = None
                    holder.client._session_id = None  # pylint: disable=protected-access
                attached_to = None
            except (TimeoutError, aiohttp.ClientError, OSError) as err:
                # Hand it back to the caller's reconnect/backoff, exactly as the
                # CGI stream does, rather than spinning here.
                raise EventStreamClosed(
                    "RPC2 event poll on %s failed: %s" % (self._address, err)
                ) from err

    @staticmethod
    async def parse_dahua_api_response(data: str) -> dict:
        """
        Dahua APIs return back text that looks like this:

        key1=value1
        key2=value2

        We'll convert that to a dictionary like {"key1":"value1", "key2":"value2"}
        """
        lines = data.splitlines()
        data_dict = {}
        for line in lines:
            parts = line.split("=", 1)
            if len(parts) == 2:
                data_dict[parts[0]] = parts[1]
            else:
                # We didn't get a key=value. We just got a key. Just stick it in the dictionary and move on
                data_dict[parts[0]] = line
        return data_dict

    @property
    def device_key(self) -> str:
        """Which device this is, as opposed to which address answers for it.

        Two devices can sit behind one address on different ports, so anything
        shared per device keys on this rather than on the address.
        """
        return self._device

    async def async_probe_snapshot(self, channel_number: int) -> None:
        """Checks the snapshot endpoint answers for a channel, without fetching the image.

        Used only to work out how this device numbers its channels, so the JPEG
        body is never needed. Reading it would pull a full-resolution image per
        entry at setup, which is the worst possible moment on a busy NVR.
        Raises the same errors async_get_snapshot would.
        """
        url = self._base + f"/cgi-bin/snapshot.cgi?channel={channel_number}"
        async with self._request_slot(), asyncio.timeout(TIMEOUT_SECONDS):
            response = None
            try:
                # Asks for a challenge first, as a still does (see get_bytes).
                auth = self._digest_auth()
                self._note_request(url)
                response = await auth.request("GET", url, preemptive=False)
                response.raise_for_status()
            finally:
                if response is not None:
                    # close() rather than read(): drops the body without transferring it
                    response.close()

    async def get_bytes(
        self, url: str, *, fresh_challenge: bool = False, max_bytes: int | None = None
    ) -> bytes:
        """Get information from the API. This will return the raw response and not process it

        `fresh_challenge` sends the request with no credentials and answers
        the 401 it gets, instead of signing it up front with the challenge
        every other request shares. Stills take it. That is how stills went
        out up to 0.9.84 and how curl sends them. The nonce count stays the
        shared one, so a device that repeats its nonce and refuses a reused
        count sees it carry on. Sharing the challenge came
        in 0.9.85, the release where a DHI-NVR2108HS-8P-S2 on 3.205 stopped
        setting up, and on 3.x its stills and setup still time out while
        curl's are answered in under a second (#1197). It costs a still one
        extra round trip.

        `max_bytes` is for a stored picture, read by `_read_still`: it raises
        ResponseTooLarge for a longer answer, and returns what came where the
        device closes before the size it announced.
        """
        # The slot is taken before the clock starts, so this timeout is the
        # device's and MAX_QUEUE_WAIT_SECONDS is the queue's.
        async with self._request_slot(), asyncio.timeout(TIMEOUT_SECONDS):
            # Past the queue. Recorded for the caller that gets cancelled
            # before this returns: waiting for a slot and waiting for the
            # device are different problems, and the two are
            # indistinguishable from outside. See REQUEST_REACHED_DEVICE.
            REQUEST_REACHED_DEVICE.set(True)
            response = None
            try:
                auth = self._digest_auth()
                self._note_request(url)
                response = await auth.request(
                    "GET", self._base + url, preemptive=not fresh_challenge
                )
                response.raise_for_status()

                if max_bytes is None:
                    return await response.read()
                return await _read_still(response, url, max_bytes)
            finally:
                if response is not None:
                    response.close()

    def _digest_auth(self) -> DigestAuth:
        """The digest exchange for one request, reporting back when it is accepted.

        Every request this client signs is built here, so a 2xx to any of them
        is recorded as the device accepting this client's credentials, and a
        401 handed back as the device refusing them. See `_CREDENTIALS_ACCEPTED`.
        """
        auth = DigestAuth(
            self._username, self._password, self._session, self._digest_state
        )
        auth.on_accepted = lambda: note_credentials_accepted(self)

        def refused():
            note_credentials_refused(self)
            request_tally.note_refused(getattr(self, "_device", None))

        auth.on_refused = refused
        return auth

    async def async_get_event_indexes_cgi(self, code: str) -> set[int]:
        """Return active channel indexes from the CGI event state endpoint.

        This deliberately uses get_bytes rather than the shared read cache:
        event state is short-lived and a five-second cached answer would delay
        both the Start and Stop edge.
        """
        data = await self.get_bytes(
            "/cgi-bin/eventManager.cgi?action=getEventIndexes&code={0}".format(
                quote(code, safe="")
            )
        )
        rows = []
        for line in data.decode("utf-8", errors="ignore").splitlines():
            match = re.fullmatch(r"channels\[(\d+)\]=(\d+)", line.strip())
            if match:
                rows.append((int(match.group(1)), int(match.group(2))))
        return event_indexes_from_rows(code, rows)

    async def async_get_event_indexes_rpc2(self, code: str) -> set[int] | None:
        """The same question over this host's one shared RPC2 login.

        A CGI request is authenticated each time it is made, so asking every two
        seconds is about 43,200 authentications a day (#1182). This is one login
        held open.

        None when the device declines with the code that means either "nothing is
        active" or "no such event". Which of the two cannot be told from here:
        the caller has to have seen this device answer.
        """

        async def ask(client):
            try:
                return await client.request(
                    "eventManager.getEventIndexes", {"code": code}
                )
            except Rpc2MethodRefused as refused:
                if refused.code != RPC2_NO_EVENTS_CODE:
                    raise
                # Returned rather than raised, so a quiet device still counts
                # as one that is accepting this login.
                return None

        async with self._request_slot(), asyncio.timeout(TIMEOUT_SECONDS):
            response = await self._rpc2_shared_call(ask)
        if response is None:
            return None
        indexes = (response.get("params") or {}).get("indexes") or []
        return event_indexes_from_rows(
            code, [(position, int(index)) for position, index in enumerate(indexes)]
        )

    @asynccontextmanager
    async def _request_slot(self):
        """Wait for this host's turn, on a clock of its own.

        Always used as `async with self._request_slot(), asyncio.timeout(...)`
        and never the other way round. That order is the whole point:
        TIMEOUT_SECONDS then measures the device, and MAX_QUEUE_WAIT_SECONDS
        measures the queue this integration put in front of it (#1043).

        The slot is entered through the async context manager protocol rather
        than acquire/release so that a test may substitute anything that spells
        it, which several already do.
        """
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(MAX_QUEUE_WAIT_SECONDS):
                await stack.enter_async_context(self._host_limit)
            yield

    @asynccontextmanager
    async def _move_slot(self):
        """Wait for this host's move lane, beside the queue. See `_PTZ_MOVE`.

        The same shape as `_request_slot`, with the same ceiling on the wait,
        so it is used the same way round. Looked up by address when it is
        wanted rather than kept on the client, because the lane belongs to the
        address and a client built without its constructor has no copy.
        """
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(MAX_QUEUE_WAIT_SECONDS):
                await stack.enter_async_context(_host_move_limiter(self._address))
            yield

    async def get(self, url: str, verify_ok=False) -> dict:
        """Get information from the API, sharing the read across this device.

        Two entries for one NVR asking the same question at the same moment get
        one round trip between them, and a repeat inside the TTL gets none.
        Shared per device, not per address: two boxes behind one IP on different
        ports are not each other, and answering one with the other's reply is
        how their identities got swapped (#664).
        """
        if not _is_read(url):
            # Every write passes through here, so this is the one place that
            # can say what was sent. Most write methods logged nothing at all,
            # and a few logged their own URL, so "I clicked the entity and the
            # debug log shows no request" was indistinguishable from "the
            # request was never made" -- which is exactly the question #647
            # needed answered about the infrared control.
            _LOGGER.debug("Writing to %s: %s", self._address, url)
            clear_host_cache(self._device)
            return await self._request(url, verify_ok, reject_declined=True)

        # Reads only, and before the cache is touched. A read registered here
        # by a client that is closing would be waited on by every other entry
        # on this device, so it fails theirs too, not just its own.
        self._refuse_if_closing()

        # Credentials are part of the key: entries for one device may be
        # configured with different users, and a successful read is not
        # otherwise scoped to who made it.
        key = (self._device, self._username, url)
        now = time.monotonic()
        entry = _HOST_CACHE.get(key)
        if entry is None or not entry.is_usable(now):
            # Registering before the request starts is what makes this work:
            # the per-host limiter queues callers inside _request, so by the
            # time the first one has a slot the rest are already sharing it.
            entry = _SharedRead(
                asyncio.ensure_future(self._request(url, verify_ok)), self._session
            )
            _HOST_CACHE[key] = entry

        # Shielded so that one entry's cancelled refresh -- a reload, a
        # timeout -- does not take the read away from the others.
        result = await asyncio.shield(entry.task)

        # A read is only published once it lands. A failure leaves the expiry
        # unset, so is_usable rejects it and the next poll asks the device
        # again rather than being told no for the rest of the TTL. And a write
        # that dropped this entry while it was in flight has already replaced
        # it, so it settles for whoever is waiting without going back in.
        if _HOST_CACHE.get(key) is entry and entry.expires_at is None:
            entry.expires_at = time.monotonic() + _cache_lifetime(url)

        return dict(result)

    def _no_dhip_equivalent(self, url: str, why: str) -> aiohttp.ClientResponseError:
        """A 404 that can be printed, for a read this transport cannot serve.

        `request_info` is built rather than left as None. aiohttp's own
        `__str__` reads `self.request_info.real_url`, so a None there turns
        every attempt to log or format this error into

            AttributeError: 'NoneType' object has no attribute 'real_url'

        which is raised from the logging call, nowhere near the read, and hides
        the status the caller was being told about. Measured against the
        monitor: the first probe to print one of these died on it rather than
        on the refusal it was reporting.
        """
        full = URL("{0}{1}".format(getattr(self, "_base", ""), url))
        return aiohttp.ClientResponseError(
            aiohttp.RequestInfo(full, "GET", CIMultiDict(), full),
            (),
            status=404,
            message=why,
        )

    async def _request_over_dhip(self, url: str, allow_rpc2: bool) -> dict:
        """Serve a read for a device whose only transport is DHIP (#949).

        Two outcomes, and nothing in between, because there is no second
        transport to fall back to:

        * a `configManager.cgi?action=getConfig&name=X` read is the same
          question as `configManager.getConfig {"name": "X"}`, so it goes over
          the socket and comes back in the same flat shape every caller
          already expects;
        * anything else -- a snapshot, an event attach, a capability probe --
          has no DHIP equivalent that has been measured, and the device has no
          web server to ask. Reported as a 404.

        The 404 is the point. `CAPABILITY_REFUSED` is `(400, 404, 501)` and
        `refusals.py` and the coordinator's probes are already built to hear it
        and gate the entity off. Raising something new here would mean teaching
        every one of those callers about a transport, to say a thing they can
        already be told.
        """
        if not allow_rpc2:
            # The one caller that pins itself to CGI is the per-rule IVS read,
            # which needs the array indexes only that table has. On this
            # device there is no such table to pin to.
            raise self._no_dhip_equivalent(
                url,
                f"{self._address} has no CGI; this read cannot be served over DHIP",
            )
        match = _CONFIG_READ.search(url)
        if match is None:
            raise self._no_dhip_equivalent(
                url,
                f"{self._address} serves no HTTP, and {url} has no DHIP equivalent",
            )
        table = match.group(1)
        try:
            async with self._request_slot(), asyncio.timeout(TIMEOUT_SECONDS):
                return await self._rpc2_get_config(table)
        except Rpc2MethodRefused as refused:
            if rpc2_refusal_is_a_stale_login(refused):
                # Not this table's verdict. `_rpc2_get_config` has already
                # logged in again once; letting this through keeps the
                # existing retry rather than recording a capability that is
                # really a session.
                raise
            # The device answered and declined the table, which over HTTP would
            # be a CGI 404 and is handled everywhere as one. Over DHIP it
            # arrives as Rpc2MethodRefused, which no caller of `get` expects:
            # `async_get_config` swallows a ClientResponseError and returns {},
            # the capability probes judge on CAPABILITY_REFUSED, and the poll's
            # fan-out has no `return_exceptions`. Measured on a VTH5221D, where
            # MotionDetect, DisableLinkage and DisableEventNotify are all
            # refused this way: left as it was, the first refresh raised out of
            # the gather and the entry never finished setting up (#949, and
            # #1006 for the shape).
            _LOGGER.debug(
                "%s does not serve %s, reporting it the way an absent CGI table is",
                self._address,
                table,
                exc_info=True,
            )
            raise self._no_dhip_equivalent(
                url,
                f"{self._address} does not serve the {table} table",
            ) from refused

    def _inside_request_budget(self, budget):
        """A deadline a margin inside the request's own, for a fallback.

        `budget` is the `asyncio.timeout` the whole request runs in. Giving a
        fallback a deadline a little inside that one is what makes the handlers
        around it reachable at all: when the OUTER deadline is the one to
        expire, the task is cancelled, `CancelledError` is not an `Exception`,
        and a slow RPC2 call reached the caller as a `TimeoutError` that
        `async_get_config` does not catch and the poll's `gather` does not
        tolerate. There is a test that patches `TIMEOUT_SECONDS` down and sleeps
        through it, because the first version of this was reasoned about rather
        than measured and was wrong.

        The deadline is absolute, so one of these wrapping a whole fallback and
        one around each of its calls cut off at the same moment. It wraps the
        whole sequence because what reopens the hole is a call left OUTSIDE the
        wrapper, and the write fallback makes three of them: a read, a write and
        a read back.

        A budget with no deadline -- `asyncio.timeout(None)` -- is left alone:
        there is nothing to stay inside. A deadline already past fires at once
        and the caller reports the refusal it was holding, which is the right
        answer when there was never time to ask.
        """
        deadline = budget.when()
        if deadline is None:
            return nullcontext()
        return asyncio.timeout_at(deadline - RPC2_FALLBACK_MARGIN_SECONDS)

    async def _rpc2_fallback_read(self, name: str, budget) -> dict:
        """A fallback config read, bounded inside the request's own deadline."""
        async with self._inside_request_budget(budget):
            return await self._rpc2_get_config(name)

    async def _rpc2_fallback_write(self, fields, budget, cgi_error) -> dict:
        """Make a config write land whose CGI answer could not be read, or say so.

        The camera in #1176 answers every authenticated CGI call with a complete
        200 and then a whole second HTTP response, so a write's answer is
        unreadable in exactly the way a read's is. The difference is that a read
        that cannot be read has told us nothing, while a write that cannot be
        read may already have been carried out: the junk arrives *after* a
        correct response, so the request reached the device and was answered.

        Hence the order here, which is the whole design:

        0. this device's config-write lock is already held, by the CGI write
           in `_request` that fell in here, and is held to the end. Every step
           below reads a table and puts it back, so two of these at once on one
           device lose one of the two writes: both read the table, the second
           sends a copy taken before the first wrote, and each reads back the
           field it asked for and is satisfied. @rroller measured it on the
           first version of this with `MotionDetect[0].Enable` and
           `Sensitivity` written together -- both callers were told OK and
           motion detection ended up off. The untouched-field check in step 4
           cannot see it, because it compares the table against the snapshot
           this caller read, which is the stale one.

           It is taken there rather than here because the second version of
           that measurement is a CGI write whose answer IS readable: it never
           reaches this method, so a lock taken here could not cover it, and it
           reverted the same way. `_request` has the ordering rules, and
           nothing this method does inside needs a request slot of its own --
           `_rpc2_shared_call` takes none.

        1. read the tables the write addresses, over RPC2;
        2. if every field already holds what was asked, the CGI write landed.
           Say so and send nothing. That costs one read and is the only outcome
           with no write at all and nothing to get right;
        3. otherwise change the field in the table that was just read and send
           **the whole table back**;
        4. read the tables back and prove it: every field asked for has to hold
           what was asked, and nothing else in the table may have changed.

        **Step 3 is a whole table on purpose, which is the opposite of the rule
        everywhere else here, and @rroller's review of the first version is
        why.** AGENTS.md says a write addresses one field, because a recorder
        refuses a whole-table `setConfig` for size. But a one-field `setConfig`
        edits the table in place on a DHI-NVR5464 and a VTO2000A and *replaces*
        it on a VTH5221D, answering `result: true` either way -- and which it
        does cannot be discovered without doing it. The first version wrote one
        field and reported a refusal once the readback showed the damage, which
        protects the second write and not the first, and these writes are not
        reversible. Recovering from the copy was the other option and it is
        weaker: the restore is itself a write to a device that has just behaved
        unexpectedly, so the guarantee would rest on it working.

        Sending the table that was just read cannot lose a setting under either
        semantics: a device that edits gets every value back unchanged, and a
        device that replaces gets the whole table, which is the shape that
        firmware handles correctly -- `async_set_video_talk_phone_field` says
        the same thing about the same hardware. What it costs is the size
        refusal on a device with large tables, and that failure loses nothing:
        the device declines, the table is untouched and the caller hears the
        refusal it hears today.

        Step 4 still stands, because a write can be accepted and ignored, and
        the latch in `_HOST_RPC2_WRITES_UNSAFE` still stands for a device that
        loses keys even to this.

        Anything this cannot promise raises the original `cgi_error`, so the
        floor is exactly the behaviour before this fallback existed: an entity
        reporting that the device would not do it. Nothing here can make a
        refused write look like a successful one.
        """
        wanted = dict(fields)
        names = list(dict.fromkeys(_config_table_of(address) for address in wanted))
        async with self._inside_request_budget(budget):
            before, held, raw = await self._rpc2_config_tables(names)
            if all(
                _same_setting(before.get("table." + address), value)
                for address, value in wanted.items()
            ):
                # Worth an INFO: this is the answer to "does the camera apply a
                # write whose answer it then mangles", and it is a question
                # nobody can answer from this end.
                _LOGGER.info(
                    "The CGI write to %s could not be read but did land: %s already "
                    "holds what was asked, so nothing was sent over RPC2 (#1176)",
                    self._address,
                    ", ".join(wanted),
                )
                return await self._write_succeeded()
            values = {}
            for address, value in wanted.items():
                current = held.get("table." + address)
                if current is None:
                    # The table has no such field, and this is the one place
                    # that does NOT report the transport refusal. A CGI
                    # `setConfig` naming a field the device does not have
                    # answers 200 and the word `Error` -- measured, and what
                    # `write_was_declined` is for -- so the device has declined
                    # this write in words we could not read, which is exactly
                    # what DahuaWriteDeclined says. Saying it is what lets the
                    # callers that already try a second shape try it: the
                    # motion detection switch sends `Enable` with
                    # `DetectVersion` and then `Enable` on its own, and on this
                    # camera the second one is the one that can land.
                    raise DahuaWriteDeclined(
                        "%s has no %s to write to" % (self._address, address)
                    ) from None
                values[address] = _as_rpc2_value(current, value)
            # Changed in the copy that was just read, so what goes back is that
            # table with this one field different. Nothing is claimed from what
            # the write answers: a VTH answers `result: true` to a write that
            # replaced the table it was aimed at. The read back below judges.
            for address, value in values.items():
                _assign_rpc2_field(raw[_config_table_of(address)], address, value)
            await self._rpc2_set_config_tables(raw)
            after, _, _ = await self._rpc2_config_tables(names)
            untouched = [key for key in before if key[len("table.") :] not in wanted]
            lost = sorted(key for key in untouched if key not in after)
            altered = sorted(
                key for key in untouched if key in after and after[key] != before[key]
            )
            # A field the device is measured to set along with the one written is
            # the device applying the write to both, not damage from it (#1176).
            # `_mirrors_a_written_field` has the four conditions and why each is
            # there. Everything else that moved still refuses.
            mirrored = [
                key
                for key in altered
                if _mirrors_a_written_field(
                    key[len("table.") :], after[key], wanted, before[key]
                )
            ]
            unexplained = [key for key in altered if key not in mirrored]
            if lost or unexplained:
                if lost:
                    # The whole table went back, so a setting that is now gone
                    # is one the device dropped from what it was sent. Nothing
                    # here can prevent that, and it will do it again, so this
                    # host takes no further write over RPC2.
                    _HOST_RPC2_WRITES_UNSAFE.add(self._device)
                # Keys, never values: these tables carry things like the
                # device's cloud credentials and its server list.
                _LOGGER.warning(
                    "Writing %s over RPC2 on %s left %d setting(s) of %s missing and "
                    "%d changed that nothing asked for (%s%s), so the write is being "
                    "reported as refused%s",
                    ", ".join(values),
                    self._address,
                    len(lost),
                    ", ".join(names),
                    len(altered),
                    ", ".join((lost + altered)[:10]),
                    ", and more" if len(lost) + len(altered) > 10 else "",
                    (
                        ". No further write will take that route on this host"
                        if lost
                        else ""
                    ),
                )
                raise cgi_error from None
            unlanded = [
                address
                for address, value in wanted.items()
                if not _same_setting(after.get("table." + address), value)
            ]
            if unlanded:
                # The device took the call and did not make the change: #647's
                # shape, and the reason this reads back at all rather than
                # trusting `result: true`.
                _LOGGER.debug(
                    "%s accepted the RPC2 write of %s and did not make it; "
                    "reporting the unreadable CGI answer",
                    self._address,
                    ", ".join(unlanded),
                )
                raise cgi_error from None
            _LOGGER.info(
                "The CGI write to %s could not be read, so %s was written over RPC2 "
                "and read back (#1176)%s",
                self._address,
                ", ".join(values),
                (
                    "; the device also set %s to the same value, which it couples "
                    "to the field written" % ", ".join(mirrored)
                    if mirrored
                    else ""
                ),
            )
            return await self._write_succeeded()

    async def _write_succeeded(self) -> dict:
        """What the CGI path returns for a write the device answered `OK`.

        Through the real parser rather than written out, so a fallback and a
        CGI write cannot come to mean different things to a caller. It matters:
        `_enable_motion_detection_cgi` reads `"OK" in response` to decide
        whether to try its second shape, and an RPC2 write answering `{}` sent
        the second one for no reason.
        """
        return await self.parse_dahua_api_response(CGI_WRITE_OK_BODY)

    async def _rpc2_config_tables(self, names) -> tuple:
        """Read whole config tables over RPC2: flat text, flat types, and raw.

        All three from the one answer, so the table a write puts back, the types
        it is sent with and the text it is checked against cannot be read from
        three different states of the device.
        """
        text = {}
        typed = {}
        raw = {}
        for name in names:
            table = await self._rpc2_get_config(name, as_table=True)
            raw[name] = table
            text.update(flatten_rpc2_config(name, table))
            typed.update(flatten_rpc2_config(name, table, stringify=False))
        return text, typed, raw

    async def _rpc2_set_config_tables(self, tables: dict) -> dict:
        """Put whole config tables back, in one call, as `_rpc2_fallback_write` read them.

        One `system.multicall`, so a write naming fields of two tables is one
        request rather than two the device could accept half of.

        Clears this device's shared reads, as every other write path does: the
        answers cached under the CGI URLs were read before this changed them,
        and a switch that refreshes into one of those snaps back to its old
        state for the rest of the TTL.
        """

        async def write(client):
            return await client.set_configs(list(tables.items()))

        clear_host_cache(self._device)
        return await self._rpc2_shared_call(write)

    async def _request(
        self, url: str, verify_ok=False, allow_rpc2=True, reject_declined=False
    ) -> dict:
        """Make the request. One caller per shared read reaches here."""
        # Reads reach here from `get` and from a few callers of their own, and
        # a write is left to fail as an ordinary error: somebody pressed
        # something, and a cancellation nobody asked for is the wrong answer
        # to give them.
        if not reject_declined:
            self._refuse_if_closing()

        # Per-rule camera writes use CGI array indexes. Resolve and poll that
        # same CGI table even when other config reads prefer RPC2.
        if url == "/cgi-bin/configManager.cgi?action=getConfig&name=VideoAnalyseRule":
            allow_rpc2 = False
        # A monitor with no web server (#949). There is no CGI to try first and
        # none to fall back to, so this is a route rather than a preference:
        # a config read goes over DHIP, and anything else is answered the way
        # the rest of the integration already hears "this device does not have
        # that", so capability gating and refusal learning work unchanged
        # instead of each caller growing a special case.
        if self._rpc2_over_dhip:
            return await self._request_over_dhip(url, allow_rpc2)

        # Not after close(): this client has given its share back, and taking
        # a new one would build a session nobody is left to release.
        if (
            allow_rpc2
            and (self._use_rpc2 or self._rpc2_key() in _HOST_CGI_CONFIG_ABSENT)
            and not self._rpc2_released
            and self._rpc2_key() not in _HOST_RPC2_UNAVAILABLE
            and not verify_ok
        ):
            match = _CONFIG_READ.search(url)
            if match and (self._rpc2_key(), match.group(1)) in _RPC2_TABLE_UNAVAILABLE:
                match = None  # this table only; the transport is still good
            if match:
                try:
                    async with self._request_slot(), asyncio.timeout(TIMEOUT_SECONDS):
                        return await self._rpc2_get_config(match.group(1))
                except Exception as rpc2_exception:  # pylint: disable=broad-except
                    # Either way this read falls through to CGI rather than
                    # being lost. What differs is whether the host is written
                    # off: a device that cannot serve RPC2 should not pay for
                    # the attempt on every read, but one that merely did not
                    # answer in time should not lose the transport for good.
                    if isinstance(rpc2_exception, Rpc2MethodRefused):
                        if rpc2_refusal_is_a_stale_login(rpc2_exception):
                            # An expired session is not this table's verdict.
                            # _rpc2_get_config already re-logged in once, so
                            # fall through to CGI for this read without writing
                            # the table -- or the transport -- off for good.
                            _LOGGER.debug(
                                "RPC2 session for %s was stale reading %s; using "
                                "CGI for this one",
                                self._address,
                                match.group(1),
                                exc_info=True,
                            )
                        else:
                            # The device spoke RPC2 and declined this table. Ask
                            # CGI for it from now on, and keep the transport for
                            # everything else -- writing the host off here is what
                            # put a working device back on a login per call.
                            _RPC2_TABLE_UNAVAILABLE.add(
                                (self._rpc2_key(), match.group(1))
                            )
                            _LOGGER.debug(
                                "%s does not serve %s over RPC2, using CGI for that "
                                "table; RPC2 is still in use for the rest",
                                self._address,
                                match.group(1),
                            )
                    elif not rpc2_failure_is_permanent(rpc2_exception):
                        # Falls through to the CGI path below, like any other
                        # failure here, but without writing the host off.
                        _LOGGER.debug(
                            "RPC2 read timed out for %s, using CGI for this one",
                            self._address,
                            exc_info=True,
                        )
                    else:
                        _HOST_RPC2_UNAVAILABLE.add(self._rpc2_key())
                        _LOGGER.warning(
                            "RPC2 config reads are not working for %s, using CGI instead",
                            self._address,
                            exc_info=True,
                        )
        url = self._base + url
        try:
            # One line on purpose: the parenthesised multi-context form bumps
            # the Python version black infers for this file, and black then
            # rewrites four unrelated `async with` statements elsewhere in it.
            # A move's start and stop go beside the queue, not into it.
            slot = self._move_slot() if _PTZ_MOVE.search(url) else self._request_slot()
            async with slot, asyncio.timeout(TIMEOUT_SECONDS) as budget:
                response = None
                # The device's config writes, one transaction at a time, and the
                # CGI write that starts one is inside it.
                #
                # The fallback below is a read-modify-write that puts a whole
                # table back, and it used to take this lock itself. That left
                # the write above it unprotected, which is not a smaller window
                # but a different one: a CGI write whose answer IS readable
                # never reaches the fallback, so it took no lock at all. Two
                # callers on one device then interleave as @rroller measured on
                # #1191 -- one writes `Enable` and cannot read the answer, so it
                # snapshots the table; the other writes `Sensitivity` and is
                # answered 200 OK; the first puts its older copy back. Both are
                # told OK, both verified their own field, and the second
                # setting is gone. The untouched-field check cannot see it,
                # because it compares the table against the snapshot where the
                # old value is exactly what it expects.
                #
                # Taken here, so the write and any fallback it falls into are
                # one transaction, and only for a config write: a snapshot, a
                # PTZ move or an event attach shares nothing with this.
                #
                # **Inside the request slot, and that ordering is load
                # bearing.** `_lighting_lock` has the measurement: nothing may
                # hold this lock while waiting for a slot, or two writes wedge.
                # Inside the budget as well, so a wait that outlives the inner
                # deadline raises a `TimeoutError` this method already handles,
                # rather than a `CancelledError` from the outer one that
                # nothing here catches.
                #
                # What it costs: config writes to one device no longer overlap,
                # and a write that waits past the budget is reported as a
                # timeout rather than reaching the device.
                write_lock = (
                    self._config_write_lock if _CONFIG_WRITE.search(url) else None
                )
                if write_lock is not None:
                    await write_lock.acquire()
                try:
                    auth = self._digest_auth()
                    try:
                        # Both ways this can refuse, caught in one place. The
                        # camera in #1176 answers every authenticated CGI call
                        # with a complete 200 and then a whole second HTTP
                        # response, and aiohttp rejects the exchange while it is
                        # still parsing, so that refusal arrives out of
                        # `auth.request` and never out of `raise_for_status`.
                        # Measured over loopback on aiohttp 3.14.3 across five
                        # ways those bytes can be split across reads: the three
                        # that fail all raise from the request, and
                        # `response.text()` raises in none of them. Catching
                        # only around `raise_for_status`, as this did, left the
                        # fallback below unreachable for that camera.
                        self._note_request(url)
                        response = await auth.request("GET", url)
                        response.raise_for_status()
                    except aiohttp.ClientResponseError as cgi_error:
                        # A config read whose endpoint is not there is not a failed
                        # read, it is the wrong transport. Remember the host so the
                        # next read goes straight to RPC2, and answer this one.
                        #
                        # An answer that cannot be READ is the same decision for a
                        # different reason: the endpoint is there, the credentials
                        # are right, and nothing in the reply survives the parser
                        # (#1176). Either way this device's config has to come from
                        # somewhere else, which is why both land on the one memo.
                        unreadable = refusal_is_mangled_framing(cgi_error)
                        if unreadable and _is_read(url):
                            # For `reboot()`, which has to know this before it
                            # sends anything. A read only: an unreadable answer
                            # to a write or to the reboot itself is exactly the
                            # case that set is there to keep out.
                            _HOST_CGI_UNREADABLE.add(self._device)
                        # A write is the other half of #1176, and it is a
                        # different question: a read that cannot be read has
                        # told us nothing, while a write that cannot be read
                        # may already have happened. Only the unreadable case
                        # comes here. A device whose config endpoint is simply
                        # absent has the three method-level fallbacks it has
                        # today, and changing those would change the behaviour
                        # of devices where it is measured and working.
                        write_fields = (
                            addressed_config_write(url)
                            if (
                                unreadable
                                and allow_rpc2
                                and not self._rpc2_released
                                and self._rpc2_key() not in _HOST_RPC2_UNAVAILABLE
                                and self._device not in _HOST_RPC2_WRITES_UNSAFE
                            )
                            else None
                        )
                        if write_fields and any(
                            _config_table_of(address) in RPC2_WRITE_PINNED_TO_CGI
                            for address, _value in write_fields
                        ):
                            # An index that means a different row over the other
                            # transport. See RPC2_WRITE_PINNED_TO_CGI.
                            write_fields = None
                        if write_fields:
                            try:
                                return await self._rpc2_fallback_write(
                                    write_fields, budget, cgi_error
                                )
                            except (
                                aiohttp.ClientResponseError,
                                DahuaWriteDeclined,
                            ):
                                # The refusal being reported on purpose, one
                                # the fallback's own reads met, or the device
                                # having declined a field it does not have.
                                # Turning any of those into the original would
                                # lose what the fallback found out.
                                raise
                            except Exception:  # pylint: disable=broad-except
                                # Same floor as the read fallback below, and for
                                # the same reason: whatever went wrong, the
                                # caller hears what it hears today, which is
                                # that the device refused the write.
                                _LOGGER.debug(
                                    "RPC2 could not carry the write to %s either; "
                                    "reporting the unreadable CGI answer, as before "
                                    "this fallback existed",
                                    self._address,
                                    exc_info=True,
                                )
                                raise cgi_error from None
                        if (
                            (
                                cgi_error.status not in self.CONFIG_CGI_ABSENT
                                and not unreadable
                            )
                            or verify_ok
                            or not allow_rpc2
                            or self._rpc2_key() in _HOST_RPC2_UNAVAILABLE
                        ):
                            raise
                        config_read = _CONFIG_READ.search(url)
                        if config_read is None:
                            raise
                        if (
                            self._rpc2_key(),
                            config_read.group(1),
                        ) in _RPC2_TABLE_UNAVAILABLE:
                            # Both transports have already refused this table. The gate
                            # above skips RPC2 for it, and without the same check here
                            # every later read paid for the refusal again on the way past.
                            raise
                        if self._rpc2_key() not in _HOST_CGI_CONFIG_ABSENT:
                            _HOST_CGI_CONFIG_ABSENT.add(self._rpc2_key())
                            if unreadable:
                                # Said separately because the other wording is
                                # false here, and misleadingly so: this device
                                # does serve CGI config, and a reporter reading
                                # "serves no CGI config" about a camera whose
                                # web UI plainly answers would be sent looking
                                # for the wrong fault.
                                _LOGGER.info(
                                    "configManager.cgi on %s answered in a way no HTTP "
                                    "parser accepts, so this device's config is read "
                                    "over RPC2 from now on. The endpoint is there and "
                                    "the credentials are right: this firmware appends a "
                                    "second HTTP response to every authenticated answer "
                                    "(#1176)",
                                    self._address,
                                )
                            else:
                                _LOGGER.info(
                                    "configManager.cgi answered %s on %s, so this device "
                                    "serves no CGI config; reading config over RPC2 from "
                                    "now on",
                                    cgi_error.status,
                                    self._address,
                                )
                        try:
                            return await self._rpc2_fallback_read(
                                config_read.group(1), budget
                            )
                        except Rpc2MethodRefused as rpc2_refusal:
                            # The device serves this table on neither transport. Raising
                            # the RPC2 refusal changed the exception a caller sees for an
                            # absent table from ClientResponseError to Rpc2MethodRefused,
                            # and the callers that already tolerated a 404 do not catch
                            # that -- which took an SL300's whole entry down on a read of
                            # RemoteDevice, a table only a recorder has. A fallback has to
                            # be invisible when it cannot help, so the original 404 is
                            # what comes back.
                            if not rpc2_refusal_is_a_stale_login(rpc2_refusal):
                                _RPC2_TABLE_UNAVAILABLE.add(
                                    (self._rpc2_key(), config_read.group(1))
                                )
                            _LOGGER.debug(
                                "%s serves %s over neither CGI nor RPC2 (%s); reporting "
                                "the original %s",
                                self._address,
                                config_read.group(1),
                                rpc2_refusal,
                                cgi_error.status,
                            )
                            raise cgi_error from None
                        except Exception:  # pylint: disable=broad-except
                            # The unreadable case only, and only so that routing
                            # cannot make this camera worse than it is today.
                            # Today every one of its reads is swallowed by the
                            # `ClientResponseError` guard in `async_get_config`,
                            # which hands back `{}`. An RPC2 timeout or a refused
                            # login escaping here as something that is NOT a
                            # `ClientError` would get past that guard, and the
                            # poll's gather has no `return_exceptions`, so one of
                            # those would take the whole entry to `setup_retry`.
                            # Reporting the original refusal keeps the floor at
                            # the behaviour this change is trying to improve on.
                            if not unreadable:
                                raise
                            _LOGGER.debug(
                                "RPC2 could not answer %s for %s either; reporting the "
                                "unreadable CGI answer, as before this fallback existed",
                                config_read.group(1),
                                self._address,
                                exc_info=True,
                            )
                            raise cgi_error from None
                    data = await response.text()
                    if verify_ok:
                        if data.lower().strip() != "ok":
                            raise Exception(data)
                    if reject_declined and write_was_declined(data):
                        # Set by get() for every write. A 200 carrying "Error" is
                        # the device declining, and 29 write methods were reading
                        # it as success -- see write_was_declined.
                        raise DahuaWriteDeclined(
                            "%s declined the write: %s"
                            % (self._address, " ".join(data.split())[:120])
                        )
                    return await self.parse_dahua_api_response(data)
                finally:
                    if write_lock is not None:
                        write_lock.release()
                    if response is not None:
                        response.close()
        except TimeoutError as exception:
            _LOGGER.warning("TimeoutError fetching information from %s", url)
            raise exception
        except (KeyError, TypeError) as exception:
            _LOGGER.warning("TypeError fetching information from %s", url)
            raise exception
        except (aiohttp.ClientError, socket.gaierror) as exception:
            # With the status, because that is the whole question when a reporter's
            # debug log shows one of these repeating. A 400 or a 404 means the device
            # does not serve this and never will, so asking every poll is waste; a
            # 500 or a refused connection is a device having a bad day and asking
            # again is right. The line named neither, so #832's log could not tell
            # them apart and the next step was another round trip to the reporter.
            _LOGGER.debug(
                "ClientError fetching information from %s: %s",
                url,
                _describe_client_error(exception),
            )
            raise exception
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.warning("Exception fetching information from %s", url)
            raise exception

    @staticmethod
    def to_stream_name(subtype: int) -> str:
        """Given the subtype (aka, stream index), returns the stream name (Main or Sub)"""
        if subtype == 0:
            return "Main"
        elif subtype == 1:
            # We originally didn't support more than 1 sub-stream and it we just called it "Sub". To keep backwards
            # compatibility we'll keep the name "Sub" for the first sub-stream. Others will follow the pattern below
            return "Sub"
        else:
            return f"Sub_{subtype}"
