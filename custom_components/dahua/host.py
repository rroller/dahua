"""One host, however many channels of it are configured.

Everything in here is keyed by address rather than by config entry: whether the
host is reachable, how many times it has refused credentials, the shared HTTP
connector, the uptime sample that tells a channel apart from a reboot, whether the
device numbers its channels from zero, and the one event stream every channel of a
host reads from.

Split out of __init__.py, which had reached four thousand lines holding three
separate things: this, the coordinator, and the config entry lifecycle. Nothing
here knows what a coordinator is, which is what lets the split run in this
direction. __init__.py and coordinator.py both import from here; this imports from
neither.
"""

from typing import Any, Dict
import asyncio
import logging
import random
import re
import ssl
import time

from aiohttp import ClientError, ClientResponseError, TCPConnector

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .client import (
    clear_host_cache,
    credentials_acceptance_mark,
    credentials_accepted_since,
    rpc2_refusal_is_a_failed_login,
    rpc2_refusal_is_a_stale_login,
)
from .const import CONF_ADDRESS, CONF_PORT, CONF_USE_HTTPS, DOMAIN
from .dahua_utils import parse_event
from .rpc2 import Rpc2MethodRefused

_LOGGER: logging.Logger = logging.getLogger(__package__)

# A stream that keeps heartbeating but has stopped reporting events looks
# healthy to a read timeout, so recycle it periodically as well.
EVENT_STREAM_MAX_LIFETIME_SECONDS = 3600

# An NVR gets one config entry per channel, and they all start within a moment
# of each other, so a fixed lifetime makes every channel drop and re-attach in
# the same second, once an hour. Spreading them means the device sees a trickle
# of reconnections instead of a burst.
EVENT_STREAM_JITTER = 0.1

# The same applies after a failure: a device that rejected every channel at once
# would otherwise be retried by every channel at once, sixty seconds later.
EVENT_STREAM_RETRY_SECONDS = 60

# A stream that lived this long was working, so reconnect at once. Anything
# shorter gets backed off, because the fast path used to have no delay at all:
# a device closing the socket at eleven seconds reconnected forever, silently.
EVENT_STREAM_HEALTHY_SECONDS = 60

EVENT_STREAM_SHORT_RETRY_SECONDS = 10

# A device that talks and then hangs up is working, so one short stream is
# retried in EVENT_STREAM_SHORT_RETRY_SECONDS. But a device that does it every
# time is shedding connections, and a fixed ten seconds is a fresh
# authenticated connection every forty: 362 of them in four hours in #1235,
# while the camera's user table filled. After this many short streams in a row
# the wait doubles, to EVENT_STREAM_MAX_SHORT_RETRY_SECONDS. One stream that
# lasts EVENT_STREAM_HEALTHY_SECONDS starts the count again.
#
# Counted only on a host that has held a stream that long at least once. #1235's
# camera ran normally for hours before it began hanging up. Firmware that drops
# every stream after a few seconds while healthy (the case #645 was written for)
# never holds one, so it keeps the flat ten seconds and isn't left unwatched.
EVENT_STREAM_SHORT_STREAMS_BEFORE_BACKOFF = 3

# Lower than EVENT_STREAM_MAX_RETRY_SECONDS on purpose: these streams carry
# events while they are up, so every second between them is events missed.
# With #1235's thirty-second streams it cuts the reconnects to about a quarter
# and keeps a stream up about a fifth of the time. A Stop missed in a gap is
# still closed by the reconcile that runs before each reattach.
EVENT_STREAM_MAX_SHORT_RETRY_SECONDS = 120

# How long before a camera that starts hanging up again is worth another line at
# warning level (#1182). One that flaps all day would otherwise write one every
# few minutes; the ones in between are still written, at info.
EVENT_STREAM_SHORT_WARNING_REPEAT_SECONDS = 86400

# A stream that dies on contact will keep dying on contact: the device is
# refusing us, not hiccuping. Asking again every sixty seconds forever is how a
# device that ran out of connections stays out of connections, because each
# attempt costs it another one. Back off instead, to this ceiling.
EVENT_STREAM_MAX_RETRY_SECONDS = 600

# How often a stream that has stopped offering refused credentials looks again
# at whether its own account has since been let in. Only a dictionary is read,
# never the device, so this costs the device nothing (#729, #1235). Short,
# because a stream started while its host's budget is spent waits here too,
# and that is every stream started by the reload after a reauth: its first
# poll is what lets it in, and it should attach within seconds of that.
EVENT_STREAM_AUTH_RECHECK_SECONDS = 5

# A single CGI request returns every recorder channel currently in ordinary
# motion. Two seconds matches the integration's existing RPC2 event poller.
VIDEO_MOTION_POLL_SECONDS = 2

# The longest the motion poll waits between attempts while they keep failing.
# It doubles from the interval above to this and goes back at the first answer.
# A poll that failed used to be asked again two seconds later for ever, which
# against a device that is refusing or not answering is thirty requests a
# minute to no purpose (#1182).
VIDEO_MOTION_POLL_MAX_RETRY_SECONDS = 60

# How many times in a row the shared login may fail to repeat what CGI has just
# said before the motion poll stops trying it. More than one, because motion can
# end between the two questions.
MOTION_OVER_RPC2_TRIES = 3

# How long that comparison may take. Short, because the next poll waits for it.
MOTION_OVER_RPC2_TRY_SECONDS = 5

# How long a latched event the device answered nothing about is left alone
# before it is asked about again, for a code the device has never reported
# (#1235). Doubling per empty answer for the same latch, to the ceiling.
#
# Not "never again", which is what this first was. An empty answer cannot tell
# a code the endpoint does not cover from one that is covered and off right
# now, and the difference shows later: the event comes on again with its Start
# missed, the device reports it, and that is what proves the code, so the Stop
# lost after it can be closed (rroller on #1238). The ceiling is the stream's
# own hourly recycle, so a latch is asked about at least that often.
EVENT_RECONCILE_RECHECK_SECONDS = 300
EVENT_RECONCILE_MAX_RECHECK_SECONDS = 3600


def unproven_latch_recheck_delay(empty_answers: int) -> float:
    """Seconds to leave a latch alone after this many empty answers about it."""
    doublings = min(max(0, empty_answers - 1), MAX_BACKOFF_DOUBLINGS)
    return min(
        EVENT_RECONCILE_RECHECK_SECONDS * (2**doublings),
        EVENT_RECONCILE_MAX_RECHECK_SECONDS,
    )


# Camera uptime is host-wide. An NVR may have many config entries, one per
# channel, but they all refer to the same physical recorder uptime.
#
# Keep one shared sample per host so coordinator polling does not multiply
# uptime requests by channel count.
_HOST_UPTIME_STATE: dict[str, dict[str, Any]] = {}

_HOST_UPTIME_LOCKS: dict[str, asyncio.Lock] = {}

# NVR channel coordinators normally poll within a moment of each other.
# Reuse the first host uptime read for the others in that poll burst.
HOST_UPTIME_DEDUPE_SECONDS = 5.0


async def _async_get_host_uptime_generation(coordinator) -> int:
    """Poll one host-wide uptime value and return its reboot generation."""

    address = coordinator._address

    state = _HOST_UPTIME_STATE.setdefault(
        address,
        {
            "uptime": None,
            "generation": 0,
            "last_read": 0.0,
        },
    )

    lock = _HOST_UPTIME_LOCKS.setdefault(
        address,
        asyncio.Lock(),
    )

    async with lock:
        # A device that does not serve the method says so the same way every
        # time, so it is asked once and then left alone. Without this the read
        # runs on every poll for the life of the entry and can never succeed:
        # on the recorder this was measured against that was most of the
        # integration's login traffic, because of what the refusal used to do
        # to the shared session (#1039, #577).
        #
        # `.get`, not `[...]`, because this key is newer than some of the state
        # dicts that exist: removal tests build one by hand.
        if state.get("unsupported"):
            return int(state["generation"])

        # Another channel may have completed the host read while this
        # coordinator was waiting for the lock.
        now = time.monotonic()

        if now - state["last_read"] < HOST_UPTIME_DEDUPE_SECONDS:
            return int(state["generation"])

        try:
            current = await coordinator.client.async_get_uptime_last()
        except asyncio.CancelledError:
            raise
        except Rpc2MethodRefused as refused:
            state["last_read"] = time.monotonic()

            if not rpc2_refusal_is_a_stale_login(refused):
                # Latched only for a refusal, never for a timeout: a device
                # that did not answer has not told us anything about what it
                # supports, and reading silence as a definite no is the #724
                # mistake.
                state["unsupported"] = True

                _LOGGER.debug(
                    "%s does not serve magicBox.getUpTime (%s); "
                    "not asking again, so reboot detection is off for this host",
                    address,
                    refused,
                )

            return int(state["generation"])
        except Exception:
            # Cache failed attempts too, otherwise every NVR channel may repeat
            # the same failed uptime request during the same poll burst.
            state["last_read"] = time.monotonic()

            # Uptime is an optional enhancement. A device/transport that does
            # not support it must not make the normal coordinator poll fail.
            _LOGGER.debug(
                "Could not read host uptime for %s",
                address,
                exc_info=True,
            )
            return int(state["generation"])

        previous = state["uptime"]

        if previous is not None and current < previous:
            state["generation"] += 1

            _LOGGER.info(
                "Dahua host %s reboot detected " "(uptime %s -> %s, generation=%s)",
                address,
                previous,
                current,
                state["generation"],
            )

        state["uptime"] = current
        state["last_read"] = time.monotonic()

        return int(state["generation"])


def stream_lifetime(lived_seconds: float, received_data: bool) -> float:
    """How long the stream really lasted, for the purpose of retrying it.

    A socket that stayed open an hour and delivered nothing -- not one event, not
    even the heartbeat the subscription asks for every
    EVENT_STREAM_HEARTBEAT_SECONDS -- did not last an hour in any sense that
    should earn an immediate reconnect. It never worked at all.

    This matters because aiohttp's `sock_read` timeout and the deliberate recycle
    raise the *same* exception: `ServerTimeoutError` is a `TimeoutError`. Duration
    alone therefore cannot tell a stream that worked for an hour from one that sat
    mute until the read timeout fired, and reading the second as the first is how
    a device that reports nothing looks healthy forever.

    Silence is safe to judge on because a stream is only ever started when some
    event is wanted, so there is no correctly-subscribed device with nothing to
    say.
    """
    return lived_seconds if received_data else 0.0


def event_stream_retry_delay(
    lived_seconds: float,
    consecutive_failures: int = 0,
    received_data: bool = False,
    short_streams: int = 0,
) -> float:
    """How long to wait before re-attaching, given how long the stream lasted.

    `received_data` is whether the device sent anything at all on this attach --
    an event or a heartbeat. It separates the two things a short stream can mean.
    A device that refuses attach and one whose firmware hangs up after eight
    seconds of perfectly good events look identical by duration, and only the
    first should be backed off: the second is working, and backing it off to ten
    minutes is how a camera that still detects motion stops reporting any.

    `short_streams` is how many streams in a row, this one included, talked and
    then ended before EVENT_STREAM_HEALTHY_SECONDS. Past
    EVENT_STREAM_SHORT_STREAMS_BEFORE_BACKOFF the short retry doubles, up to
    EVENT_STREAM_MAX_SHORT_RETRY_SECONDS (#1235). The default of 0 keeps the
    flat ten seconds for a caller that doesn't count.
    """
    if lived_seconds < 10 and not received_data:
        # Double per successive instant death, so a device that is refusing
        # attach gets asked less often the longer it keeps refusing.
        doublings = max(0, consecutive_failures - 1)
        backoff = EVENT_STREAM_RETRY_SECONDS * (
            2 ** min(doublings, MAX_BACKOFF_DOUBLINGS)
        )
        return jittered(min(backoff, EVENT_STREAM_MAX_RETRY_SECONDS))
    if lived_seconds < EVENT_STREAM_HEALTHY_SECONDS:
        doublings = max(0, short_streams - EVENT_STREAM_SHORT_STREAMS_BEFORE_BACKOFF)
        short = EVENT_STREAM_SHORT_RETRY_SECONDS * (
            2 ** min(doublings, MAX_BACKOFF_DOUBLINGS)
        )
        return jittered(min(short, EVENT_STREAM_MAX_SHORT_RETRY_SECONDS))
    return 0.0


