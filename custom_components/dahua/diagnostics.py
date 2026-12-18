"""Diagnostics support for Dahua.

Most bug reports against this integration arrive as a screenshot of one log line.
The dump below is meant to answer, without a round trip, the questions that are
actually asked: what did the device report it can do, what is the coordinator's
last error, and - on an NVR - how many other config entries are competing for the
same host.

Nothing here talks to the device. It only reports state the integration already
holds, so it is safe to pull when the device is unreachable, which is exactly
when someone will pull it.
"""

import logging
import re
import time
from hashlib import sha256
from typing import Any, Callable, Mapping

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceEntry

_LOGGER: logging.Logger = logging.getLogger(__package__)

from . import dahua_utils, entry_coordinators, request_tally
from .const import (
    CONF_ADDRESS,
    CONF_AUTO_DETECT_CHANNEL,
    CONF_SNAPSHOT_CHANNEL_FROM_ZERO,
    CONF_CHANNEL,
    CONF_PASSWORD,
    CONF_USERNAME,
    DOMAIN,
)

# Redacted by key, everywhere they appear.
#
# The serial number is in here deliberately. When a device does not report one,
# the integration derives it as md5("{address}_{rtsp_port}_{username}_{password}")
# - see the fallback branches in client.py. Publishing that hash next to the
# address and RTSP port, which are not secret, would make an offline dictionary
# attack on the password straightforward. There is no reliable way to tell from
# outside which devices took the fallback, so the serial is always withheld and
# `serial_fingerprint` is offered instead.
TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    "unique_id",
    "serialNumber",
    "serial_number",
}


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    """Call an accessor, returning `default` if it raises.

    Several accessors dereference `coordinator.data`, which is None until the
    first successful refresh, and `get_serial_number()` reads an attribute that
    is only assigned during capability detection. A diagnostics handler that
    raises returns HTTP 500 with no explanation, so nothing here may propagate.
    """
    try:
        return fn()
    except Exception:  # pylint: disable=broad-except
        return default


def _serial_fingerprint(coordinator) -> str | None:
    """A stable, non-reversible stand-in for the serial number.

    Keeps the one property that matters for support - which entries belong to
    the same physical device - without publishing the serial itself.
    """
    serial = _safe(coordinator.get_serial_number)
    if not serial:
        return None
    return sha256(str(serial).encode("utf-8")).hexdigest()[:12]


def _entry_block(config_entry: ConfigEntry) -> dict[str, Any]:
    # Imported here rather than at module scope: __init__ imports this module's
    # siblings, and a top-level import would be circular.
    from . import (
        get_configured_events,
        get_configured_scan_interval,
        get_configured_use_https,
    )

    return {
        "entry_id": config_entry.entry_id,
        "version": config_entry.version,
        "source": config_entry.source,
        "state": str(config_entry.state),
        "disabled_by": str(config_entry.disabled_by),
        "data": async_redact_data(dict(config_entry.data), TO_REDACT),
        "options": dict(config_entry.options),
        # The *effective* values, after options override entry data. Users
        # routinely report the value they set rather than the one in force.
        #
        # Named "entry level" rather than "resolved", because since #827 an
        # entry owns many channels and each may carry its own event list. This
        # is the list a channel falls back to, not the list any channel is
        # necessarily using. What a channel actually subscribes to is
        # channels[].events.configured, which is the field #728 has been asked
        # for three times, so the two must not be confusable.
        #
        # use_https and the scan interval below are entry wide for real: no
        # subentry carries either, so "resolved" is honest for them.
        "entry_level_events": get_configured_events(config_entry),
        "resolved_use_https": get_configured_use_https(config_entry),
        "resolved_scan_interval_seconds": _safe(
            lambda: get_configured_scan_interval(config_entry).total_seconds()
        ),
    }


def _coordinator_block(coordinator) -> dict[str, Any]:
    last_success = getattr(coordinator, "last_update_success_time", None)
    exception = getattr(coordinator, "last_exception", None)
    data = coordinator.data or {}

    return {
        "initialized": coordinator.initialized,
        "last_update_success": coordinator.last_update_success,
        "last_update_success_time": last_success.isoformat() if last_success else None,
        "last_exception_type": type(exception).__name__ if exception else None,
        "last_exception": str(exception) if exception else None,
        "update_interval_seconds": _safe(
            lambda: coordinator.update_interval.total_seconds()
        ),
        "platforms": list(coordinator.platforms),
        "data_key_count": len(data),
        # Keys only, never values. Which keys the device returned is what decides
        # whether an entity exists; the values are camera configuration noise.
        "data_keys": sorted(data),
    }