# Guard on the exponent so the arithmetic stays sane for a device that has been
# failing for a week. The time ceilings below are what actually bind.
MAX_BACKOFF_DOUBLINGS = 6

# How many times a host may refuse these credentials before the integration
# stops offering them.
#
# Not one, because a single 401 is not proof of a wrong password: channels of
# one NVR share a digest challenge, and a nonce that races between them is
# refused exactly like a bad credential. Treating the first one as fatal is
# what #714 was.
#
# Not many either, because a 401 only reaches here after DigestAuth has
# already spent its own MAX_AUTH_ATTEMPTS on it, including two passes through
# the same-nonce refusal path. A 401 that survives all of that is much more
# likely to be real than a raw one, so the budget here can be small.
MAX_AUTH_REFUSALS = 3


def jittered(seconds: float, fraction: float = EVENT_STREAM_JITTER) -> float:
    """Spread a shared interval so simultaneous callers stop being simultaneous."""
    if seconds <= 0 or fraction <= 0:
        return seconds
    spread = seconds * fraction
    return max(1.0, seconds + random.uniform(-spread, spread))


SSL_CONTEXT = ssl.create_default_context()

SSL_CONTEXT.set_ciphers("DEFAULT")

SSL_CONTEXT.check_hostname = False

SSL_CONTEXT.verify_mode = ssl.CERT_NONE

# Every config entry for one NVR used to open its own connection pool, so the
# channels of a single device never reused a connection between them. Share one
# pool per address instead, reference counted so the last entry to unload closes
# it. Sessions stay per entry; only the connector underneath is shared.
_HOST_CONNECTORS: dict = {}

# How many consecutive failed refreshes before we call a host unreachable. At
# the default 30s interval that is about two and a half minutes, long enough to
# ride out a single dropped poll.
UNREACHABLE_AFTER_FAILURES = 5

# A TCP probe is cheap but not free, and a wedged host fails every single poll.
HTTPS_PROBE_MIN_INTERVAL = 600

ISSUE_MOTION_NOT_PUSHED = "motion_not_pushed_{0}"

# How often this host may be asked whether the device is detecting motion it is
# not pushing, and how many times in all. One request an hour for a day, then
# never again: a camera watching a quiet corridor genuinely sees no motion, and
# asking it for ever would be load bought with nothing.
MOTION_PUSH_CHECK_INTERVAL_SECONDS = 3600
MOTION_PUSH_CHECK_LIMIT = 24

ISSUE_UNREACHABLE = "unreachable_{0}"

ISSUE_HTTP_DEAD_HTTPS_AVAILABLE = "http_dead_https_available_{0}"

# address -> {"consecutive": int, "since": float, "entry_ids": set, "last_probe": float}
#
# Module level rather than on the coordinator, for two reasons. A failed setup
# never publishes its coordinator to hass.data, because
# async_config_entry_first_refresh raises first, so every retry would build and
# discard a fresh counter. And an NVR has one config entry per channel, so the
# count must be shared or eight channels of one box raise eight separate cards.
_HOST_FAILURES: dict = {}

# address -> how many times this host's refusal budget has been spent.
#
# Apart from the table above because that one is dropped whole by the first
# success on the address, and this is for a reader that was not looking at the
# time. The motion poll sleeps between its attempts, for up to a minute once it
# has backed off, and a budget spent and cleared inside one sleep left it
# nothing to see: `host_auth_budget_exhausted` was False before and False
# after (rroller's review of #1251). A count that only goes up cannot be
# missed that way.
_HOST_AUTH_BUDGET_EXHAUSTIONS: dict = {}

# Where the count of accepted requests stood (`credentials_acceptance_mark`)
# the last time each address's budget was spent. Taken at the transition
# itself, because a reader that was asleep cannot take it afterwards: a mark
# sampled on waking is newer than an acceptance that came during the same
# sleep, so the account that had already recovered was told to keep waiting
# (rroller's second review of #1251). With the mark taken here, "accepted
# since the budget was spent" can be answered by anyone, whenever they look,
# and an acceptance from before the spending still does not count.
_HOST_AUTH_BUDGET_EXHAUSTED_MARK: dict = {}

# The codes whose `index` is an alarm input and not a video channel.
ALARM_INPUT_EVENT_CODES = frozenset({"AlarmLocal", "_AlarmLocal_"})

# Which (device, channel) pairs have already had a capability refusal reported, so a
# recorder that refuses on every poll produces one warning rather than one per poll. It
# refused 949 times in nine hours here, each one a WARNING, which buries everything else.
_CAPABILITY_REFUSALS_REPORTED: set = set()

_HOST_CHANNEL_BASE: dict = {}

_HOST_CHANNEL_BASE_LOCKS: dict = {}

# What the network probe said about a host, and the lock that stops a recorder's eleven
# entries all asking at once. `None` is cached as an answer: a device that did not reply
# will not reply for the next channel either, and re-probing eleven times would spend
# eleven timeouts on it.
_HOST_NETWORK_IDENTITY: dict = {}

_HOST_NETWORK_IDENTITY_LOCKS: dict = {}

# A synthesised identity is md5 hex, and a channel above zero carries its index. Matched
# rather than guessed at, because a real Dahua serial is shorter, upper case and not hex:
# BC0A198PAJ779DF against 4f3a9c8ecafe4f3a9c8ecafe4f3a9c8e.
_SYNTHESISED_UNIQUE_ID = re.compile(r"^[0-9a-f]{32}(?:_\d+)?$")


def normalize_address(address: str) -> str:
    """One device, one key.

    DahuaClient rstrips the address before keying its request limiter, but
    _acquire_connector did not, so a trailing slash could leave a single device
    holding two differently keyed pools. Everything host scoped goes through
    this.
    """
    return (address or "").strip().rstrip("/")


def _entries_for_address(hass: HomeAssistant, address: str) -> list:
    """Every config entry pointing at this host."""
    wanted = normalize_address(address)
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if normalize_address(entry.data.get(CONF_ADDRESS)) == wanted
    ]


async def _async_probe_tls(address: str, port: int, timeout: float = 5.0) -> bool:
    """Does something complete a TLS handshake here? No HTTP, no credentials.

    An open socket is not an HTTPS server, and the difference is not academic.
    #489 is a camera that accepts a connection on 443 and closes it without
    saying anything, which an open-socket check reads as "this device is
    serving HTTPS, tick the HTTPS box and use 443" and sends the reporter
    round a loop while the more accurate answer, that Dahua's own ports are
    the only thing answering, sits one check further down.

    The handshake is the cheapest thing that distinguishes them. The
    certificate is not verified, for the reason SSL_CONTEXT exists: these
    devices ship self-signed certificates, and this is a reachability probe
    rather than a trust decision.
    """
    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(address, port, ssl=SSL_CONTEXT), timeout
        )
        return True
    except Exception:  # pylint: disable=broad-except
        return False
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # pylint: disable=broad-except
                pass


async def _async_probe_tcp(address: str, port: int, timeout: float = 5.0) -> bool:
    """Can we open a TCP connection? No HTTP, no credentials, no retry.

    Right for Dahua's own ports, where answering at all is the signal, and
    wrong for 443: see `_async_probe_tls`.
    """
    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(address, port), timeout
        )
        return True
    except Exception:  # pylint: disable=broad-except
        return False
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # pylint: disable=broad-except
                pass


async def _async_probe_http(
    address: str, port: int, use_https: bool, timeout: float = 5.0
) -> bool:
    """Does a web server answer here? No credentials, so it costs no login.

    What tells a wedged Dahua from a working one that refused one account or one
    channel. A wedged one accepts the connection and never sends a byte. Any
    status counts, so this reads the first bytes off the socket and no further:
    one firmware's replies are ones no HTTP client will parse (#1176).
    """
    writer = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_connection(
                address, port, ssl=SSL_CONTEXT if use_https else None
            )
            host = f"[{address}]" if ":" in address else address
            writer.write(
                f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
            )
            await writer.drain()
            return await reader.readexactly(5) == b"HTTP/"
    except Exception:  # pylint: disable=broad-except
        return False
    finally:
        if writer is not None:
            # Not waited for: a wedged device need not finish closing either.
            writer.close()


async def _async_evaluate_host(hass: HomeAssistant, address: str) -> None:
    """Decide which card, if any, this host has earned.

    Some Dahua firmwares stop serving plain HTTP while HTTPS keeps working. If
    that is what happened we can say so and offer to switch. Otherwise all we
    can honestly report is that the device is not answering.
    """
    address = normalize_address(address)
    unreachable_id = ISSUE_UNREACHABLE.format(address)
    https_id = ISSUE_HTTP_DEAD_HTTPS_AVAILABLE.format(address)

    entries = _entries_for_address(hass, address)
    if not entries:
        return

    # Nothing to offer if this host is already reached over HTTPS.
    already_https = any(
        str(entry.data.get(CONF_PORT)) == "443" or entry.data.get(CONF_USE_HTTPS)
        for entry in entries
    )

    # The other place normalize_address's claim was not enforced. Its one
    # caller normalises before scheduling this, so a raw address here would
    # silently find no state, probe nothing and raise no card.
    state = _HOST_FAILURES.get(normalize_address(address))
    https_is_open = False
    if not already_https and state is not None:
        state["last_probe"] = time.time()
        https_is_open = await _async_probe_tcp(address, 443)

    minutes = 1
    if state:
        minutes = max(1, int((time.time() - state.get("since", time.time())) / 60))

    placeholders = {
        "address": address,
        "entries": str(len(entries)),
        "minutes": str(minutes),
        "port": str(entries[0].data.get(CONF_PORT, "80")),
    }

    if https_is_open:
        ir.async_delete_issue(hass, DOMAIN, unreachable_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            https_id,
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="http_dead_https_available",
            translation_placeholders=placeholders,
            data={"address": address},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, https_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            unreachable_id,
            # Fixable for its "check now" button, not because anything here can
            # repair a device: the card clears itself on the first poll the
            # device answers, and the backoff can put that poll a quarter of an
            # hour after the device came back. See CheckAgainRepairFlow.
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="device_unreachable",
            translation_placeholders=placeholders,
            learn_more_url="https://github.com/rroller/dahua#debugging",
            data={"address": address},
        )


@callback
def async_record_host_failure(hass: HomeAssistant, address: str, entry_id: str) -> int:
    """Note a failed refresh, raising a card once it stops looking like a blip.

    Returns how many consecutive failures this host has now had, which is what
    the caller backs off on. Keyed by host rather than by entry: eleven channels
    of one NVR are eleven witnesses to a single outage, not eleven outages.
    """
    address = normalize_address(address)
    state = _HOST_FAILURES.setdefault(
        address,
        {"consecutive": 0, "since": time.time(), "entry_ids": set(), "last_probe": 0},
    )
    state["consecutive"] += 1
    state["entry_ids"].add(entry_id)

    if state["consecutive"] < UNREACHABLE_AFTER_FAILURES:
        return state["consecutive"]
    # Re-evaluate on the threshold, then only as often as the probe interval
    # allows, so a wedged host does not get probed on every poll.
    if state["consecutive"] == UNREACHABLE_AFTER_FAILURES or (
        time.time() - state.get("last_probe", 0) >= HTTPS_PROBE_MIN_INTERVAL
    ):
        hass.async_create_task(_async_evaluate_host(hass, address))
    return state["consecutive"]


@callback
def async_host_is_unreachable(address: str) -> bool:
    """Whether this host has failed enough polls to be called unreachable.

    The same count and threshold the unreachable repair card is raised on, so
    what an entity says about a device and what the card says about it cannot
    disagree. One dropped poll is not an answer to this question.
    """
    state = _HOST_FAILURES.get(normalize_address(address))
    return bool(state and state["consecutive"] >= UNREACHABLE_AFTER_FAILURES)


def is_synthesised_identity(value) -> bool:
    """Whether an identity is a hash of the credentials rather than a device serial.

    A real Dahua serial is shorter, upper case and not hex: `BC0A198PAJ779DF` against
    `4f3a9c8ecafe4f3a9c8ecafe4f3a9c8e`. The optional suffix is the channel index, which a
    unique_id carries and a bare serial does not.
    """
    return bool(value) and bool(_SYNTHESISED_UNIQUE_ID.match(str(value)))


async def async_network_identity(hass, address: str) -> dict:
    """What the device says about itself over DHDiscover, asked once per host.

    Credential free, which is the whole point: the devices that need this are the ones
    that will not answer `magicBox.cgi`, and the identity those get today is
    md5(address_rtspport_username_password). Change the password and the same physical
    camera becomes a different device (#805, and #320 from the user's side).

    UDP on the local subnet, so a camera behind a router answers nothing and keeps the
    hash. An empty answer is cached for exactly that reason: it will be empty for the next
    channel too, and re-probing would spend one timeout per entry on a recorder.
    """
    if address in _HOST_NETWORK_IDENTITY:
        return _HOST_NETWORK_IDENTITY[address]

    lock = _HOST_NETWORK_IDENTITY_LOCKS.get(address)
    if lock is None:
        lock = _HOST_NETWORK_IDENTITY_LOCKS[address] = asyncio.Lock()

    async with lock:
        # Another entry may have settled it while this one waited.
        if address in _HOST_NETWORK_IDENTITY:
            return _HOST_NETWORK_IDENTITY[address]
        # Imported here because discovery imports nothing from us but config_flow does.
        from .discovery import async_probe

        found = await async_probe(address)
        _HOST_NETWORK_IDENTITY[address] = found
        return found


async def async_device_is_zero_indexed(client, device: str):
    """Whether this device numbers its channels from zero.

    Asked once per device and shared, so the entries do not race each other
    to the same answer and do not spend six requests arriving at it.

    Returns True, False, or None when the device did not say. None is the
    point of this function: a timeout or a dropped connection is not the
    device telling us it is one-indexed, it is the device not answering, and
    treating those alike is what renumbered a working channel.

    Only an HTTP status counts as a no. That is the device answering.
    """
    if device in _HOST_CHANNEL_BASE:
        return _HOST_CHANNEL_BASE[device]

    lock = _HOST_CHANNEL_BASE_LOCKS.get(device)
    if lock is None:
        lock = _HOST_CHANNEL_BASE_LOCKS[device] = asyncio.Lock()

    async with lock:
        # Another entry may have settled it while this one waited.
        if device in _HOST_CHANNEL_BASE:
            return _HOST_CHANNEL_BASE[device]
        try:
            await client.async_probe_snapshot(0)
            _HOST_CHANNEL_BASE[device] = True
        except ClientResponseError:
            # The device answered, and the answer was no.
            _HOST_CHANNEL_BASE[device] = False
        except (ClientError, TimeoutError, asyncio.TimeoutError):
            # It did not answer. Decide nothing and leave it for the next
            # entry or the next restart, rather than caching a guess that
            # every other channel would then inherit.
            _LOGGER.debug(
                "%s did not answer the channel numbering probe; leaving it undecided",
                device,
                exc_info=True,
            )
            return None
    return _HOST_CHANNEL_BASE[device]


@callback
def device_numbers_channels_from_zero(device: str):
    """What the numbering probe concluded for this device, asking nothing.

    True, False, or None where nothing was concluded, which is the same three
    states `async_device_is_zero_indexed` returns and means the same thing. The
    difference is that this never probes, so a reader that wants the answer as
    it stands -- a still about to be fetched, the diagnostics dump -- can have
    it without a request and without waiting on a lock.

    Read rather than frozen at setup, because the answer can arrive after a
    channel has already numbered itself: a probe that went unanswered leaves
    that channel alone (#724) while the next channel on the same host asks
    again and may get a real answer. A channel that reads this at call time
    picks that up; one that copied it at setup keeps the gap for ever (#1151).
    """
    return _HOST_CHANNEL_BASE.get(device)


@callback
def host_auth_budget_exhausted(address: str) -> bool:
    """Whether a transport on this host must stop offering credentials."""
    return (
        _HOST_FAILURES.get(normalize_address(address), {}).get("auth_refusals", 0)
        >= MAX_AUTH_REFUSALS
    )


@callback
def host_auth_budget_exhaustions(address: str) -> int:
    """How many times this host's refusal budget has been spent so far.

    Compare two readings: a difference means the budget was spent in between,
    whether or not it still is.
    """
    return _HOST_AUTH_BUDGET_EXHAUSTIONS.get(normalize_address(address), 0)


@callback
def host_auth_budget_exhausted_mark(address: str) -> int | None:
    """The acceptance mark at the moment this host's budget was last spent.

    None for a host whose budget never has been. Hand it to
    `credentials_accepted_since` to ask whether an account has been let in
    since then.
    """
    return _HOST_AUTH_BUDGET_EXHAUSTED_MARK.get(normalize_address(address))


@callback
def async_record_host_auth_refusal(address: str, source: str = "") -> int:
    """Note that this host refused the credentials, and say how often it has.

    Held per host, because the consequence is host-wide: a Dahua box locks the
    source IP after repeated failed logins, so a recorder's channels are many
    pollers renewing one lock. Once the budget is spent everything on this host
    stops, which is the point.

    Counted per **source**, because that is the difference between a wrong
    password and a bad moment. `source` is the config entry being refused, or
    the event stream. The number returned is the highest any one source has
    reached, so:

    * twelve channels refused once each is **one**, not twelve. That is a
      recorder having a moment, and it recovers on the next poll.
    * one channel refused three times is **three**. Nothing has succeeded in
      between, and a password that is wrong is wrong every time.

    Counting requests instead of sources is what #729's sibling bug looked like
    from a user's chair: a recorder briefly refused during a burst of motion,
    twelve channels incremented one counter inside fourteen milliseconds, and
    Home Assistant demanded a new password for credentials it had never had
    trouble with. Measured on a live twelve channel NVR whose password was
    correct throughout.

    Cleared by async_record_host_success, so this only ever counts refusals
    with nothing succeeding in between.
    """
    address = normalize_address(address)
    state = _HOST_FAILURES.setdefault(
        address,
        {"consecutive": 0, "since": time.time(), "entry_ids": set(), "last_probe": 0},
    )
    by_source = state.setdefault("auth_refusals_by_source", {})
    by_source[source] = by_source.get(source, 0) + 1
    # The host's number is the worst any one source has seen, so the budget is
    # still spent once, host-wide, rather than once per channel.
    before = state.get("auth_refusals", 0)
    state["auth_refusals"] = max(by_source.values())
    if before < MAX_AUTH_REFUSALS <= state["auth_refusals"]:
        _HOST_AUTH_BUDGET_EXHAUSTIONS[address] = (
            _HOST_AUTH_BUDGET_EXHAUSTIONS.get(address, 0) + 1
        )
        _HOST_AUTH_BUDGET_EXHAUSTED_MARK[address] = credentials_acceptance_mark()
    return state["auth_refusals"]


@callback
def async_record_host_success(hass: HomeAssistant, address: str) -> None:
    """The device answered, so withdraw anything we said about it.

    Keyed by host: if any channel of an NVR replies, the box is up.

    That is all it says. It is not proof that any particular account works:
    see `_CREDENTIALS_ACCEPTED` in client.py for what is.
    """
    address = normalize_address(address)
    if _HOST_FAILURES.pop(address, None) is None:
        return
    ir.async_delete_issue(hass, DOMAIN, ISSUE_UNREACHABLE.format(address))
    ir.async_delete_issue(hass, DOMAIN, ISSUE_HTTP_DEAD_HTTPS_AVAILABLE.format(address))


def _acquire_connector(address: str) -> TCPConnector:
    """Returns the shared connector for this address, creating it if needed."""
    address = normalize_address(address)
    holder = _HOST_CONNECTORS.get(address)
    if holder is None or holder[0].closed:
        # enable_cleanup_closed is deliberately not set: aiohttp ignores it on
        # every Python that Home Assistant now runs on, and warns once per
        # connector in the user's log for the trouble.
        holder = [TCPConnector(ssl=SSL_CONTEXT), 0]
        _HOST_CONNECTORS[address] = holder
    holder[1] += 1
    return holder[0]


async def _release_connector(address: str) -> None:
    """Drops a reference, closing the connector once nothing is using it."""
    address = normalize_address(address)
    holder = _HOST_CONNECTORS.get(address)
    if holder is None:
        return
    holder[1] -= 1
    if holder[1] <= 0:
        _HOST_CONNECTORS.pop(address, None)
        clear_host_cache(address)
        await holder[0].close()


# Raw event codes that become a different code later in
# DahuaDataUpdateCoordinator.translate_event_code(). A derived code is never
# sent by any device, so selecting one has to subscribe to its sources, in
# both of the places a code can be dropped before the translation runs:
#
#   * the request sent to the device, built by `_wire_codes`. The device
#     filters strictly by the list it is given -- measured on a
#     DHI-NVR5464-16P-EI, where an unsubscribed InterVideoAccess was withheld
#     from an explicit nine-code attach while `All` delivered it;
#   * the local filter in `_dispatch_events`, which runs only when the
#     subscription was broadened to `All` after the device refused the list.
#
# The three door codes are here for the same reason, and the comment that used
# to sit here predicted it: DoorbellPressed was not in ALL_EVENTS, so it could
# never appear in a selection and could never be the derived code this map
# exists to rescue. #1121 made it selectable, so its raw codes join.
#
# @DrSpaldo measured _DoTalkAction_ on a DHI-ASI7214S and a DHI-ASI6214S-PW:
# the call press was reaching the bus only with `All` ticked, at the cost of
# 22 to 27 events a minute of InterVideoAccess and SIPRegisterResult. The two
# older spellings were never access-controller specific either -- an Amcrest
# doorbell sends PhoneCallDetect down this same stream.
DERIVES_INTO = {
    "CrossLineDetection": ("SmartMotionHuman", "SmartMotionVehicle"),
    "CrossRegionDetection": ("SmartMotionHuman", "SmartMotionVehicle"),
    "BackKeyLight": ("DoorbellPressed",),
    "PhoneCallDetect": ("DoorbellPressed",),
    "_DoTalkAction_": ("DoorbellPressed",),
}