def _device_block(coordinator, config_entry: ConfigEntry) -> dict[str, Any]:
    return {
        "model": _safe(coordinator.get_model),
        # On an NVR channel the line above is the recorder. This is the
        # camera actually on the channel, or None when it did not say.
        "channel_model": _safe(coordinator.get_channel_model),
        # What the device calls itself: VTO on a doorbell, NVR on a recorder,
        # "" when it does not implement getDeviceClass. Doorbell capabilities
        # are still decided mostly by the model name, so this is how we find
        # out what the rebadges nobody has measured actually report.
        "device_class": getattr(coordinator, "_device_class", None),
        # Whether the line above is an answer. An empty device_class means
        # either "this device does not implement getDeviceClass", which is
        # settled, or "the call has not been answered yet and the poll is still
        # asking" -- which is what this PR adds, and the two read identically
        # without this. The rebadged doorbells are exactly the devices the field
        # above exists to learn about, so a dump that cannot tell a device that
        # declines from one still being asked is the dump that cannot answer the
        # question.
        "device_class_unanswered": getattr(
            coordinator, "_device_class_unanswered", None
        ),
        "machine_name": getattr(coordinator, "machine_name", None),
        "name": _safe(coordinator.get_device_name),
        "firmware": _safe(coordinator.get_firmware_version),
        "build_date": _safe(coordinator.get_build_date),
        "serial_fingerprint": _serial_fingerprint(coordinator),
        "serial_is_derived_from_credentials": getattr(
            coordinator.client, "identity_derived_from_credentials", None
        ),
        # Which identity questions the device refused, and with what status.
        # A model of "Generic RTSP" or a firmware of "1.0" is not a device, it
        # is this integration inventing an answer because magicBox.cgi returned
        # an HTTP error, and until now nothing recorded which call or why
        # (#583, #728, #767).
        "identity_fallbacks": dict(
            getattr(coordinator.client, "_identity_fallbacks", {}) or {}
        ),
        "channel_index": _safe(coordinator.get_channel),
        "channel_number": _safe(coordinator.get_channel_number),
        # The stream's number is above; this is the still's. They differ on a
        # device that numbers snapshot.cgi and RTSP differently (#1151), and
        # "the thumbnail shows a different camera from the live view" is only
        # answerable with both of them in front of you.
        # The lambda matters: the dump is built around whatever coordinator it
        # is handed, and a stand-in that predates this accessor would raise on
        # the attribute itself, outside _safe, and take the whole dump with it.
        "snapshot_channel": _safe(lambda: coordinator.get_snapshot_channel()),
        # Read the way the coordinator reads it. This option is per channel
        # since #895, so taking it from the entry's options reports the wrong
        # value for a merged recorder whose channel sets its own -- next to the
        # two numbers it is here to explain.
        "auto_detect_channel": _safe(
            lambda: coordinator.channel_option(CONF_AUTO_DETECT_CHANNEL, True),
            config_entry.options.get(CONF_AUTO_DETECT_CHANNEL, True),
        ),
        # Whether the owner has said this device numbers its stills from zero
        # while its stream counts from one. Off means the still follows the
        # stream, which is what every unmeasured device does (#1151). Read the
        # way the coordinator reads it, per channel, for the reason above.
        "snapshot_channel_from_zero": _safe(
            lambda: coordinator.channel_option(CONF_SNAPSHOT_CHANNEL_FROM_ZERO, False),
            config_entry.options.get(CONF_SNAPSHOT_CHANNEL_FROM_ZERO, False),
        ),
        # What the numbering probe concluded. It decides channel_number where
        # the auto-detect option above is on. It deliberately does NOT decide
        # snapshot_channel: a snapshot answering on channel 0 cannot tell
        # genuine zero-based numbering from channel 0 aliasing channel 1, so
        # the still is split from the stream only by the option above (#1151).
        # True means the device answered a snapshot on
        # channel 0, False means it answered with a status saying no, and
        # None means it never answered and the numbering was left alone.
        #
        # The third case is the one worth being able to see. Before #735 a
        # timeout counted as a no, and entries that timed out renumbered
        # themselves one channel high while their neighbours did not (#724).
        # Reading channel_number on its own could never show that; reading it
        # beside this can.
        "device_is_zero_indexed": _zero_indexed(coordinator),
        "max_streams": _safe(coordinator.get_max_streams),
        "profile_mode": _safe(coordinator.get_profile_mode),
        # Both were assumed once and are resolved from the device now. Index 0
        # is the infrared emitter on dual light models, and some of those put
        # the white light's brightness on NearLight rather than MiddleLight,
        # so a wrong answer here is a control that moves nothing visible
        # (#570, #647).
        "illuminator_light_index": _safe(coordinator.get_illuminator_index),
        "illuminator_brightness_bank": _safe(coordinator.get_illuminator_bank),
    }


def _zero_indexed(coordinator):
    """Whether this device was found to number its channels from zero.

    None when nothing was concluded, which is a real state and not a missing
    value: a device that did not answer the probe leaves the numbering as it
    was rather than guessing.
    """
    from .host import device_numbers_channels_from_zero

    device = _safe(lambda: coordinator.client.device_key)
    if device is None:
        return None
    return device_numbers_channels_from_zero(device)


def _capabilities_block(coordinator) -> dict[str, Any]:
    """What the device was probed to support, and what its model name implies.

    Together these decide which entities exist, so "why do I have no siren
    entity" is answerable from this block alone.
    """
    from .coordinator import MAX_CAPABILITY_RETRIES

    probed = {
        name.lstrip("_").removeprefix("supports_"): getattr(coordinator, name)
        for name in vars(coordinator)
        if name.startswith("_supports_")
    }
    derived = {
        "is_doorbell": _safe(coordinator.is_doorbell),
        "is_amcrest_doorbell": _safe(coordinator.is_amcrest_doorbell),
        "is_flood_light": _safe(coordinator.is_flood_light),
        "supports_siren": _safe(coordinator.supports_siren),
        "supports_siren_sources": _safe(
            lambda: coordinator.get_siren_detection_sources(), []
        ),
        "supports_security_light": _safe(coordinator.supports_security_light),
        # Beside the sources, not inside them. A source and a failure can both
        # be true at once, and #942 is that case: a siren claimed by
        # ProductDefinition whose control method the device says it lacks.
        "supports_siren_failures": _safe(
            lambda: coordinator.get_siren_detection_failures(), []
        ),
        "supports_security_light_sources": _safe(
            lambda: coordinator.get_security_light_detection_sources(), []
        ),
        "supports_security_light_failures": _safe(
            lambda: coordinator.get_security_light_detection_failures(), []
        ),
        "supports_infrared_light": _safe(coordinator.supports_infrared_light),
        "supports_illuminator": _safe(coordinator.supports_illuminator),
        "supports_smart_motion_amcrest": _safe(
            coordinator.supports_smart_motion_detection_amcrest
        ),
    }
    return {
        "probed": probed,
        "derived_from_model": derived,
        # Which picture adjustments this channel reported at setup, which is
        # the whole reason its number entities exist or do not. A device that
        # refuses the table gets none, so an empty list here beside a
        # `video_color` entry in `refusals` below is the answer to "where did
        # my brightness slider go" (#1006).
        "video_color_fields": _safe(
            lambda: sorted(getattr(coordinator, "_video_color_fields", None) or ()), []
        ),
        # The same answer for the two families ported from the Intelbras fork.
        # A refused VideoInOptions read is recorded under `day_night_color`
        # (the probe that owns the table), and a refused VideoWidget read under
        # `video_widget`; an empty list here beside one of those entries is the
        # answer to "where did my WDR/exposure/overlay control go".
        "image_option_fields": _safe(
            lambda: sorted(getattr(coordinator, "_image_option_fields", None) or ()), []
        ),
        "video_widget_fields": _safe(
            lambda: sorted(getattr(coordinator, "_video_widget_fields", None) or ()), []
        ),
        # Why each probe that failed did. A status is the device
        # answering, and a 400 for a config table is it saying it does
        # not serve that table, which is a fact about the model. No
        # status means it did not answer, which is a fact about that
        # moment only. "supports x = False" cannot tell them apart.
        "refusals": dict(getattr(coordinator, "_probe_refusals", {})),
        # How many times each unanswered question has been asked again since
        # setup, against the budget. A capability sitting at the budget with
        # `answered` false in `refusals` above is a device that was asked and
        # stayed silent, which is a different report from one that was never
        # asked at all -- and from outside the log there was no way to tell
        # those apart (#1057).
        "capability_retries": dict(
            getattr(coordinator, "_capability_retries", None) or {}
        ),
        "capability_retry_budget": MAX_CAPABILITY_RETRIES,
    }