class MotionStateReader:
    """Asks a device which channels see motion, over one login where it can.

    The motion poll asks every two seconds, and over CGI each request is
    authenticated afresh: about 43,200 a day. One camera stopped releasing
    sessions a day or two after the poll was turned on, three times (#1182).
    The RPC2 login every other caller on the host already shares can carry the
    same question.

    **It has to prove itself first.** Over RPC2 a device refuses this with one
    code both when nothing is moving and when it has no such event, so a device
    that cannot answer looks exactly like a quiet one, and trusting it would
    leave the motion sensors off for ever. So CGI is asked until it reports
    motion, RPC2 is then asked the same thing, and only the same answer moves
    the poll over.

    Anything else RPC2 does afterwards puts the poll back on CGI, in the same
    pass, until it has proved itself again.
    """

    def __init__(self, address: str) -> None:
        self._address = address
        self._client = None
        self._over_rpc2 = False
        self._misses = 0

    async def async_read(self, client) -> set[int]:
        """The channels with motion right now. Raises as CGI does."""
        if client is not self._client:
            # Another entry's client is another account, with rights of its own.
            self._client = client
            self._over_rpc2 = False
            self._misses = 0
        if self._over_rpc2:
            try:
                return await client.async_get_event_indexes_rpc2("VideoMotion") or set()
            except Exception as ex:  # pylint: disable=broad-except
                self._over_rpc2 = False
                self._note_failure(ex)
        return await client.async_get_event_indexes_cgi("VideoMotion")

    async def async_try_rpc2(self, client, observed: set[int]) -> None:
        """Ask RPC2 to repeat what CGI has just answered. Never raises.

        Called once the motion has been reported, so a slow login cannot hold
        a sensor up.
        """
        if self._over_rpc2 or not observed or self._misses >= MOTION_OVER_RPC2_TRIES:
            return
        try:
            async with asyncio.timeout(MOTION_OVER_RPC2_TRY_SECONDS):
                repeated = await client.async_get_event_indexes_rpc2("VideoMotion")
        except Exception as ex:  # pylint: disable=broad-except
            self._misses += 1
            self._note_failure(ex)
            return
        if repeated != observed:
            self._misses += 1
            _LOGGER.debug(
                "%s sees motion on %s over CGI and %s over RPC2, so the motion "
                "poll stays on CGI",
                self._address,
                sorted(observed),
                sorted(repeated or ()),
            )
            return
        self._over_rpc2 = True
        self._misses = 0
        _LOGGER.debug(
            "%s answers the motion poll over RPC2, so it is asked there from now "
            "on, over one login",
            self._address,
        )

    def _note_failure(self, ex: Exception) -> None:
        if (
            rpc2_refusal_is_a_failed_login(ex)
            or getattr(ex, "status", None) == 401  # the same, over DHIP
        ):
            # Not asked again by this poll. Every refused login counts towards
            # the device locking this address out.
            self._misses = MOTION_OVER_RPC2_TRIES
        _LOGGER.debug(
            "The motion poll for %s could not ask over RPC2 and is using CGI: %s",
            self._address,
            # A timeout has no text of its own.
            str(ex) or type(ex).__name__,
        )