def _client_block(coordinator, config_entry: ConfigEntry) -> dict[str, Any]:
    client = coordinator.client
    return {
        # _base carries no credentials; the RTSP URL does, so it is described
        # rather than emitted. async_redact_data works by key and would not
        # touch a password interpolated into a URL value.
        "base_url": getattr(client, "_base", None),
        "address_as_client_sees_it": getattr(client, "_address", None),
        "address_as_entry_stores_it": config_entry.data.get(CONF_ADDRESS),
        "port": getattr(client, "_port", None),
        "rtsp_port": getattr(client, "_rtsp_port", None),
        "use_https": getattr(client, "_use_https", None),
        # Boolean only. The digest state holds the challenge nonce and the
        # response, which is derived from the password.
        "digest_challenge_cached": bool(getattr(client, "_digest_state", None)),
        # Which scheme the device asked for, not what it was given. Firmware
        # old enough to predate digest on the CGI interface answers with a
        # Basic challenge, and until #733 that read as a wrong password (#583).
        # A name, never a credential.
        "auth_scheme": (getattr(client, "_digest_state", None) or {}).get(
            "scheme", "digest"
        ),
        "rpc2_session_active": getattr(client, "_rpc2_session_instance", None)
        is not None,
        "rtsp_url_shape": (
            "rtsp://REDACTED:REDACTED@{address}:{rtsp_port}"
            "/cam/realmonitor?channel={channel_number}&subtype=0"
        ),
    }


def _subscribed_as(stream) -> list:
    """The code list the device was actually asked for.

    Falls back to the selection for anything that is not a real stream: the
    dump must never raise, and it is collected when something is already wrong.
    """
    if getattr(stream, "_using_all_events", False):
        return ["All"]
    wire = getattr(stream, "_wire_codes", None)
    if callable(wire):
        codes = wire()
    else:
        codes = sorted(getattr(stream, "_events", ()) or ())
    # stream_events sends codes=[All] for any list holding All, so a user who
    # selected it alongside other codes was asked for [All] and nothing else
    # (the review of #1300).
    return ["All"] if "All" in codes else codes


def _minutes_since(moment) -> int | str:
    """Whole minutes since a monotonic reading, or "never" if there is none."""
    if moment is None:
        return "never"
    return int((time.monotonic() - moment) // 60)


def _stream_block(coordinator) -> dict[str, Any]:
    """The state of the event stream that actually exists.

    #615 moved the stream off the coordinator and onto one shared
    `DahuaHostEventStream` per address, because an NVR with eleven channels was
    holding eleven identical streams and throwing ten copies of every event away.
    `coordinator._event_task` has been initialised to None and never assigned since,
    so `stream_task_running` has reported False for every device on every version
    since. That is worse than missing: on #728 it reads as the cause.

    What is reported instead is the shared stream, and it is chosen to separate the
    two failures that issue has been conflating:

      task_running false                  nothing is attached at all
      task_running true, received_data
        false, failing true               the device is refusing the attach
      task_running true, received_data
        true, and events.active_count 0   events arrive and dispatch drops them

    Only names and counts. The stream holds coordinators and a client, none of which
    belongs in a public paste.
    """
    from . import _HOST_STREAMS

    address = getattr(coordinator, "_address", None)
    stream = _HOST_STREAMS.get(address)
    if stream is None:
        # Not an error. No configured events means no stream is started.
        return {"registered": False}

    task = getattr(stream, "_task", None)
    by_channel = getattr(stream, "_by_channel", {}) or {}
    return {
        "registered": True,
        "task_running": bool(task) and not task.done(),
        # The union of what the channels on this host selected. A code missing
        # here cannot arrive, whatever one channel has configured.
        "attached_events": sorted(getattr(stream, "_events", ()) or ()),
        # And what was put on the wire, which is not always the same list.
        # Sharing one stream makes the request the union across channels, and
        # some firmware answers codes=[All] but goes silent on a long explicit
        # list, so a union wider than any single channel's own selection is sent
        # as [All] and filtered again locally. Reporting only the union then
        # described a request the device never received, which is the field
        # somebody would have to reconcile against a packet capture to doubt.
        #
        # The second way the two diverge is #1121: a selected code that is only
        # ever derived from another one has its sources added to the request by
        # `_wire_codes`, so somebody who ticked DoorbellPressed is asked for
        # four codes. Asked of the stream rather than re-derived here, because
        # a second copy of that rule would go stale the moment the map gains a
        # key, and this field exists to be reconciled against a capture.
        "subscribed_as": _subscribed_as(stream),
        # Why a stream with no widened union and no refusal is on [All] (#1202):
        # "active" when proof of missed motion moved it there, "failed" once
        # [All] did not bring a VideoMotion either, which is the dump saying the
        # fallback poller is the remaining answer. "untouched" when neither
        # happened, as a string because every value in this block is a plain
        # scalar or list (test_no_coordinator_or_client_object_is_published).
        # Without it a single camera reporting `subscribed_as: ["All"]` would
        # have nothing in the dump to account for it.
        "all_events_for_unpushed_motion": (
            getattr(stream, "_all_events_for_unpushed_motion", None) or "untouched"
        ),
        "received_data": bool(getattr(stream, "_received_data", False)),
        # Streams in a row that talked and then ended inside a minute (#1235).
        # Above 3 the reconnects are being spaced out.
        "short_streams_in_a_row": getattr(stream, "_consecutive_short_streams", 0),
        # The same since the stream was set up, because the run above returns to
        # 0 once the device recovers (#1182).
        "short_streams_total": getattr(stream, "_short_streams_total", 0),
        "minutes_since_last_short_stream": _minutes_since(
            getattr(stream, "_last_short_stream_at", None)
        ),
        # Short streams are only counted once one has lasted a minute, so a 0
        # above with this false is a device that has never held one.
        "has_held_a_stream": bool(getattr(stream, "_held_a_stream", False)),
        "last_attach_failed": bool(getattr(stream, "_failing", False)),
        "consecutive_failures": getattr(stream, "_consecutive_failures", 0),
        # The task is still running while it waits, so task_running alone no
        # longer tells a paused stream from a working one (#1235).
        "waiting_for_credentials": bool(
            getattr(stream, "_waiting_for_credentials", False)
        ),
        # The stream borrows one channel's client. If that entry is unloaded the
        # stream moves, so knowing whether this entry is the one lending it explains
        # why a reload of a different channel disturbed this one.
        "this_entry_owns_it": getattr(stream, "_owner", None) is coordinator,
        "channels_registered": sorted(by_channel),
        "coordinators_registered": sum(len(group) for group in by_channel.values()),
    }


def _stream_is_carrying_anything(stream) -> bool:
    """Whether this host stream is a transport or just an object that exists.

    A channel that joined, or a task that is running. Either is enough: the
    task is what attaches, and a channel registering is what starts it, so a
    stream between those two states is still this entry's transport.
    """
    task = getattr(stream, "_task", None)
    if task is not None and not task.done():
        return True
    return bool(getattr(stream, "_by_channel", None) or {})


def _dhip_listener_has_given_up(task) -> bool:
    """Whether the doorbell listener task has ended rather than being between
    attempts.

    A doorbell whose port 5000 is refused hands its events to the CGI stream
    and this task returns (#1187). The task object stays on the coordinator
    afterwards, so testing that it exists would name the transport the device
    used to have for the rest of the session, which is what this field was
    added to stop doing (#813).

    Only an explicit `True` counts as ended. Much of the suite hands this a
    stand-in whose `done()` answers something truthy that is not a bool, and a
    listener between two attempts is sleeping rather than finished, so anything
    short of a clear yes is read as still running.
    """
    done = getattr(task, "done", None)
    if not callable(done):
        return False
    try:
        return done() is True
    except Exception:  # pylint: disable=broad-except
        return False


def _transport(coordinator, rpc2_poll: Mapping[str, Any]) -> str | None:
    """Which transport is carrying this entry's events.

    Three exist and a dump named none of them. The order is the order the code decides
    in: a doorbell takes the VTO listener and never registers a CGI stream, a device
    whose `eventManager.cgi` is absent falls through to the RPC2 poll inside the stream's
    own task, and everything else uses the CGI stream.

    The same listener now also carries a monitor that serves no HTTP (#949), which is
    not a doorbell and would be misreported as one. Named apart, because the question a
    dump is asked here is which socket is carrying events and why, and "vto_listener" on
    a device with no doorbell reads as a bug in the dump rather than as the answer.
    """
    vto_task = getattr(coordinator, "_vto_task", None)
    if vto_task is not None and not _dhip_listener_has_given_up(vto_task):
        if getattr(coordinator, "_rpc2_over_dhip", False):
            return "dhip_listener"
        return "vto_listener"
    if rpc2_poll.get("used"):
        return "rpc2_poll"
    from . import _HOST_STREAMS

    stream = _HOST_STREAMS.get(getattr(coordinator, "_address", None))
    if stream is not None and _stream_is_carrying_anything(stream):
        return "cgi_stream"
    # Nothing is carrying events. Not a fault: no codes were selected, or the
    # device has none to send.
    #
    # Judged on whether a channel actually joined rather than on the entry in
    # `_HOST_STREAMS` existing, because the poll builds that object every time
    # it asks `async_check_video_motion_is_pushed` a question. An indoor monitor
    # with no camera subscribes to nothing and starts no task, and reporting it
    # as `cgi_stream` named a transport that had never attached -- which is the
    # thing #813 added this field to stop doing.
    return None


def _rpc2_poll_block(coordinator) -> dict[str, Any]:
    """The state of the *other* event transport.

    #780 added an RPC2 event poller for devices that serve no CGI event stream at all,
    and a diagnostics dump said nothing whatsoever about it. So on a device using it,
    every event field in the dump described a transport that was not in use, and a
    reporter whose events had stopped could not tell a dead poller from a quiet camera.

    `used` says the poller has run for this host in this process, which is what
    distinguishes the two transports. Whether it is running *now* is `used` together
    with `stream.task_running`, since the poll runs inside that same task, and
    `last_cycle_age_seconds` is the live signal: a poller that described itself and then
    died has a `used` of True and an age that keeps growing.
    """
    from .client import _HOST_RPC2_EVENT_POLL, _HOST_RPC2_EVENT_STATE

    address = getattr(coordinator, "_address", None)
    described = _HOST_RPC2_EVENT_POLL.get(address)
    if described is None:
        return {"used": False}

    last_cycle = described.get("last_cycle")
    return {
        "used": True,
        # getEventIndexes takes one code at a time, so this is also the request count
        # per cycle and the reason a long list polls slowly.
        "polled_code_count": described.get("code_count"),
        "cycle_seconds": described.get("cycle_seconds"),
        "eased_cycle_seconds": described.get("eased_cycle_seconds"),
        "idle_after_seconds": described.get("idle_after_seconds"),
        "eased_off": bool(described.get("eased_off")),
        # None means it described itself and has not completed a cycle since, which on a
        # working poller should never be the case for long.
        "last_cycle_age_seconds": (
            round(time.monotonic() - last_cycle, 1) if last_cycle else None
        ),
        # What the poller currently holds active, and therefore what it still owes a
        # Stop for. A code stuck in here is a sensor stuck on.
        "active": sorted(
            "%s-%s" % (code, index)
            for code, index in _HOST_RPC2_EVENT_STATE.get(address, ()) or ()
        ),
    }


def _listener_counts(coordinator) -> dict[str, Any]:
    """Each event key and how many listeners it holds.

    Keys are "<EventName>-<channel>". Two things are read off this, and until
    #944 it could only answer the first:

    * which channel the subscriptions are on, because listeners on `...-3` while
      the device's events arrive with index 0 is the channel-offset bug;
    * whether a key has *gained* listeners, which is this codebase's own
      recurring bug shape and the leading explanation for a doorbell that fires
      twice per press only after Home Assistant has been up a while.

    It used to be `sorted(self._dahua_event_listeners)`, the key names alone, so
    a key with two listeners printed exactly like a key with one. The reporter on
    #944 was sent to this field on the understanding that a duplicate would show
    up in it. It could not.

    **No count here is wrong on its own.** More than one entity may legitimately
    want the same event, and on a doorbell more than one does: the "Button
    Pressed" binary sensor and the "Doorbell" event entity both subscribe to
    `DoorbellPressed`, so a healthy VTO reports 2 for it. The number is evidence
    only when it is compared against the same entry's dump taken shortly after a
    restart. A key that read 2 then and reads 3 now is the accumulation; a key
    that reads 2 in both is the entity set.

    Sorted, because a dump is read by eye and diffed against another dump, and
    the field it replaces was sorted.

    Never raises. A count that cannot be taken is reported as None rather than
    as a number nobody measured, because this is the dump somebody is asked for
    once everything else has already gone wrong.
    """
    listeners_by_key = getattr(coordinator, "_dahua_event_listeners", None) or {}
    counts: dict[str, Any] = {}
    try:
        items = sorted(listeners_by_key.items())
    except Exception:  # pylint: disable=broad-except
        return counts
    for key, listeners in items:
        try:
            counts[key] = len(listeners)
        except TypeError:
            counts[key] = None
    return counts


def _events_block(coordinator) -> dict[str, Any]:
    now = int(time.time())
    timestamps = getattr(coordinator, "_dahua_event_timestamp", {}) or {}
    vto_task = getattr(coordinator, "_vto_task", None)
    rpc2_poll = _rpc2_poll_block(coordinator)

    return {
        "configured": _safe(coordinator.get_event_list, []),
        # Which of the three transports is carrying events, named once so nobody has to
        # infer it from the blocks below. A doorbell uses the VTO listener, a device
        # with no CGI event path uses the RPC2 poll, and everything else uses the
        # shared CGI stream.
        "transport": _transport(coordinator, rpc2_poll),
        # The shared per-host stream, not the coordinator attribute that has been
        # dead since #615. See _stream_block.
        "stream": _stream_block(coordinator),
        "rpc2_poll": rpc2_poll,
        "vto_task_running": bool(vto_task) and not vto_task.done(),
        "vto_client_connected": getattr(coordinator, "_vto_client", None) is not None,
        # Each "<EventName>-<channel>" and how many listeners it holds. See
        # _listener_counts for why the count is there and the names alone are
        # not enough.
        "listener_keys": _listener_counts(coordinator),
        # The same keys, for events that arrived and found no listener there.
        # Counted rather than logged because the failure is a non-event: the
        # dispatch continues, the event still reaches the HA bus, and only the
        # sensor stays where it was. A reporter watching the bus sees events
        # arriving and a sensor that never moves, and has had no way to tell
        # that apart from a device that stopped sending.
        "arrived_with_no_listener": dict(
            getattr(coordinator, "_events_without_listener", None) or {}
        ),
        # Ages, not epochs. A motion event 21600 seconds old is a binary sensor
        # that has been on for six hours because no Stop action ever arrived.
        "timestamp_age_seconds": {
            key: (now - value) if value else None for key, value in timestamps.items()
        },
        "active_count": sum(1 for value in timestamps.values() if value),
        # The last few events as they arrived, with their shape intact and their
        # contents cut down. This is the thing reporters are asked for over and
        # over, by hand, with a curl command: which Code the device sent, and
        # which field carries the state, the direction or the object type.
        #
        # It publishes strictly less than the raw events people currently paste
        # into public issues themselves. Field names survive, because that is
        # almost always the question; a number plate, a card number or a person's
        # name does not.
        "recent": _recent_events_block(coordinator, now),
        # And the newest of each code, which is the one that survives a flood.
        # `recent` is chronological, so on a device sending MDResult eight
        # times a second it holds eight seconds of that and nothing else: a
        # reporter asked for a dump after pressing a doorbell had no press in
        # it. Measured on a VTO2000A, where one press was gone within thirty
        # seconds.
        "latest_by_code": _latest_by_code_block(coordinator, now),
    }


def _recent_events_block(coordinator, now: int) -> list[dict[str, Any]]:
    """The remembered events, redacted and aged."""
    remembered = list(getattr(coordinator, "_recent_events", None) or ())
    out = []
    for row in remembered:
        captured = row.get("seconds_ago_at_capture") or now
        out.append(
            {
                "seconds_ago": max(0, now - captured),
                "event": _safe(
                    lambda: dahua_utils.summarise_event(row.get("event")), {}
                ),
            }
        )
    return out


def _latest_by_code_block(coordinator, now: int) -> dict[str, Any]:
    """The most recent event of each code, redacted and aged like `recent`.

    Same rows and the same redaction, so nothing is published here that
    `recent` would not publish. The difference is only which events survive:
    this one keeps the rare code a reporter was asked about instead of the
    common one that arrived most recently.
    """
    latest = getattr(coordinator, "_latest_event_by_code", None) or {}
    out = {}
    for code, row in sorted(latest.items()):
        captured = row.get("seconds_ago_at_capture") or now
        out[code] = {
            "seconds_ago": max(0, now - captured),
            "event": _safe(lambda: dahua_utils.summarise_event(row.get("event")), {}),
        }
    return out


def _rpc2_key_of(client) -> Any:
    """The key this client's shared RPC2 state is really filed under.

    Asked of the client, because rebuilding it here is what broke. This block
    spelled it out as `(address, username)`, and #665 put the port into the
    device key (`_device_key` gives "address:port") so that two boxes behind one
    IP are not one device. The writer changed and this reader did not, so the
    lookup stopped matching anything and five fields have reported the healthy
    answer for every device since: `rpc2_session_open` False,
    `rpc2_session_refcount` 0, `rpc2_keepalive_running` False,
    `rpc2_ruled_out_for_host` False and `rpc2_tables_refused` empty.

    That is the worst way for a dump to fail, because each of those is also what
    a healthy device reports, so nothing in a dump looked wrong.

    The fallback is for the doubles: most of the suite's clients are a
    SimpleNamespace with `device_key` and no `_rpc2_key`, and a dump that raises
    on one is worse than a field that reads empty.
    """
    ask = getattr(client, "_rpc2_key", None)
    if callable(ask):
        try:
            return ask()
        except Exception:  # pragma: no cover - a double that cannot answer
            pass
    return (
        getattr(client, "device_key", None),
        getattr(client, "_username", None),
    )


def _host_block(
    hass: HomeAssistant, coordinator, config_entry: ConfigEntry
) -> dict[str, Any]:
    """Per-host contention, which is invisible from a single entry today.

    An NVR gets one config entry per channel, so a report titled "my camera
    keeps dropping out" is often the sixth of eleven entries against one host.
    """
    from . import (
        _HOST_CONNECTORS,
        _HOST_FAILURES,
        MAX_AUTH_REFUSALS,
        normalize_address,
    )
    from .host import _HOST_UPTIME_STATE
    from .client import (
        _HOST_LIMITS,
        _HOST_RPC2,
        _HOST_RPC2_UNAVAILABLE,
        _HOST_RPC2_WRITES_UNSAFE,
        _RPC2_TABLE_UNAVAILABLE,
        MAX_CONCURRENT_REQUESTS_PER_HOST,
    )

    address = config_entry.data.get(CONF_ADDRESS)
    client_address = getattr(coordinator.client, "_address", address)
    holder = _HOST_CONNECTORS.get(address)
    limiter = getattr(coordinator.client, "_host_limit", None)

    siblings = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.data.get(CONF_ADDRESS) == address
    ]

    rpc2_key = _rpc2_key_of(coordinator.client)
    rpc2 = _HOST_RPC2.get(rpc2_key)

    # Absent until something fails, so an empty dict is the healthy answer and
    # every read below is a .get on it.
    failures = _HOST_FAILURES.get(normalize_address(address) if address else "", {})

    # Same shape: absent until the first uptime read, and every field below is
    # a .get on it.
    uptime = _HOST_UPTIME_STATE.get(client_address or address or "", {})

    return {
        # What this device has been asked, by name, over the last ten minutes
        # and the last hour (#603). Names and counts only: see request_tally.py.
        "requests": request_tally.summary(getattr(coordinator.client, "_device", None)),
        # Presence only, never the session id -- the same rule the digest state
        # is reported under.
        "rpc2_session_open": rpc2 is not None,
        "rpc2_session_refcount": rpc2.refs if rpc2 is not None else 0,
        "rpc2_keepalive_running": bool(
            rpc2 is not None
            and rpc2.keepalive is not None
            and not rpc2.keepalive.done()
        ),
        "rpc2_ruled_out_for_host": rpc2_key in _HOST_RPC2_UNAVAILABLE,
        # Whether this device has been latched out of every config write over
        # RPC2. `_rpc2_fallback_write` sends a whole table and then reads it
        # back, and a host that drops a setting even from a complete table is
        # put here and never written over RPC2 again, because it will do it
        # again. Right, and silent: it is said once in a warning, at the moment
        # it happens, and after that every write on that device reports the
        # refusal the CGI gave, which is the same thing a device that simply
        # declined the write reports.
        #
        # That matters most on exactly the device the fallback was written for.
        # A camera whose CGI answers cannot be read (#1176) has nowhere else to
        # write, so this latch is the difference between "writes work" and "no
        # setting on this camera can ever be changed", and nothing in a dump
        # said which one you were looking at.
        #
        # Keyed by DEVICE, not by `_rpc2_key()`: a username belongs to a
        # session, not to a config table. Asked of the client for the reason in
        # `_rpc2_key_of` above, rather than rebuilt here, which is the mistake
        # that cost five fields in #665.
        "rpc2_writes_unsafe_for_device": getattr(coordinator.client, "device_key", None)
        in _HOST_RPC2_WRITES_UNSAFE,
        # Which config tables this device answered and declined. Recorded
        # already, never reported, and it is the more useful half: a refusal
        # names a thing this model will not do, and that is what the
        # model-name guessing in #570, #676 and #690 exists to work around.
        "rpc2_tables_refused": sorted(
            table for key, table in _RPC2_TABLE_UNAVAILABLE if key == rpc2_key
        ),
        # Whether this host's reboot detection is running, and what it has
        # seen. A device that refuses magicBox.getUpTime is asked once and then
        # left alone (#1039), which is right -- the refusal used to cost most
        # of the integration's login traffic on a recorder -- and it silently
        # switches the feature off: the generation stays 0 for the life of the
        # entry, so the illuminator never restores a camera's pre-override
        # lighting scheme after a reboot.
        #
        # Nothing surfaced that. The latch lives in memory, the refusal is
        # logged at debug, and the feature simply does not run, which is the
        # shape of the bug in #1039 and the reason it took a code read rather
        # than a dump to find.
        "reboot_detection_unsupported": bool(uptime.get("unsupported", False)),
        # 0 means "no reboot seen since Home Assistant started", which on a
        # host with the line above true is not the same claim at all.
        "reboot_generation": int(uptime.get("generation", 0)),
        # The device's own last answer, in whatever unit it reports, or None
        # where it has never answered one. A reboot is inferred from this
        # going backwards, so a host that reports the same number every poll
        # is the other way this can quietly do nothing.
        "host_uptime_last": uptime.get("uptime"),
        "host_uptime_read": bool(uptime.get("last_read", 0)),
        "address": address,
        # Why everything on this host may have stopped asking. Recorded since
        # the budget was introduced and never reported, and once a doorbell
        # listener gives up on it (this PR) the dump needs it: a spent budget
        # leaves `vto_task_running` false and `vto_client_connected` false,
        # which is exactly what a listener that never started looks like.
        #
        # Counted per source, so the breakdown is the useful half. Twelve
        # channels at one each is a recorder having a moment and recovers on the
        # next poll; one source at three is a password that is wrong, and the
        # highest single source is what spends the host's budget.
        #
        # Source names only -- an entry id or "vto listener". No credential, and
        # no username, which the digest state is reported under the same rule.
        "auth_refusals": failures.get("auth_refusals", 0),
        "auth_refusals_by_source": dict(
            failures.get("auth_refusals_by_source", {}) or {}
        ),
        "auth_refusal_budget": MAX_AUTH_REFUSALS,
        "auth_budget_spent": failures.get("auth_refusals", 0) >= MAX_AUTH_REFUSALS,
        # The other half of the same store, for the "my camera keeps dropping
        # out" reports: a run of plain failures rather than refusals, and when
        # it started. Cleared together by the first success.
        "consecutive_failures": failures.get("consecutive", 0),
        "failing_since": (int(failures["since"]) if failures.get("since") else None),
        "connector_refcount": holder[1] if holder else None,
        "connector_closed": holder[0].closed if holder else None,
        # If these two registries disagree - for example one key with a trailing
        # slash and one without - a single device is holding two pools.
        "connector_registry_keys": sorted(_HOST_CONNECTORS),
        "limiter_registry_keys": sorted(_HOST_LIMITS),
        "client_key_matches_connector_key": client_address == address,
        "max_concurrent_requests_per_host": MAX_CONCURRENT_REQUESTS_PER_HOST,
        "limiter_free_slots": getattr(limiter, "_value", None),
        "limiter_locked": _safe(limiter.locked) if limiter else None,
        "sibling_entry_count": len(siblings),
        "sibling_entries": [
            {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "channel": entry.data.get(CONF_CHANNEL, 0),
                "state": str(entry.state),
                "is_this_entry": entry.entry_id == config_entry.entry_id,
            }
            for entry in siblings
        ],
        "total_dahua_entries": len(hass.config_entries.async_entries(DOMAIN)),
    }