class DahuaHostEventStream:
    """One event stream for a host, shared by every channel configured on it.

    The device's event stream is not per channel: attaching to it returns every
    channel's events regardless of who asked. An NVR with eleven channels was
    therefore holding eleven identical streams and having ten of them throw each
    event away. This holds one, and hands each event to the channels that want
    it.
    """

    # Declared on the class, not only assigned in __init__, because several
    # tests build a stream with object.__new__ and set just the attributes they
    # are about: test_one_bad_event.py sets three, test_refused_credentials.py
    # six, and neither is about the subscription shape. Both `_async_run` and
    # `on_receive` read this, and on a bare instance the AttributeError from
    # `_async_run` landed inside its retry loop and hung the test rather than
    # failing it. A default here is one line and cannot be half-applied.
    # Whether a VideoMotion event has ever arrived on this host's stream.
    #
    # On the class, not only in __init__, for the reason given above: several
    # test files build a stream with object.__new__ and set three attributes.
    # False on a bare instance means "no evidence", which is the safe reading
    # -- the card below is raised only on positive evidence, never on absence.
    #
    # Never reset. A host that pushed VideoMotion once is not a host that
    # cannot, so a reconnect must not make it look newly broken (#728).
    _seen_pushed_video_motion = False

    # How many times this host has been asked whether the device is detecting
    # motion it is not pushing, and when it was last asked. Bounded, because a
    # camera that genuinely never sees motion would otherwise be asked for ever.
    _motion_push_checks = 0
    _motion_push_last_check = 0.0
    # Checks spent judging an [All] trial (#1202), on a budget of their own.
    # Sharing the one above meant a trial begun on its last check could never be
    # judged: the stream stayed on [All] and the card a proof used to raise
    # never came (@rroller on #1222). A trial gets the same window the first
    # proof had, and no more, so the whole thing is still bounded.
    _trial_checks = 0

    # The selection, on the class as well as in __init__ for the reason the
    # flag below carries a default: a stream built with object.__new__ now
    # reaches `_wire_codes` through the diagnostics dump, and an empty
    # selection is the right answer there rather than a raise inside a dump.
    _events: frozenset = frozenset()

    # The explicit list the running stream was last given, in its order, which
    # `_events` cannot say because it is a set.
    _listed_codes: list | None = None

    _using_all_events = False
    # Bare instances in focused tests predate this optional sidecar. Keeping a
    # class default makes their old construction contract remain valid.
    _video_motion_poll_task: asyncio.Task | None = None

    # Whether a refusal has already pushed this stream onto codes=[All]. One
    # attempt per stream: a device that refuses the explicit list and then refuses
    # [All] as well has nothing left to try, and retrying both forever would
    # double the requests at a device that is already saying no.
    _tried_all_events = False

    # Whether the stream is waiting for this host to accept its credentials
    # again, having stopped offering them. Not the same as the task having
    # ended, which is what the diagnostics used to show for it (#1235).
    _waiting_for_credentials = False

    # The count of successful polls when this stream's credentials were
    # refused at the budget, or None when they have not been. Kept on the
    # stream and not in the wait, because the task is restarted whenever the
    # owner or the event list changes, and a new task must not offer what the
    # old one had stopped offering.
    _refused_since: int | None = None

    # Whether proof of missed motion has moved this stream onto codes=[All]
    # (#1202): None until it has, "active" while it is on [All] for that reason,
    # "failed" once [All] did not bring a VideoMotion either. Three states
    # rather than a flag so a device that never pushes VideoMotion at all is
    # moved once and put back once, not flipped every hour for a day. See
    # `async_check_video_motion_is_pushed`.
    _all_events_for_unpushed_motion: str | None = None

    # How many streams in a row talked and then ended before
    # EVENT_STREAM_HEALTHY_SECONDS, which the short retry backs off on (#1235).
    # A class default because the tests build streams without __init__.
    _consecutive_short_streams = 0

    # Whether this host has held one talking stream for
    # EVENT_STREAM_HEALTHY_SECONDS. Until it has, short streams are not counted:
    # a device that never holds one is firmware that hangs up early, not a
    # device that has started shedding connections.
    _held_a_stream = False

    # The same streams counted since this object was made, and when the last one
    # ended. The run above goes back to 0 when the camera recovers, so a file
    # downloaded afterwards showed nothing had happened (#1182).
    _short_streams_total = 0
    _last_short_stream_at: float | None = None

    # When the warning about them was last given, or None if it has not been.
    _short_streams_warned_at: float | None = None

    # Which event codes this device's getEventIndexes endpoint has been seen to
    # report as active. Learned, because an empty answer is ambiguous -- see
    # _async_reconcile_latched_events.
    #
    # A None default rather than an empty set: a mutable class attribute would
    # be shared by every host, and this must not be. Created on first use so
    # that an instance built without __init__ -- which the tests here do -- is
    # still correct.
    _codes_the_device_reports: set | None = None

    # code -> (the latches asked about, as (channel, Start time); how many
    # empty answers they have had; when to ask again), for a code the device
    # has never reported. On a device that hangs up every 30 seconds, asking on
    # every reconnect was two requests each time for hours (#1235), so the
    # same latch is asked about again only after a wait that doubles. None on
    # the class for the same reason as above.
    _latches_asked_about: dict | None = None

    def __init__(self, hass: HomeAssistant, address: str) -> None:
        self._hass = hass
        self._address = address
        # channel index -> coordinators listening on that channel
        self._by_channel: Dict[int, list] = {}
        self._owner = None  # whose client the stream currently borrows
        self._events: frozenset = frozenset()
        # A shared NVR stream can accumulate a much larger explicit code list
        # than any one channel used before #615. Some Dahua firmware accepts
        # codes=[All] but goes silent when given a long multi-code subscription.
        # Track whether this host currently needs the broad subscription so a
        # second channel joining (or the last extra channel leaving) restarts
        # the stream even when the union of requested event names is unchanged.
        self._using_all_events = False
        self._task: asyncio.Task | None = None
        self._video_motion_poll_task: asyncio.Task | None = None
        # Whether the last attach failed, so an outage is reported once.
        self._failing = False
        # How many times running the stream has died on contact, which is what
        # the retry delay backs off on.
        self._consecutive_failures = 0
        # Whether the device sent anything on the current attach. Reset per
        # attempt, so it describes this stream and not the one before it.
        self._received_data = False

    @property
    def coordinators(self) -> list:
        return [c for group in self._by_channel.values() for c in group]

    def _union(self) -> frozenset:
        """Every event any channel on this host asked for.

        Attaching with one channel's list would silently stop delivering the
        codes another channel selected.
        """
        union = set()
        for coordinator in self.coordinators:
            union.update(coordinator.events or [])

        # A recorder's alarm input sensors are host level: they belong to the
        # box, not to a channel, so no channel's selection speaks for them
        # (#1090). Deselecting AlarmLocal everywhere would otherwise stop the
        # subscription and leave those sensors permanently stuck at whatever
        # the setup state read found. Same reasoning as DERIVES_INTO below,
        # which keeps a raw code subscribed for the sake of a derived one.
        if self._alarm_input_coordinator() is not None:
            union.add("AlarmLocal")
        return frozenset(union)

    def register(self, coordinator) -> None:
        self._by_channel.setdefault(coordinator.get_channel(), []).append(coordinator)
        if self._owner is None:
            self._owner = coordinator
        self._restart_if_needed()

    async def unregister(self, coordinator) -> bool:
        """Drop a channel. Returns True when nothing is left on this host."""
        group = self._by_channel.get(coordinator.get_channel(), [])
        if coordinator in group:
            group.remove(coordinator)
        if not group:
            self._by_channel.pop(coordinator.get_channel(), None)

        remaining = self.coordinators
        if not remaining:
            await self.async_stop()
            return True

        # The stream borrows the owner's client, and unloading an entry closes
        # its session, so hand the stream to someone still here.
        if coordinator is self._owner:
            self._owner = remaining[0]
            self._events = frozenset()  # force a restart on the new client
        self._restart_if_needed()
        return False

    def _should_try_all_events(self, exception) -> bool:
        """Whether a refused attach is worth one retry with codes=[All].

        Some firmware serves the event stream perfectly and rejects a long
        explicit code list. Measured by two reporters on two different cameras:
        #728's IPC-HFW4300S-V2 answers 200 to `codes=[VideoMotion]` and 400 to the
        nine-code list, and #832's Hero A1 answers 500 to the same nine.

        The integration already knows how to subscribe with `[All]` and filter
        locally, so the user's selection is unaffected either way. It just decided
        to do that from a heuristic -- whether sharing one stream across channels
        made the request longer than any single channel's list -- which can never
        be true for a single camera, because the union of one list is that list.
        Single cameras are exactly the devices old enough to refuse, which is why
        this reads as "everyone with one camera" rather than as a firmware quirk.

        So the device's own refusal is the signal, rather than a guess about what
        it might refuse. 404 and 501 never arrive here: those mean no CGI event
        path at all and are answered with the RPC2 poller further down.
        """
        if self._tried_all_events or self._using_all_events:
            return False
        if self._received_data:
            # This device took the list: it attached and it talked. Whatever
            # ended the socket afterwards, it was not a refusal of the request
            # shape, and broadening a subscription that demonstrably works
            # would be a change nobody asked for.
            return False
        if not self._events or "All" in self._events:
            return False
        status = getattr(exception, "status", None)
        # Credentials are a different problem with its own budget above.
        return status is not None and status != 401

    def _restart_if_needed(self) -> None:
        wanted = self._union()
        use_all_events = self._wants_all_events(wanted)
        if (
            self._task is not None
            and not self._task.done()
            and wanted == self._events
            and use_all_events == self._using_all_events
            # The order alone is worth a new attach: a channel joining below the
            # others changes it without changing the codes, and the old order
            # can be one the device sends nothing for (#1299, the review of
            # #1300). [All] has no order to change, whether the stream chose it
            # or the user selected it: stream_events sends codes=[All] for any
            # list holding it (the second review of #1300).
            and (
                use_all_events
                or "All" in wanted
                or self._wire_codes() == self._listed_codes
            )
        ):
            self._sync_video_motion_poller()
            return
        self._events = wanted
        self._using_all_events = use_all_events
        # Noted here as well as at the attach, because the task may wait a long
        # time for accepted credentials before it attaches at all.
        self._listed_codes = self._wire_codes()
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if wanted and self._owner is not None:
            self._task = asyncio.create_task(self._async_run())
        self._sync_video_motion_poller()

    def _wants_all_events(self, wanted) -> bool:
        """Whether this request should go out as codes=[All].

        One answer for `_restart_if_needed` and for the stream loop, which has
        to make the same decision from inside the running task when [All]
        itself turns out not to work there (#1202) and cannot restart itself.
        """
        # Before #615, every channel attached with only its own event list.
        # A shared host stream can make that request strictly broader by taking
        # the union across channels. Some Dahua firmware accepts codes=[All]
        # but goes silent on that expanded explicit list. Use All only when
        # sharing actually made the subscription larger than every individual
        # channel's previous request shape; otherwise keep existing behaviour.
        use_all_events = bool(wanted) and len(wanted) > max(
            (len(c.events or ()) for c in self.coordinators), default=0
        )
        # A device that refused an explicit list once will refuse the next one, so
        # what it told us outlives a channel being added or removed. Recomputing
        # the heuristic alone would drop the stream back onto a list already known
        # to fail, and the only sign would be the events stopping again.
        use_all_events = use_all_events or self._tried_all_events
        # And the same for a device that has shown it is missing motion on the
        # explicit list, for the same reason: a channel coming or going must not
        # put it back on the list it went quiet on.
        return use_all_events or self._all_events_for_unpushed_motion == "active"

    def _all_events_failed_after_missed_motion(self, received: bool, status) -> bool:
        """Whether [All], asked for because motion was missed, does not work here.

        Two ways to know, both of which would otherwise leave the stream on a
        request that gets nothing at all, which is worse than the list it left:
        the device refused [All] with an HTTP status, or it attached and sent
        nothing, not even the heartbeat. #996's XVRs push smart detection on
        their explicit list and never push VideoMotion; if one of them also
        would not serve [All], moving it there would trade a card for every
        event it was delivering. 401 is credentials, with its own budget.
        """
        if self._all_events_for_unpushed_motion != "active":
            return False
        if not self._using_all_events or received:
            return False
        return status is None or status != 401

    def _go_back_to_the_list(self, why: str) -> bool:
        """Undo the move to [All] from inside the running stream.

        Returns whether the request actually changed, so the caller knows
        whether to go straight back round. Something else may want [All] as
        well -- a widened shared union, or an earlier refusal -- and then
        nothing changes here and the stream carries on as it would have.
        """
        self._all_events_for_unpushed_motion = "failed"
        self._using_all_events = self._wants_all_events(self._events)
        if self._using_all_events:
            return False
        _LOGGER.warning(
            "Event stream for %s %s on codes=[All], asked for because the device "
            "reported motion it never pushed; going back to its own list of %d "
            "codes. The fallback poller is the remaining option for motion",
            self._address,
            why,
            len(self._wire_codes()),
        )
        return True

    def _wire_codes(self) -> list:
        """The codes to ask the device for, which is not the selection.

        A selected code that is only ever derived from another one would
        subscribe to something no device sends, so every source of a selected
        code goes in the request too. `self._events` stays the selection
        itself: the `use_all_events` heuristic above compares it against each
        channel's own list, and widening it there would make a single camera
        that selected one derived code look like a host whose sharing grew
        the request.
        """
        # In the order the lists hold them, lowest channel first, as every
        # version up to 0.9.87 sent them. 0.9.88 began sorting them by name, and
        # some firmware cares. Measured by @TomTer65 on an IPC-HDBW2831E-S-S2
        # (2.800.0000000.15.R, 2020-03-13), the default nine codes for two
        # minutes each, walking past: VideoMotion first brought its Start and
        # Stop twice, AlarmLocal first brought heartbeats and no event (#1299).
        ordered = [
            code
            for channel in sorted(self._by_channel)
            for coordinator in self._by_channel[channel]
            for code in coordinator.events or []
            if code in self._events
        ]
        # A stream with no channel registered still has its selection.
        ordered += sorted(self._events.difference(ordered))
        ordered += [
            raw
            for raw, derived in DERIVES_INTO.items()
            if self._events.intersection(derived)
        ]
        # A dict keeps the first place each one had.
        return list(dict.fromkeys(ordered))

    def _alarm_input_coordinator(self):
        """The coordinator carrying this host's alarm terminals, or None (#1090).

        The lowest channel that found terminals, which is the same rule
        binary_sensor.py uses to decide who owns the entities. Picking the same
        one in both places is what makes routing and entity creation agree: an
        event handed to a coordinator with no sensors on it updates nothing.

        None for every camera and for any recorder that answered no terminals,
        and the caller then keeps the old per-channel behaviour untouched.
        """
        answering = [
            coordinator
            for coordinator in self.coordinators
            if getattr(coordinator, "supports_alarm_inputs", None)
            and coordinator.supports_alarm_inputs()
        ]
        if not answering:
            return None
        return min(answering, key=lambda c: c.get_channel())

    def _wants_the_motion_push_check(self) -> bool:
        """Whether asking this host about missing VideoMotion is worth a request.

        Every one of these has to hold, and each rules out a reason the
        question would be noise:

        * nothing has ever been pushed -- one pushed event proves the device
          can, and no amount of quiet afterwards unproves it;
        * nobody has already turned the poller on, because then the user has
          the fix and a card telling them about it is an insult;
        * somebody selected VideoMotion, so an empty selection stays silent
          rather than being told about a feature they switched off;
        * the device says motion detection is enabled on at least one channel,
          so a camera with motion turned off on the device is not accused of
          failing to report it.
        """
        if self._seen_pushed_video_motion:
            return False
        # A trial in progress is judged on its own budget (#1202), so one
        # begun on the last ordinary check can still be judged.
        spent = (
            self._trial_checks
            if self._all_events_for_unpushed_motion == "active"
            else self._motion_push_checks
        )
        if spent >= MOTION_PUSH_CHECK_LIMIT:
            return False
        coordinators = list(self.coordinators)
        if any(getattr(c, "poll_video_motion", False) for c in coordinators):
            return False
        if not any(set(c.events or []) & {"VideoMotion", "All"} for c in coordinators):
            return False
        return any(
            getattr(c, "is_motion_detection_enabled", None)
            and c.is_motion_detection_enabled()
            for c in coordinators
        )

    async def async_check_video_motion_is_pushed(self) -> None:
        """Raise a card when the device detects motion it is not pushing (#728).

        **The evidence has to be positive, because the read is ambiguous.**
        Measured on a DHI-NVR5464-16P-EI, `getEventIndexes` answers identically
        for a real code with nothing active and for a code it has never heard
        of:

            code=VideoMotion          200  channels[0]=14
            code=CrossLineDetection   200  Error: No Events
            code=NotARealCodeAtAll    200  Error: No Events

        So an empty answer means nothing and is discarded. A **non-empty** one
        is unambiguous: the device is reporting motion on a channel right now,
        and our stream has never once delivered a VideoMotion event. Those two
        facts together are the whole fault, and nothing else produces them.

        That is why this is not a timeout. "No motion for six hours" is what a
        camera pointed at a locked gate reports when it is working perfectly.

        Two reporters have hit this -- @mediarath, who wrote the poller in
        #996 from their own XVR, and a second recorder on #728 -- and neither
        could have found the option, because nothing in the interface connects
        "motion does not work" to a checkbox in the entry's settings.

        The poller is not enabled here. The card names the setting and the user
        decides, because the poller is one request per recorder every two
        seconds and that is not a cost to impose on a guess.

        What does change on its own, once, is how the existing stream asks
        (#1202). On the first proof, a stream on an explicit list is moved to
        codes=[All] and no card is raised: same one connection, no extra
        requests, and the events are filtered back to the selection locally
        exactly as a widened shared union already is. If the next proof comes
        with [All] in use, it did not help, so the request goes back as it was
        and the card goes up. Each step happens at most once per stream.
        """
        if self._seen_pushed_video_motion or any(
            getattr(c, "poll_video_motion", False) for c in self.coordinators
        ):
            # Either the device started pushing or the user turned the poller
            # on. Deleted rather than left standing, so somebody who ticks the
            # box sees the card go rather than wondering whether it worked.
            ir.async_delete_issue(
                self._hass, DOMAIN, ISSUE_MOTION_NOT_PUSHED.format(self._address)
            )
            return
        if not self._wants_the_motion_push_check():
            return
        now = time.monotonic()
        if (
            self._motion_push_checks
            and now - self._motion_push_last_check < MOTION_PUSH_CHECK_INTERVAL_SECONDS
        ):
            return
        self._motion_push_last_check = now
        # Charged to the trial while one is running, so the ordinary budget is
        # not what decides whether a trial can be judged.
        if self._all_events_for_unpushed_motion == "active":
            self._trial_checks += 1
        else:
            self._motion_push_checks += 1

        owner = self._owner
        if owner is None:
            return
        try:
            active = await owner.client.async_get_event_indexes_cgi("VideoMotion")
        except Exception:  # pylint: disable=broad-except
            # A device that will not answer this is not a device accused of
            # anything. Debug only: this runs on the poll, and a warning per
            # hour per host for a question nobody asked for is noise.
            _LOGGER.debug(
                "Could not ask %s whether it is detecting motion",
                self._address,
                exc_info=True,
            )
            return
        # A stream event or an options change may have settled the question
        # while the network read was in flight. Do not raise a stale card.
        if self._seen_pushed_video_motion or any(
            getattr(c, "poll_video_motion", False) for c in self.coordinators
        ):
            ir.async_delete_issue(
                self._hass, DOMAIN, ISSUE_MOTION_NOT_PUSHED.format(self._address)
            )
            return
        if not active:
            return

        channels = ", ".join(str(index) for index in sorted(active))
        # **The free fix before the costly one (#1202).** Some firmware takes an
        # explicit code list, sends heartbeats on it indefinitely, and never
        # sends an event: measured on an IP5M-B1186E, where seven codes went
        # quiet and six did not, and where codes=[All] on the same camera
        # delivered `VideoMotion;action=Start`. The heartbeats are why the
        # refusal fallback never fires there -- `_should_try_all_events` treats
        # a stream that talked as one that took the list -- and they are why
        # every field in the dump looked healthy. This check is the one place
        # with positive proof that the list is not working, so it is the place
        # to act on it.
        #
        # Only a stream on an explicit list for no other reason. One already on
        # [All] (a widened shared union, a refused list, or a user who selected
        # All) has nothing to gain from asking again.
        state = self._all_events_for_unpushed_motion
        if state is None and not self._using_all_events and "All" not in self._events:
            self._all_events_for_unpushed_motion = "active"
            _LOGGER.info(
                "%s reports motion on channel(s) %s but has never pushed a "
                "VideoMotion event on its list of %d codes; asking it for all "
                "events instead before suggesting the fallback poller",
                self._address,
                channels,
                len(self._wire_codes()),
            )
            self._restart_if_needed()
            return
        if state == "active":
            # [All] did not bring one either, so the device does not push
            # VideoMotion however it is asked -- #996's XVR shape. Put the
            # request back the way it was rather than leave it broader for
            # nothing, and fall through to the card it would have had.
            self._all_events_for_unpushed_motion = "failed"
            self._restart_if_needed()

        _LOGGER.info(
            "%s reports motion on channel(s) %s but has never pushed a "
            "VideoMotion event; suggesting the fallback poller",
            self._address,
            channels,
        )
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            ISSUE_MOTION_NOT_PUSHED.format(self._address),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="motion_not_pushed",
            translation_placeholders={
                "address": self._address,
                "channels": channels,
            },
        )

    def _should_poll_video_motion(self) -> bool:
        return bool(self._events & {"All", "VideoMotion"}) and any(
            getattr(coordinator, "poll_video_motion", False)
            for coordinator in self.coordinators
        )

    def _sync_video_motion_poller(self) -> None:
        wanted = self._should_poll_video_motion()
        running = (
            self._video_motion_poll_task is not None
            and not self._video_motion_poll_task.done()
        )
        if wanted and not running:
            self._video_motion_poll_task = asyncio.create_task(
                self._async_poll_video_motion()
            )
        elif not wanted and running:
            self._video_motion_poll_task.cancel()
            self._video_motion_poll_task = None

    async def _async_reconcile_alarm_inputs(self) -> None:
        """Re-read the alarm terminals when the stream re-attaches (#1090).

        The same problem `_async_reconcile_latched_events` solves, with a
        better answer available. These terminals have a real state read --
        `alarm.cgi?action=getInState` returns a bitmask of every active input
        in one request -- so there is no need to infer anything from
        `getEventIndexes`, whose empty answer is ambiguous.

        One request, and only on a host that found terminals, so a camera and
        a recorder without them pay nothing.
        """
        coordinator = self._alarm_input_coordinator()
        if coordinator is None:
            return
        try:
            await coordinator._async_refresh_alarm_input_state()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not re-read the alarm inputs on %s", self._address, exc_info=True
            )

    async def _async_reconcile_latched_events(self) -> None:
        """Ask the device about events still showing as on, and close the dead ones.

        Called when the stream is about to re-attach, which is the only moment a
        Stop can have been lost: the socket was down, the device sent it anyway,
        and nothing was listening.

        **Costs nothing in the ordinary case.** Nothing is usually latched, so
        there is nothing to ask about and no request is made. That matters
        because a failing stream retries often, and this must not add load to a
        device that is already struggling.

        **And asks about one unproven latch sparsely.** An empty answer for a
        code this endpoint has never reported changes nothing, so asking on
        every reconnect is load for no gain. Measured in #1235, on a camera
        dropping its stream about every 30 seconds: two lost CrossLineDetection
        Stops, with IVSRule_2 latched beside them, were asked about 238 times
        each in under three hours, two requests on every reconnect. So the same
        latch is asked about again only after `unproven_latch_recheck_delay`:
        five minutes, doubling per empty answer to an hour.

        Not once and never again. The event can come on again while the stream
        is down, with its Start missed, and the device then reports it: that
        answer is what proves the code, and the Stop lost after it is closed.
        A latch that was never asked about again stayed on for ever. A new
        Start is a new latch and is asked about at once, and a proven code is
        asked about every time.

        The hard part is that `getEventIndexes` cannot be taken at face value.
        Measured on a DHI-NVR5464-16P-EI:

            code=VideoMotion          200  channels[0]=14
            code=CrossLineDetection   200  Error: No Events
            code=NotARealCodeAtAll    200  Error: No Events

        A real code with nothing active and a code the endpoint knows nothing
        about give the **same answer**. So an empty answer is not evidence that
        an event has ended, and clearing on it would switch off a live sensor
        for any code the stream reports and this endpoint does not -- the
        opposite of the bug, and worse.

        So which codes this endpoint actually reports is learned from the device
        rather than assumed, the same way `event_is_momentary` learns what a
        Pulse is. A code is trusted only once it has been seen reported as
        active at least once; until then an empty answer changes nothing.

        That learns itself in the right order. While an event is genuinely on, a
        reconcile sees it reported, records the code as one this endpoint
        covers, and clears nothing. The next time the same code is latched and
        the device does *not* report it, that is a lost Stop and it is closed.
        """
        if self._codes_the_device_reports is None:
            self._codes_the_device_reports = set()

        if self._latches_asked_about is None:
            self._latches_asked_about = {}

        latched: dict = {}
        starts: dict = {}
        for coordinator in self.coordinators:
            events = getattr(coordinator, "latched_event_starts", None)
            if events is None:
                continue
            for code, started in events().items():
                latched.setdefault(code, set()).add(coordinator._channel)
                starts.setdefault(code, set()).add((coordinator._channel, started))

        # Forget what is no longer latched, so this cannot grow without bound.
        for code in list(self._latches_asked_about):
            if code not in latched:
                del self._latches_asked_about[code]
        if not latched:
            return

        for code, channels in sorted(latched.items()):
            this_latch = frozenset(starts[code])
            empty_answers = 0
            remembered = self._latches_asked_about.get(code)
            if remembered is not None and remembered[0] == this_latch:
                empty_answers = remembered[1]
                if (
                    code not in self._codes_the_device_reports
                    and time.monotonic() < remembered[2]
                ):
                    continue
            try:
                observed = await self._owner.client.async_get_event_indexes_cgi(code)
            except Exception as ex:  # pylint: disable=broad-except
                # A device that will not answer tells us nothing, and nothing is
                # what we do about it. This runs on a reconnect, which is
                # frequently a device in trouble.
                _LOGGER.debug(
                    "Could not ask %s which %s events are active: %s",
                    self._address,
                    code,
                    ex,
                )
                continue

            if observed:
                # Proof that this endpoint reports this code. Recorded before
                # the comparison below, so the first genuine activity teaches
                # us and the lost Stop after it can be closed.
                self._codes_the_device_reports.add(code)

            if code not in self._codes_the_device_reports:
                _LOGGER.debug(
                    "%s reported no active %s events, but has never reported any, "
                    "so this is not evidence the event ended",
                    self._address,
                    code,
                )
                empty_answers += 1
                self._latches_asked_about[code] = (
                    this_latch,
                    empty_answers,
                    time.monotonic() + unproven_latch_recheck_delay(empty_answers),
                )
                continue

            for channel in sorted(channels - observed):
                _LOGGER.info(
                    "%s says %s is no longer active on channel %s, so its Stop was "
                    "lost while the event stream was down. Closing it",
                    self._address,
                    code,
                    channel,
                )
                self._dispatch_events(
                    "Code={0};action=Stop;index={1}\r\n".format(code, channel).encode()
                )

    def _motion_poll_has_been_let_in(self) -> bool:
        """Whether the motion poll may send again. Reads dictionaries only.

        The same test the event stream waits on, and for the same reason
        (#729, #1241): once this host has refused credentials to its budget,
        every further signed request renews the lock the device put on this
        address. So the host's count must be clear and the device must have
        accepted the credentials this poll signs with, since the budget was
        last spent.

        Since it was **spent**, not since this loop noticed. The loop sleeps
        for up to a minute, and an account that recovered inside that sleep
        was accepted before the loop woke: measured against a mark taken on
        waking, the recovery was too old to count and the poll stayed paused
        on a camera that was answering (rroller's second review of #1251).
        The mark is the one `async_record_host_auth_refusal` took at the
        transition, read again each time so that a budget spent a second time
        during the wait moves it.
        """
        if host_auth_budget_exhausted(self._address):
            return False
        mark = host_auth_budget_exhausted_mark(self._address)
        if mark is None:
            return True
        owner = self._owner
        return owner is not None and credentials_accepted_since(
            getattr(owner, "client", None), mark
        )

    async def _async_motion_poll_waits_for_credentials(self) -> None:
        """Send nothing from the motion poll until its account is let in again."""
        while not self._motion_poll_has_been_let_in():
            await asyncio.sleep(EVENT_STREAM_AUTH_RECHECK_SECONDS)

    async def _async_poll_video_motion(self) -> None:
        """Synthesize VideoMotion edges from one host-wide state request.

        **What it does when the request fails** (#1182). It used to ask again
        two seconds later whatever had happened, for as long as the option
        was on:

        - Any failure doubles the wait before the next attempt, up to
          `VIDEO_MOTION_POLL_MAX_RETRY_SECONDS`, and the first answer puts it
          back to two seconds.
        - While this host's refusal budget is spent, nothing is sent at all
          until the device has accepted this poll's own credentials again.
          With a password changed on the device, the polls reach the budget
          and stop, the stream stops, and this loop was the one thing left
          offering the refused password, thirty times a minute.
        - The same once the budget **has been** spent since this loop last
          looked, even if it is clear again by now. The loop sleeps between
          attempts, and the count is per address: another entry's account
          being let in clears it and says nothing about this one's. So a
          budget spent and cleared inside one sleep is found by counting how
          often it has been spent, not by asking whether it is (rroller's
          review of #1251).
        - Unless this poll's own account has been accepted since that
          spending, which is the recovery and not a reason to wait. Then it
          carries on without a pause.
        - A task that has only just started asks the same question before it
          sends anything. It has no earlier reading to compare with, and this
          task is cancelled and started again whenever the stream's
          subscription is worked out afresh. Starting from "nothing has
          happened yet" let a restart during a pause send the refused
          credentials at once, when another account had cleared the address
          in the meantime (rroller's third review of #1251). What a pause
          rests on is held per address and per account, not in this task, so
          a new task finds it by looking.

        It never adds to that budget itself. The budget decides when Home
        Assistant asks for new credentials, and a recorder briefly refusing
        a two second poll is not evidence for that. The polls and the stream
        are the judges; this obeys them.
        """
        active: set[int] = set()
        reader = MotionStateReader(self._address)
        failing = False
        failures = 0
        # None is "this task has not looked yet", which no count equals, so
        # the first pass always asks whether its account has been let in.
        exhaustions_seen: int | None = None
        while True:
            if (
                host_auth_budget_exhausted(self._address)
                or host_auth_budget_exhaustions(self._address) != exhaustions_seen
            ):
                if not self._motion_poll_has_been_let_in():
                    _LOGGER.warning(
                        "VideoMotion state polling for %s paused: the device is "
                        "refusing these credentials. It will start again once "
                        "the device accepts them",
                        self._address,
                    )
                    await self._async_motion_poll_waits_for_credentials()
                    _LOGGER.info(
                        "VideoMotion state polling for %s resuming", self._address
                    )
                failures = 0
                exhaustions_seen = host_auth_budget_exhaustions(self._address)
            started = time.monotonic()
            try:
                client = self._owner.client
                observed = await reader.async_read(client)
                for index in sorted(observed - active):
                    self._dispatch_events(
                        f"Code=VideoMotion;action=Start;index={index}\r\n".encode(),
                        video_motion_source="poll",
                    )
                for index in sorted(active - observed):
                    self._dispatch_events(
                        f"Code=VideoMotion;action=Stop;index={index}\r\n".encode(),
                        video_motion_source="poll",
                    )
                active = observed
                if failing:
                    _LOGGER.info(
                        "VideoMotion state polling for %s recovered", self._address
                    )
                failing = False
                failures = 0
                await reader.async_try_rpc2(client, observed)
            except asyncio.CancelledError:
                raise
            except Exception as ex:  # pylint: disable=broad-except
                if not failing:
                    _LOGGER.warning(
                        "VideoMotion state polling for %s failed: %s",
                        self._address,
                        ex,
                    )
                else:
                    _LOGGER.debug(
                        "VideoMotion state polling for %s still failing: %s",
                        self._address,
                        ex,
                    )
                failing = True
                failures += 1
            interval = min(
                VIDEO_MOTION_POLL_MAX_RETRY_SECONDS,
                # Capped before the shift, so a poll that has failed for a
                # week is not computing two to the power of its failures.
                VIDEO_MOTION_POLL_SECONDS * 2 ** min(failures, 16),
            )
            await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))

    async def async_stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._video_motion_poll_task is not None:
            self._video_motion_poll_task.cancel()
            self._video_motion_poll_task = None
        self._by_channel.clear()
        self._owner = None
        self._events = frozenset()
        self._using_all_events = False
        self._refused_since = None

    async def _async_run(self) -> None:
        """Hold the stream open, recycling it the way a single channel used to."""
        if self._refused_since is not None or host_auth_budget_exhausted(self._address):
            # A task started while its credentials stand refused, or on a host
            # whose budget is spent: after the owner moved to another entry's
            # client, after the event list changed, or on the reload after a
            # reauth. It offers nothing until this owner's own account has
            # been let in.
            await self._async_wait_for_accepted_credentials()
            await self._async_reconcile_latched_events()
            await self._async_reconcile_alarm_inputs()
        while True:
            start_time = time.monotonic()
            self._received_data = False
            self._listed_codes = self._wire_codes()
            try:
                await asyncio.wait_for(
                    self._owner.client.stream_events(
                        self.on_receive,
                        ["All"] if self._using_all_events else self._listed_codes,
                        0,
                    ),
                    timeout=jittered(EVENT_STREAM_MAX_LIFETIME_SECONDS),
                )
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                # Two opposite things raise this. The wait_for above fires at
                # EVENT_STREAM_MAX_LIFETIME_SECONDS, which is the deliberate
                # recycle of a stream that has been working. aiohttp's sock_read
                # timeout fires when the socket has delivered nothing for
                # EVENT_STREAM_READ_TIMEOUT_SECONDS -- and ServerTimeoutError is
                # a TimeoutError, so it lands in the same place. Whether anything
                # arrived is what tells them apart.
                if self._received_data:
                    self._failing = False
                    self._consecutive_failures = 0
                    _LOGGER.debug("Recycling event stream for %s", self._address)
                elif self._all_events_failed_after_missed_motion(
                    False, None
                ) and self._go_back_to_the_list("attached and delivered nothing"):
                    continue
                else:
                    self._consecutive_failures += 1
                    if not self._failing:
                        self._failing = True
                        _LOGGER.warning(
                            "Event stream for %s attached but delivered nothing, not "
                            "even the heartbeat it asks for, so no events will arrive "
                            "from it. Some firmware stops matching anything when too "
                            "many event types are subscribed at once: selecting fewer "
                            "event types for this device is the first thing to try.",
                            self._address,
                        )
                    else:
                        _LOGGER.debug("Event stream for %s still silent", self._address)
            except Exception as ex:  # pylint: disable=broad-except
                # Credentials the device is refusing must stop being offered
                # here too, not just on the poll. This stream backs off to at
                # most EVENT_STREAM_MAX_RETRY_SECONDS, which is well inside
                # the half hour a Dahua box locks a source IP for -- so on its
                # own it would keep renewing the lock that #729 is about, and
                # the reauth the coordinator asked for would still be refused.
                #
                # The count is shared with the polls and cleared by any
                # success on this host, so a stream cannot reach the budget
                # while anything here is still authenticating.
                if isinstance(ex, ClientResponseError) and ex.status == 401:
                    refusals = async_record_host_auth_refusal(
                        self._address, "event stream"
                    )
                    if refusals >= MAX_AUTH_REFUSALS:
                        _LOGGER.warning(
                            "Event stream for %s paused: the device refused these credentials %d times. It will start again once the device accepts them, which a successful poll with the same account shows, or once they are re-entered",
                            self._address,
                            refusals,
                        )
                        await self._async_wait_for_accepted_credentials()
                        _LOGGER.info(
                            "Event stream for %s resuming: the device is accepting these credentials again",
                            self._address,
                        )
                        # What every other way round the loop does before it
                        # attaches again. Anything whose Stop was lost while
                        # the host refused us is still on, and the reads that
                        # would have closed it were refused too.
                        await self._async_reconcile_latched_events()
                        await self._async_reconcile_alarm_inputs()
                        continue

                if self._should_try_all_events(ex):
                    # Straight back round rather than through the backoff: this is
                    # not a device in trouble, it is one that wants the request put
                    # a different way, and it has told us so.
                    self._tried_all_events = True
                    self._using_all_events = True
                    _LOGGER.warning(
                        "Event stream for %s refused a list of %d event codes with HTTP %s. Some firmware will not serve a long explicit list; subscribing to all events instead and filtering locally, which does not change which events reach Home Assistant",
                        self._address,
                        len(self._events),
                        getattr(ex, "status", "?"),
                    )
                    continue

                # The reverse of the branch above (#1202): [All] was asked for
                # because motion went missing on the list, and it is [All] the
                # device has now refused. Only a refusal with a status counts --
                # a socket that drops without one says nothing about the request.
                status = getattr(ex, "status", None)
                if (
                    status is not None
                    and self._all_events_failed_after_missed_motion(
                        self._received_data, status
                    )
                    and self._go_back_to_the_list("was refused with HTTP %s" % status)
                ):
                    continue

                # Say it once per outage, not once per retry. Silence was the
                # old behaviour and it is why these failures went unreported;
                # a warning every sixty seconds forever is the other extreme.
                if self._received_data:
                    # It attached and it talked; the socket ending is not this
                    # device refusing contact, so the instant-death counter must
                    # not climb on it.
                    self._consecutive_failures = 0
                else:
                    self._consecutive_failures += 1
                if not self._failing:
                    self._failing = True
                    _LOGGER.warning(
                        "Event stream for %s ended unexpectedly: %s", self._address, ex
                    )
                else:
                    _LOGGER.debug(
                        "Event stream for %s still failing: %s", self._address, ex
                    )
            else:
                self._failing = False
                self._consecutive_failures = 0

            # Timed here, where the socket ended, and not after the reconciles
            # below: they wait on the network, and that wait is not the device
            # holding a stream. Six seconds of it once made a 55 second stream
            # count as one that lasted.
            elapsed = time.monotonic() - start_time

            # Before going back round. A Stop that arrived while the socket was
            # down is gone, and the sensor it belonged to is still on.
            await self._async_reconcile_latched_events()
            await self._async_reconcile_alarm_inputs()

            lived = stream_lifetime(elapsed, self._received_data)
            # Only a stream that talked moves the count. A silent attach is
            # judged by the instant-death backoff above, and says nothing about
            # whether a talking one would have lasted. And only on a host that
            # has held a stream, so firmware that always hangs up early keeps
            # the flat retry.
            if self._received_data:
                if lived >= EVENT_STREAM_HEALTHY_SECONDS:
                    self._held_a_stream = True
                    self._consecutive_short_streams = 0
                elif self._held_a_stream:
                    self._consecutive_short_streams += 1
                    self._short_streams_total += 1
                    self._last_short_stream_at = time.monotonic()
                    if (
                        self._consecutive_short_streams
                        == EVENT_STREAM_SHORT_STREAMS_BEFORE_BACKOFF + 1
                    ):
                        self._say_the_device_keeps_hanging_up()
            retry_in = event_stream_retry_delay(
                lived,
                self._consecutive_failures,
                self._received_data,
                self._consecutive_short_streams,
            )
            if retry_in:
                _LOGGER.debug(
                    "Reconnecting to event stream for %s in %.0fs",
                    self._address,
                    retry_in,
                )
                await asyncio.sleep(retry_in)
            else:
                _LOGGER.debug("Reconnecting to event stream for %s", self._address)

    def _say_the_device_keeps_hanging_up(self) -> None:
        """Say once per run of short streams that the device keeps closing them.

        At warning level, because this is the first thing two owners could have
        seen. On #1235 and #1182 a camera began doing this as its sessions
        filled up, and at Home Assistant's default level the log said nothing.

        The motion poll is named only while it is running. On #1182 the lockout
        followed it three times on one camera; what sets it off isn't known, so
        the advice is to try without it and not that it is the cause.
        """
        now = time.monotonic()
        warned = self._short_streams_warned_at
        level = logging.INFO
        if warned is None or now - warned >= EVENT_STREAM_SHORT_WARNING_REPEAT_SECONDS:
            level = logging.WARNING
            self._short_streams_warned_at = now
        advice = ""
        if self._should_poll_video_motion():
            advice = (
                ". 'Poll ordinary motion state' is on for this device, and one "
                "camera stopped accepting logins a day or two after it was turned "
                "on; if this keeps happening, try turning it off"
            )
        _LOGGER.log(
            level,
            "Event stream for %s has been closed by the device within %ds %d times in a row; waiting longer between reconnects, up to %ds, until a stream lasts. A device can do this when it is running out of login sessions%s",
            self._address,
            EVENT_STREAM_HEALTHY_SECONDS,
            self._consecutive_short_streams,
            EVENT_STREAM_MAX_SHORT_RETRY_SECONDS,
            advice,
        )

    async def _async_wait_for_accepted_credentials(self) -> None:
        """Send nothing until something on this host has been let in again.

        This used to be a `return`: the stream ended, and only a reload started
        another. That was written for a wrong password, where the poll raises
        ConfigEntryAuthFailed, the user re-enters the credentials, and the
        reload brings the stream back. #1235 is the other case. A DH-C4K-P whose
        user table was full answered 401 with no login challenge at all, the
        stream counted three of them on its own and ended, and no reauth was
        ever raised because the credentials were right. The camera recovered,
        the polls succeeded, and the stream stayed gone: two days from the
        refusal to the user reloading the integration, more than a day of it
        with the camera answering every poll.

        So it waits instead, for two things. The host's refusal count must be
        clear, and the device must have answered 2xx to a request carrying
        **the credentials this stream attaches with**, since the stream began
        to wait.

        The second is rroller's review of #1241, in two rounds. The count is
        per address, and any entry's successful poll clears it. Two entries on
        one address can hold different accounts, or the same account with an
        old password in one of them, and the other's poll says nothing about
        this one. Waiting on the count alone, the stream attached again with
        the refused account every time the other entry polled, which is the
        lockout #729 exists to stop being renewed.

        Nor is the owner's own poll finishing the evidence. A poll with
        nothing due, or one answered from the read cache, sends the device
        nothing, and the cache is keyed by user and not by password. So the
        evidence is taken where it happens: the digest exchange records each
        2xx to a request it signed, by device, username and password
        (`_CREDENTIALS_ACCEPTED` in client.py). If the owner changes while the
        stream waits, the new owner is held to the same test.

        The third round found the device that left out. One that answers only
        over RPC2 never completes a digest exchange, so its stream, started
        while the address's budget was spent, waited for ever while its owner
        read the device every poll. An RPC2 login is recorded as well now, and
        so is each answer on the session it opened, against the password the
        session was opened with and only until those credentials are refused.

        An owner that sends the device nothing therefore waits until it does,
        or until its entry is reloaded, which is where a stopped stream was
        left before this.

        #729 is kept whole: with a wrong password no request of that entry's
        is ever answered 2xx, and nothing is sent from here. The wait reads
        dictionaries; it never asks the device.

        `_consecutive_failures` is left as it was, so a stream that is refused
        again on its first attach goes straight back to the longest backoff
        rather than retrying every ten seconds into a device that is full.
        """
        self._waiting_for_credentials = True
        if self._refused_since is None:
            self._refused_since = credentials_acceptance_mark()
        try:
            while not self._owner_has_been_let_in():
                await asyncio.sleep(EVENT_STREAM_AUTH_RECHECK_SECONDS)
            self._refused_since = None
        finally:
            self._waiting_for_credentials = False

    def _owner_has_been_let_in(self) -> bool:
        """Whether the wait above is over. Reads dictionaries only."""
        if host_auth_budget_exhausted(self._address):
            return False
        owner = self._owner
        return owner is not None and credentials_accepted_since(
            getattr(owner, "client", None), self._refused_since
        )

    def on_receive(self, data_bytes: bytes, _channel: int) -> None:
        """Parse once, then hand each event only to the channels that want it."""
        # Before the parse, deliberately: a heartbeat carries no event but is
        # still the device talking, and that is what the retry delay needs to
        # know. A camera sitting quietly with nothing to report is not a camera
        # refusing to attach.
        self._received_data = True

        self._dispatch_events(data_bytes, video_motion_source="stream")

    def _dispatch_events(
        self, data_bytes: bytes, video_motion_source: str | None = None
    ) -> None:
        """Parse and dispatch events without changing stream health state."""

        events = parse_event(data_bytes.decode("utf-8", errors="ignore"))
        if not events:
            return

        for event in events:
            # A multi-channel host may subscribe with codes=[All] to avoid
            # firmware limits on long explicit code lists. Preserve the user's
            # configured selection locally so that broadening the wire-level
            # subscription does not broaden Home Assistant events or entities.
            #
            # Only when the subscription was actually broadened. Otherwise the
            # device is already filtering to the requested codes and this would
            # be a second, redundant filter on the path every existing host
            # takes -- so a single camera and any host whose union did not grow
            # run exactly the code they ran before, rather than code that merely
            # ought to agree with it. A user who selected "All" themselves is
            # asking for everything and is not filtered either.
            #
            # A bare instance defaults to False from the class attribute, so an
            # incompletely built stream takes the old path rather than raising.
            if self._using_all_events and "All" not in self._events:
                code = event.get("Code")
                derives = set(DERIVES_INTO.get(code, ())) & self._events
                if code not in self._events and not derives:
                    continue

            # Recorded before any filtering, deliberately. The question this
            # answers is "does this device push VideoMotion at all", not "did
            # anyone want that one", so a channel nobody configured still
            # counts as evidence that the device is capable of it (#728).
            if video_motion_source == "stream" and event.get("Code") == "VideoMotion":
                self._seen_pushed_video_motion = True

            index = 0
            if "index" in event:
                try:
                    index = int(event["index"])
                except ValueError:
                    index = 0

            # AlarmLocal numbers its `index` from the physical alarm input
            # terminal, not the video channel -- so on a host with a single
            # configured channel it can legitimately be nonzero (e.g. index=1)
            # while that channel is 0. There is no channel to disambiguate
            # when only one is configured, so the index there means something
            # else and must not be used to drop the event. See #231.
            #
            # Guarded on the number of *channels*, not the number of
            # coordinators: two config entries can share one channel (see
            # test_two_entries_on_one_channel_both_get_it), and both must
            # still get the event. Every other event code, and every host
            # with more than one channel configured, keeps the existing
            # per-index filtering below untouched: a channel nobody
            # configured must stay silent.
            # A recorder's alarm terminals are not its cameras (#1090).
            # `AlarmLocal`'s index is the position in the box's own `Alarm[]`
            # table -- measured, by making unwired inputs read active -- so
            # dispatching it through `_by_channel` below delivers terminal 4 to
            # whichever camera happens to be channel 4. On the recorder here
            # that lit a safety sensor belonging to a camera pointed at a rear
            # lane, which has no alarm terminal at all.
            #
            # Gated on a coordinator having found terminals at setup, not on
            # `is_recorder_host()` being true now. The device class can be
            # answered on a later poll and flip that flag, but the entity set
            # is decided at setup, so routing on the live flag would send
            # events to host sensors that do not exist.
            alarm_host = self._alarm_input_coordinator()
            if event.get("Code") == "AlarmLocal" and alarm_host is not None:
                try:
                    alarm_host.handle_event(dict(event))
                except Exception:  # pylint: disable=broad-except
                    # Same reach as every other handler in this loop (#706):
                    # an unguarded raise here leaves the read loop and takes
                    # every camera's events down until the retry reconnects.
                    _LOGGER.warning(
                        "Unhandled error while handling a %s event from %s; "
                        "the event is dropped and the stream continues",
                        event.get("Code", "?"),
                        self._address,
                        exc_info=True,
                    )
                continue

            # An access controller spells the same event `_AlarmLocal_`
            # (#1121, a DHI-ASI7214S-W: index 3 is its exit button and index 4
            # the door contact). Its index is an input as well, so with one
            # channel configured it met the per-channel filter below, matched
            # nothing, and never reached the event bus. Only this branch
            # takes the second spelling: the recorder branch above routes to
            # sensors built from a recorder's `Alarm[]` table, which is
            # measured for `AlarmLocal` alone.
            if (
                event.get("Code") in ALARM_INPUT_EVENT_CODES
                and len(self._by_channel) == 1
            ):
                for coordinator in next(iter(self._by_channel.values())):
                    try:
                        coordinator.handle_event(dict(event))
                    except Exception:  # pylint: disable=broad-except
                        # Same reach as the guard below (#706): this stream is
                        # shared by every channel on the host, and
                        # stream_events wraps its call to on_receive in
                        # try/finally with no handler, so an unguarded
                        # exception here would take every camera on the
                        # device down until the retry reconnects, not just
                        # drop this one event.
                        #
                        # The index is deliberately not logged as a channel:
                        # for AlarmLocal it is the alarm input, which is the
                        # whole reason this branch exists.
                        _LOGGER.warning(
                            "Unhandled error while handling a %s event from %s; "
                            "the event is dropped and the stream continues",
                            event.get("Code", "?"),
                            self._address,
                            exc_info=True,
                        )
                continue

            # A channel nobody has configured stays silent, exactly as it did
            # when every coordinator discarded it.
            for coordinator in self._by_channel.get(index, ()):
                if event.get("Code") == "VideoMotion":
                    polling = getattr(coordinator, "poll_video_motion", False)
                    # Polling is authoritative only for coordinators that opted
                    # into it. This prevents a partial pushed Start with no Stop
                    # from leaving their motion sensor on forever, while other
                    # channels retain the original event-stream behaviour.
                    if (video_motion_source == "stream" and polling) or (
                        video_motion_source == "poll" and not polling
                    ):
                        continue
                try:
                    coordinator.handle_event(dict(event))
                except Exception:  # pylint: disable=broad-except
                    # This stream is shared by every channel on the host, and
                    # stream_events wraps its call to on_receive in try/finally
                    # with no handler -- so an exception here does not just lose
                    # this event, it leaves the read loop and takes events for
                    # every camera on the device down until the retry
                    # reconnects. One malformed payload did exactly that (#475).
                    #
                    # Per coordinator rather than per event, so a channel whose
                    # handler fails does not rob the other channels of an event
                    # they could have handled.
                    _LOGGER.warning(
                        "Unhandled error while handling a %s event from %s on channel %s; "
                        "the event is dropped and the stream continues",
                        event.get("Code", "?"),
                        self._address,
                        index,
                        exc_info=True,
                    )