def _active_issues(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Our own repair issues.

    Home Assistant appends its own `issues` block, but for non-persistent issues
    it emits only the id, so it does not say what the issue was.
    """
    registry = ir.async_get(hass)
    return [
        {
            "issue_id": issue.issue_id,
            "translation_key": issue.translation_key,
            "severity": str(issue.severity),
            "is_fixable": issue.is_fixable,
            "active": issue.active,
            "created": issue.created.isoformat() if issue.created else None,
            "translation_placeholders": issue.translation_placeholders,
        }
        for (domain, _), issue in registry.issues.items()
        if domain == DOMAIN
    ]


# "table.Encode[2].ExtraFormat[1].Video.Compression" -> (2, 1)
_SUB_STREAM_CODEC = re.compile(
    r"table\.Encode\[(\d+)\]\.ExtraFormat\[(\d+)\]\.Video\.Compression$"
)
_MAIN_STREAM_CODEC = "table.Encode[{0}].MainFormat[0].Video.Compression"


async def _async_encode_table(coordinator) -> dict:
    """The Encode table, or {} if the device will not serve it.

    Read once per dump and shared by every channel: it is a whole-table read
    covering the host. Measured on a DHI-NVR5464-16P-EI at 2530 keys, which is
    why only the video compression values below are reported and not the table.
    """
    try:
        return await coordinator.client.async_get_config("Encode")
    except Exception as exception:  # pylint: disable=broad-except
        _LOGGER.debug("Could not read Encode for diagnostics", exc_info=exception)
        return {}


def _streams_block(coordinator, encode: dict) -> dict:
    """Which codec each of this channel's streams carries.

    The single most reported fault in this integration is a camera that shows a
    still image and never a moving one, which is H.265 almost every time:
    #236, #244, #257, #262 and #272 among others, and HomeKit will not play it
    at all. Home Assistant's own ONVIF integration sidesteps it by skipping any
    profile that is not H264.

    Nothing here can fix it -- the remedy is on the device, under Video >
    Encode -- but a dump that names the codec answers the question instead of
    starting a conversation about it.

    Deliberately not a warning or a repair card. H.265 is not universally
    broken: it depends on the player, and the same recorder can serve a working
    H.264 sub stream beside an unplayable H.265 main one. Saying "your stream
    will not work" would be wrong often enough to be worse than saying nothing.
    """
    channel = coordinator.get_channel()
    if not encode:
        # Said rather than left blank. An absent codec and a codec nobody
        # looked for read the same in a dump, and this one is worth telling
        # apart: a recorder that refuses Encode is itself a finding.
        return {"read": False, "why": "the device did not serve the Encode table"}

    main = encode.get(_MAIN_STREAM_CODEC.format(channel))
    subs = {}
    for key, value in encode.items():
        match = _SUB_STREAM_CODEC.match(str(key))
        if match and int(match.group(1)) == channel:
            subs[int(match.group(2))] = value

    carried = [codec for codec in [main, *subs.values()] if codec]
    return {
        "read": True,
        "main": main,
        "sub": [subs[index] for index in sorted(subs)],
        # One boolean, because it is the question somebody reading a report
        # about a stream that will not play actually has.
        "h265_anywhere": any("265" in str(codec) for codec in carried),
        # And the narrower one that is not a matter of taste: H.265 with no
        # audio track cannot be given to a browser at all, because there is no
        # H.264 producer for it and no audio for the transcoder to convert.
        # This is the condition the repair card is raised on.
        "webrtc_cannot_play_main": dahua_utils.webrtc_cannot_play(
            dahua_utils.parse_stream_codecs(encode, channel)
        ),
    }


def _ivs_channel_block(coordinator) -> dict:
    """Rule discovery and unmatched events for one channel."""
    return {
        "discovery": getattr(coordinator, "_ivs_discovery_diagnostics", {}),
        "unmatched_event_counts": dict(
            getattr(coordinator, "_ivs_unmatched_counts", {})
        ),
        "last_unmatched_event": getattr(coordinator, "_ivs_last_unmatched", None),
    }


def _ivs_block(config_entry) -> dict:
    """Keep the all-channel IVS summary at the top level."""
    return {
        str(channel): _ivs_channel_block(coordinator)
        for channel, coordinator in entry_coordinators(config_entry).items()
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> Mapping[str, Any]:
    """Return diagnostics for a config entry.

    An entry can own several channels since #827, so `channels` is the
    authoritative part for a recorder: one block per channel, in channel order.

    The per channel keys are also kept at the top level, describing the first
    channel. That is not tidy, and it is deliberate: every existing support
    thread, every consumer and a good deal of this repo's own test suite reads
    `result["capabilities"]` and friends, and a debug dump is the wrong place to
    trade somebody's muscle memory for elegance. For a single camera, which is
    most installs, the two are the same thing.
    """
    coordinators = [
        c for _channel, c in sorted(entry_coordinators(config_entry).items())
    ]
    if not coordinators:
        # Asked for an entry that failed to set up. Say so rather than raising,
        # because this is the dump somebody attaches to explain exactly that.
        return {
            "entry": _entry_block(config_entry),
            "channels": [],
            "ivs": {},
            "note": "this entry has no channels set up, so there is nothing to "
            "report about the device",
            "active_issues": _active_issues(hass),
        }

    def channel_block(coordinator):
        return {
            "channel": coordinator.get_channel(),
            "streams": _streams_block(coordinator, encode),
            "coordinator": _coordinator_block(coordinator),
            "device": _device_block(coordinator, config_entry),
            "capabilities": _capabilities_block(coordinator),
            "client": _client_block(coordinator, config_entry),
            "events": _events_block(coordinator),
            "ivs": _ivs_channel_block(coordinator),
        }

    first = coordinators[0]
    # One whole-table read for the host, shared by every channel's block.
    encode = await _async_encode_table(first)
    return {
        "entry": _entry_block(config_entry),
        "channel_count": len(coordinators),
        "channels": [channel_block(c) for c in coordinators],
        # The first channel, repeated. See the docstring.
        "coordinator": _coordinator_block(first),
        "device": _device_block(first, config_entry),
        "capabilities": _capabilities_block(first),
        "client": _client_block(first, config_entry),
        "events": _events_block(first),
        "streams": _streams_block(first, encode),
        "ivs": _ivs_block(config_entry),
        # Host wide, so it is reported once however many channels there are.
        "host": _host_block(hass, first, config_entry),
        "active_issues": _active_issues(hass),
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, config_entry: ConfigEntry, device: DeviceEntry
) -> Mapping[str, Any]:
    """Return diagnostics for a device.

    One config entry is one device here, so the content is the same. This exists
    so the download button also appears on the device page, which is where
    support threads send people.

    `device.identifiers` is deliberately not emitted: it contains the serial
    number.
    """
    diagnostics = dict(await async_get_config_entry_diagnostics(hass, config_entry))
    diagnostics["device_registry"] = {
        "name": device.name,
        "name_by_user": device.name_by_user,
        "model": device.model,
        "manufacturer": device.manufacturer,
        "sw_version": device.sw_version,
        "area_id": device.area_id,
        "disabled_by": str(device.disabled_by),
        "entry_type": str(device.entry_type),
    }
    return diagnostics