# address -> DahuaHostEventStream
_HOST_STREAMS: Dict[str, DahuaHostEventStream] = {}


def _host_stream(hass: HomeAssistant, address: str) -> DahuaHostEventStream:
    address = normalize_address(address)
    stream = _HOST_STREAMS.get(address)
    if stream is None:
        stream = _HOST_STREAMS[address] = DahuaHostEventStream(hass, address)
    return stream


@callback
def async_alarm_input_carrier(address: str):
    """The coordinator carrying this host's alarm terminals, or None (#1090).

    The same answer `_union` and the `AlarmLocal` dispatch above act on, under
    a name the rest of the package can use. The retry that asks a silent box
    about its terminals again has to know whether another channel already found
    them, because adopting them on a lower channel afterwards moves the carrier
    away from the coordinator the entities were created on and the events stop
    reaching them.

    One function for the two readers that work on the host: the `AlarmLocal`
    dispatch and that retry. binary_sensor.py applies the same rule over one
    entry's coordinators, which is the same set unless two entries share an
    address.

    None before any channel has registered, which is the add flow and the first
    moments of setup, and None for every camera and every recorder with no
    terminals.
    """
    stream = _HOST_STREAMS.get(normalize_address(address))
    if stream is None:
        return None
    return stream._alarm_input_coordinator()


@callback
def async_refresh_host_subscription(address: str) -> None:
    """Re-attach this host's event stream if what it should carry has changed.

    `_union` is recomputed on registration and nowhere else, so a capability
    found on a later poll that widens the subscription does not reach the
    stream by itself. The alarm terminals are that case: `AlarmLocal` is added
    for a carrier, and a box where no channel selected the code was not
    subscribed to the one thing those sensors are built from.

    Nothing at all when this host has no stream. A channel with no events
    selected never registers one, and creating one here would leave a stream
    with no coordinator to attach for.
    """
    stream = _HOST_STREAMS.get(normalize_address(address))
    if stream is not None:
        stream._restart_if_needed()


async def _release_host_stream(coordinator) -> None:
    address = normalize_address(coordinator.get_address())
    stream = _HOST_STREAMS.get(address)
    if stream is None:
        return
    if await stream.unregister(coordinator):
        _HOST_STREAMS.pop(address, None)
