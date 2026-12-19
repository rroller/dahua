"""
Custom integration to integrate Dahua cameras with Home Assistant.
"""

import asyncio
import logging

# Patched as `dahua_module.time` by test_uptime_reboot_detection.py, which is
# the only reader left after the host and coordinator moves, so it stays a name
# on this module.
import time  # noqa: F401  pylint: disable=unused-import

from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP

# Kept for the same reason as the two blocks further down, and marked the same
# way: each of these was a public name of this package before the host and
# coordinator moves, so something may still reach it as
# `custom_components.dahua.<name>`. This module itself no longer uses them.
from . import dahua_utils  # noqa: F401  pylint: disable=unused-import
from .client import (  # noqa: F401  pylint: disable=unused-import
    _HOST_RPC2_EVENT_POLL,
    _HOST_RPC2_EVENT_STATE,
    DahuaClient,
    clear_host_cache,
)
from .ivs import (  # noqa: F401  pylint: disable=unused-import
    ivs_rules_for_channel,
    ivs_rule_index,
)

from .const import (
    CONF_ACCEPT_H265,
    CONF_ADDRESS,
    CONF_CHANNEL,
    CONF_EVENTS,
    CONF_LABELS,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_RTSP_PORT,
    CONF_REQUIRE_REPORTED_SERIAL,
    CONF_USERNAME,
    CONF_USE_HTTPS,
    DEFAULT_EVENTS,
    DOMAIN,
    PLATFORMS,
    STARTUP_MESSAGE,
)
from .dahua_utils import parse_event  # noqa: F401  pylint: disable=unused-import
from .deterrence import (  # noqa: F401  pylint: disable=unused-import
    product_definition_supports_security_light,
    product_definition_supports_siren,
    siren_definition_failure_reason,
    security_light_definition_failure_reason,
)
from .illuminator_restore import (  # noqa: F401  pylint: disable=unused-import
    IlluminatorRestoreStore,
)
from .vto import DahuaVTOClient  # noqa: F401  pylint: disable=unused-import

# Imported back rather than left behind. Every one of these was a public
# name of this package: platforms, entity.py, diagnostics and a good part of
# the test suite reach them as `custom_components.dahua.<name>`, and the
# state among them is shared by identity, not by value. Re-importing keeps
# all of that working, so the move is a move and nothing else.
from .host import (  # noqa: F401  pylint: disable=unused-import
    DERIVES_INTO,
    DahuaHostEventStream,
    EVENT_RECONCILE_MAX_RECHECK_SECONDS,
    EVENT_RECONCILE_RECHECK_SECONDS,
    EVENT_STREAM_HEALTHY_SECONDS,
    EVENT_STREAM_JITTER,
    EVENT_STREAM_MAX_LIFETIME_SECONDS,
    EVENT_STREAM_MAX_RETRY_SECONDS,
    EVENT_STREAM_RETRY_SECONDS,
    EVENT_STREAM_SHORT_RETRY_SECONDS,
    EVENT_STREAM_SHORT_STREAMS_BEFORE_BACKOFF,
    EVENT_STREAM_MAX_SHORT_RETRY_SECONDS,
    HOST_UPTIME_DEDUPE_SECONDS,
    HTTPS_PROBE_MIN_INTERVAL,
    ISSUE_HTTP_DEAD_HTTPS_AVAILABLE,
    ISSUE_MOTION_NOT_PUSHED,
    ISSUE_UNREACHABLE,
    MAX_AUTH_REFUSALS,
    MAX_BACKOFF_DOUBLINGS,
    SSL_CONTEXT,
    UNREACHABLE_AFTER_FAILURES,
    _CAPABILITY_REFUSALS_REPORTED,
    _HOST_CHANNEL_BASE,
    _HOST_CHANNEL_BASE_LOCKS,
    _HOST_CONNECTORS,
    _HOST_FAILURES,
    _HOST_NETWORK_IDENTITY,
    _HOST_NETWORK_IDENTITY_LOCKS,
    _HOST_STREAMS,
    _HOST_UPTIME_LOCKS,
    _HOST_UPTIME_STATE,
    _SYNTHESISED_UNIQUE_ID,
    _acquire_connector,
    _async_evaluate_host,
    _async_get_host_uptime_generation,
    _async_probe_tcp,
    _async_probe_tls,
    _entries_for_address,
    _host_stream,
    _release_connector,
    _release_host_stream,
    async_alarm_input_carrier,
    async_device_is_zero_indexed,
    async_host_is_unreachable,
    async_network_identity,
    async_record_host_auth_refusal,
    async_record_host_failure,
    async_record_host_success,
    async_refresh_host_subscription,
    device_numbers_channels_from_zero,
    event_stream_retry_delay,
    is_synthesised_identity,
    jittered,
    normalize_address,
    stream_lifetime,
)

# Imported back rather than left behind. Every one of these was a public
# name of this package: platforms, entity.py, diagnostics and a good part of
# the test suite reach them as `custom_components.dahua.<name>`, and the
# state among them is shared by identity, not by value. Re-importing keeps
# all of that working, so the move is a move and nothing else.
from .coordinator import (  # noqa: F401  pylint: disable=unused-import
    CAPABILITY_REFUSED,
    DAY_NIGHT_NAMES,
    DOORBELL_KNOWN_QUIET_STATES,
    DOORBELL_MODEL_QUIET_STATES,
    DOORBELL_RINGING_STATES,
    CALL_BUTTON_BY_INDEX,
    CALL_BUTTON_EVENTS,
    DOORBELL_STATE_EVENTS,
    DOOR_CONTACT_STATUSES,
    DahuaDataUpdateCoordinator,
    ExposureModeTransport,
    FAILURES_BEFORE_BACKOFF,
    GENERIC_DEVICE_TYPES,
    LIGHT_BRIGHTNESS_BANKS,
    MAX_LIGHTING_V2_LIGHTS,
    POLL_BACKOFF_CAP,
    PROBE_FAILED,
    PROBE_REFUSED,
    PULSE_STATE_CODES,
    RECENT_EVENT_COUNT,
    SMART_MOTION_ROW,
    VIDEO_COLOR_FIELDS,
    WHITE_LIGHT,
    active_profile_index,
    alarm_input_event_code,
    alarm_input_index,
    day_night_color_name,
    day_night_mode_name,
    describe_update_failure,
    call_button_index,
    door_index,
    door_status_is_contact,
    door_status_is_relay,
    doorbell_state,
    event_payload,
    exposure_anti_flicker_option,
    exposure_compensation_value,
    exposure_compensation_is_applicable,
    exposure_mode_option,
    exposure_mode_options,
    exposure_mode_value,
    legacy_exposure_mode_option,
    failure_backoff,
    get_configured_scan_interval,
    illuminator_brightness_bank,
    illuminator_light_index,
    image_option_fields,
    infrared_profile,
    is_onvif_channel,
    model_name,
    remote_device_model,
    remote_device_protocol,
    smart_motion_row_indices,
    video_color_fields,
    video_widget_fields,
    vto_retry_state,
)

WHITE_LIGHT_SCHEME = "WhiteMode"


def device_by_identifier(registry, identifier: tuple, entry_id: str):
    """This config entry's device holding `identifier`, or None.

    `device_registry.async_get_device` is deprecated. Home Assistant reports
    every call and says it will stop working in 2027.8:

        calls `device_registry.async_get_device`, which is deprecated because
        device identifiers and connections are no longer unique across config
        entries; use `async_get_device_by_identifier` ... instead

    Every place this integration asked that question meant "the device of this
    entry", so the replacement is also the more accurate answer: the old call
    resolves a shared identifier by preferring a matching domain and then falls
    back to the first match, which on two entries for one recorder could be the
    other entry's device.

    One caller does not mean that: `migrate.py` asks whether anybody at all
    already holds an identifier it is about to write, which is
    `devices_with_identifier` below. Narrowing that one to this entry would
    have dropped a check, so it is kept as it was.

    The fallback keeps the 2026.8.0 minimum in `hacs.json` working, and is the
    behaviour every caller has today. Delete it, and this helper with it, once
    the minimum is past the release that added the replacement.
    """
    by_identifier = getattr(registry, "async_get_device_by_identifier", None)
    if by_identifier is None:
        held = registry.async_get_device(identifiers={identifier})
        return held if held is not None and entry_id in held.config_entries else None
    return by_identifier(identifier, entry_id)


def devices_with_identifier(registry, identifier: tuple) -> list:
    """Every device holding `identifier`, whichever config entry owns it.

    The other half of the deprecation above, for the one question that really
    is about every entry: `migrate.py` checks that a serial it is about to
    write onto a device is not already somebody else's, and an entry scoped
    answer would say no when the answer is yes.

    A list rather than one device, because that is also what the question
    needs. `async_get_device` resolved several matches down to one by
    preferring a matching domain and then taking the first, so a conflict could
    be hidden behind the device being moved; every match is now seen.
    """
    get_devices = getattr(registry, "async_get_devices", None)
    if get_devices is None:
        held = registry.async_get_device(identifiers={identifier})
        return [held] if held is not None else []
    return list(get_devices(identifiers={identifier}))


def scheme_blocking_white_light(data: dict, channel: int, profile_mode):
    """The LightingScheme mode stopping the white light, or None if nothing is.

    Writing the right Lighting_V2 row is not always enough. On Smart Dual Light
    cameras a separate setting decides which emitter the camera is willing to
    use, and while it reads AIMode or InfraredMode the white light stays off
    whatever is written -- the value is stored, Home Assistant reports the light
    on, and nothing lights up. Measured on a DH-IPC-HFW3449E-S-IL in #647.

    Returns None when the device reports no scheme at all, which is every camera
    that predates this: absent is not blocking.
    """
    mode = data.get(
        "table.LightingScheme[{0}][{1}].LightingMode".format(channel, profile_mode)
    )
    if mode is None or mode == WHITE_LIGHT_SCHEME:
        return None
    return mode


_LOGGER: logging.Logger = logging.getLogger(__package__)

# The startup banner is logged once per Home Assistant run. It used to be guarded
# by whether hass.data[DOMAIN] existed, which is gone now that runtime state
# lives on the entry.
_STARTUP_LOGGED = False

# What an entry carries at runtime: the channels it owns, keyed by channel index.
#
# One member today, because a recorder is one config entry per channel. It is a
# mapping so that an entry can own several, which is what #827 needs and the
# reason removing a 64 channel NVR currently takes 64 deletions.
#
# Lazily evaluated, so naming DahuaDataUpdateCoordinator before it is defined is
# fine.
type DahuaConfigEntry = ConfigEntry[dict[int, "DahuaDataUpdateCoordinator"]]


def entry_coordinators(entry: DahuaConfigEntry) -> dict:
    """The channels this entry owns, keyed by channel index.

    `runtime_data` is Home Assistant's own place for this, and it deletes the
    attribute when an entry unloads, so an unloaded entry has none rather than an
    empty one. Callers that run during teardown, or against an entry whose setup
    failed, get an empty mapping instead of an AttributeError.
    """
    return getattr(entry, "runtime_data", None) or {}


def entry_coordinator(entry: DahuaConfigEntry) -> "DahuaDataUpdateCoordinator":
    """The single coordinator this entry owns.

    Raises when the entry is not set up. Platforms are only ever asked to set up
    an entry whose runtime data is already in place, so absence there is a bug
    worth hearing about rather than something to paper over with None.

    A named function rather than `next(iter(...))` spread across nine platforms,
    so that #827 has one place to come back to when an entry owns more than one.
    """
    channels = entry_coordinators(entry)
    if not channels:
        raise KeyError("Dahua entry %s has no coordinator" % entry.entry_id)
    return next(iter(channels.values()))


def get_configured_events(entry: ConfigEntry) -> list:
    """Returns the events this entry subscribes to. Never None.

    Options win when present, so the subscription can be changed after setup,
    and an empty selection there is honoured because the user chose it. The
    setup-time value in `data` is honoured the same way, empty included.

    Neither present is a different thing, and it used to return None. That is
    reachable by an entry old enough to predate the setting, and None is not a
    list: `binary_sensor.async_setup_entry` iterates this without a guard, so
    the whole platform raised TypeError and the device got **no binary sensors
    at all** -- while `async_start_event_listener` quietly skipped the stream
    because it does guard, so no events either, and nothing in the log tying the
    two together. DEFAULT_EVENTS is what such an entry would be created with
    today.
    """
    if CONF_EVENTS in entry.options:
        return list(entry.options[CONF_EVENTS] or [])
    if CONF_EVENTS in entry.data:
        return list(entry.data[CONF_EVENTS] or [])
    return list(DEFAULT_EVENTS)


def h265_was_accepted(entry: ConfigEntry | None) -> bool:
    """Whether this entry's owner said H.265 plays fine for them (#1138).

    @billjes has five channels on H.265 with no audio track and live view
    working in every browser he uses, so the card was describing a problem he
    does not have and there was no way to put it down: a fixable issue offers
    its flow rather than an Ignore, and submitting the flow with nothing
    ticked changed nothing and left the card standing.

    Deliberately not a channel list. The card is about whether a viewer's
    browser can decode H.265, which is a property of the browsers rather than
    of any one channel, so a sixth channel going the same way is not news to
    somebody who has already said this.
    """
    if entry is None:
        return False
    return bool(entry.options.get(CONF_ACCEPT_H265))


def get_configured_use_https(entry: ConfigEntry):
    """Whether this entry forces HTTPS.

    None means "decide from the port", which is what the client did before the
    option existed: HTTPS only on 443. An unticked box must keep that, so it
    reads as None rather than False.
    """
    return True if entry.data.get(CONF_USE_HTTPS) else None


# The connection belongs to the device, not to the channel, and every writer
# after setup -- reauth, reconfigure, the HTTPS repair, the discovery heal --
# updates `entry.data`. A merged recorder's coordinators are built from subentry
# data, and each subentry kept its own copy from the add flow, so the entry's
# values are overlaid in channel_configs. Without that, the reload after a
# successful reauth rebuilt every coordinator from the stale copy: the new
# password was accepted, written to the entry, and then ignored, so reauth
# started again forever and the device accumulated failed logins it locks out for.
CONNECTION_KEYS = (
    CONF_ADDRESS,
    CONF_PORT,
    CONF_RTSP_PORT,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_USE_HTTPS,
)


def subentries_share_one_connection(configs: list) -> bool:
    """Whether these channel configs all describe the same device.

    A merged recorder's subentries all carry the connection they were added
    with. The old address-only migration could merge two devices that share an
    address on different ports into one entry, though, and that entry's
    subentries disagree about the connection. Only one can be enforced, and
    enforcing the entry's would point the other device's channels and entities
    at the wrong box, so an entry like that keeps each channel's own.
    """
    seen = {
        tuple((key, config.get(key)) for key in CONNECTION_KEYS) for config in configs
    }
    return len(seen) <= 1


def channel_configs(entry: DahuaConfigEntry) -> list:
    """(subentry_id, config) for every channel this entry owns.

    A merged recorder keeps one subentry per channel (#827). An entry with no
    subentries is a single camera, or a recorder channel that predates the merge,
    and its own `data` is that one channel -- so both shapes come out of here the
    same way and setup has one path rather than two.

    Sorted by channel so that runtime_data, and therefore every platform's
    entities, comes out in channel order rather than in whatever order the
    subentries happen to be stored.

    The channel comes back as an int even where it was stored as a string. The
    add flow wrote it as a string for extra channels and left it absent for the
    first, so both shapes are in the wild, and `runtime_data` is keyed on it:
    "3" and 3 are the same channel and two different keys.

    One channel is returned once. Two subentries claiming the same channel would
    otherwise each get a coordinator, only one of which ends up in
    `runtime_data` -- leaving the other polling the device with nothing owning it
    and nothing to stop it at unload.
    """
    if entry.subentries:
        subentries = [
            (subentry_id, dict(subentry.data))
            for subentry_id, subentry in entry.subentries.items()
        ]
        # The entry's connection is only authoritative when its channels agree
        # about what they are connected to. An entry the old address-only
        # migration built from two devices on one address disagrees with itself,
        # and one connection cannot describe both.
        if subentries_share_one_connection([config for _, config in subentries]):
            connection = {
                key: entry.data[key] for key in CONNECTION_KEYS if key in entry.data
            }
            pairs = [
                (subentry_id, {**config, **connection})
                for subentry_id, config in subentries
            ]
        else:
            pairs = subentries
    else:
        pairs = [(None, dict(entry.data))]

    def channel_of(config):
        try:
            return int(config.get(CONF_CHANNEL, 0) or 0)
        except (TypeError, ValueError):
            return 0

    channels: dict[int, tuple] = {}
    for subentry_id, config in pairs:
        channel = channel_of(config)
        if channel in channels:
            _LOGGER.warning(
                "Dahua entry %s has more than one channel %s; using the first "
                "and ignoring the rest",
                entry.entry_id,
                channel,
            )
            continue
        config[CONF_CHANNEL] = channel
        channels[channel] = (subentry_id, config)

    return [channels[channel] for channel in sorted(channels)]


def events_for_channel(entry: DahuaConfigEntry, config: dict) -> list:
    """The events one channel subscribes to.

    A single channel entry keeps them where it always did, so
    get_configured_events still decides for it. A channel of a merged recorder
    keeps its own list in its subentry, which is what stops one channel's
    selection becoming every channel's.
    """
    if not entry.subentries:
        return get_configured_events(entry)
    if CONF_EVENTS in config:
        return list(config[CONF_EVENTS] or [])
    return get_configured_events(entry)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Run once for the integration, before any config entry is set up.

    The only safe place for the channel merge (#827). Two reasons it cannot live
    in `async_migrate_entry`: Home Assistant sets entries up concurrently, so a
    per entry migration can run while another channel's entities are already
    loaded, and `async_update_entity_platform` refuses an entity that is loaded.
    Here, nothing is.

    Never fails setup. A recorder that could not be merged is still perfectly
    usable in the shape it is already in, so an exception here would take working
    cameras offline to fix a papercut.
    """
    try:
        from .migrate import async_merge_channel_entries

        await async_merge_channel_entries(hass)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception(
            "Could not merge the Dahua config entries. Every entry is left as it "
            "was and the integration will set up normally"
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DahuaConfigEntry):
    """Set up this integration using UI."""
    global _STARTUP_LOGGED
    if not _STARTUP_LOGGED:
        _STARTUP_LOGGED = True
        _LOGGER.info(STARTUP_MESSAGE)

    # Before the first read, so that a device which never answers still has its
    # stale duplicate card taken down. Nothing here talks to a device: it reads
    # the entries Home Assistant already has, and only ever withdraws. This is
    # the point every reconfiguration passes through, because changing an
    # address reloads the entry.
    async_reconcile_duplicate_addresses(hass)

    # Before anything reads the entry's identity. Costs nothing unless the id is md5
    # shaped, and never raises: a camera that cannot be identified better keeps the
    # identity it has rather than failing to set up.
    try:
        await async_migrate_synthesised_unique_id(hass, entry)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.debug(
            "Could not re-identify %s from the network",
            entry.data.get(CONF_ADDRESS),
            exc_info=True,
        )

    # The recorder's disks used to be enumerated once per channel. Cheap when
    # there is nothing to do, which is every camera and every already-cleaned
    # recorder, and it must never stop a device setting up: duplicate entities
    # are a papercut, cameras being offline is not.
    try:
        from .migrate import async_drop_duplicate_disk_sensors

        await async_drop_duplicate_disk_sensors(hass, entry)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception(
            "Could not tidy up the duplicate Dahua disk sensors for %s. They are "
            "disabled by default and harmless, and the integration will set up "
            "normally",
            entry.data.get(CONF_ADDRESS),
        )

    # Earlier builds of #1236 added secondary channel subentries to a flat entry
    # without first promoting channel 0, stranding its device and entities at
    # config_subentry_id=None. Recreate the missing primary subentry before
    # channel_configs builds coordinators.
    try:
        from .migrate import async_recover_stranded_primary_subentry

        async_recover_stranded_primary_subentry(hass, entry)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception(
            "Could not recover the missing primary channel subentry for %s; "
            "continuing with existing subentries",
            entry.data.get(CONF_ADDRESS),
        )

    # One coordinator per channel. A single camera has one, a merged recorder has
    # one per subentry (#827), and channel_configs hands back the same shape for
    # both so there is a single path here.
    built = []
    coordinators = []
    failures = []
    try:
        for _subentry_id, config in channel_configs(entry):
            built.append(
                DahuaDataUpdateCoordinator(
                    hass,
                    entry=entry,
                    events=events_for_channel(entry, config),
                    address=config.get(CONF_ADDRESS),
                    port=int(config.get(CONF_PORT)),
                    rtsp_port=int(config.get(CONF_RTSP_PORT)),
                    username=config.get(CONF_USERNAME),
                    password=config.get(CONF_PASSWORD),
                    name=config.get(CONF_NAME),
                    channel=config.get(CONF_CHANNEL, 0),
                    use_https=True if config.get(CONF_USE_HTTPS) else None,
                    # This channel's own settings. Empty for a single camera, which
                    # is what keeps channel_option identical to entry.options there.
                    channel_config=config if _subentry_id else None,
                    # Which subentry this channel is, so the platforms can file its
                    # entities under it. None for a single camera, which is also what
                    # async_add_entities wants when an entry has no subentries.
                    subentry_id=_subentry_id,
                )
            )

        # Concurrently, because a 64 channel recorder doing these one at a time
        # would add minutes to startup. Not a thundering herd: every request still
        # passes the host's MAX_CONCURRENT_REQUESTS_PER_HOST semaphore, so this
        # changes how long the waiting takes rather than how hard the device is hit.
        results = await asyncio.gather(
            *[c.async_config_entry_first_refresh() for c in built],
            return_exceptions=True,
        )

        for coordinator, result in zip(built, results):
            if isinstance(result, BaseException):
                failures.append((coordinator.get_channel(), result))
            else:
                coordinators.append(coordinator)

        if not coordinators:
            # Nothing came up, so the host is the problem rather than one channel.
            # Raising is what gets Home Assistant to retry the whole entry.
            raise failures[0][1]
    finally:
        # Every coordinator holds an aiohttp session and a reference on the host's
        # shared connection pool from its constructor, and only async_stop gives
        # them back. Unload can only stop the ones that reached runtime_data, so
        # anything built and not adopted has to be given back here.
        #
        # In a finally rather than beside the failure branch, because the ways to
        # leave this block are more numerous than they look: a refusal from one
        # channel, a raise from int(port) on the next channel's config, or the
        # re-raise above. Home Assistant retries a failed setup forever, so a leak
        # here is not leaked once but once per retry for as long as the device is
        # down, which on a 64 channel recorder is 64 at a time.
        for coordinator in built:
            if coordinator not in coordinators:
                await coordinator.async_stop()

    if failures:
        # One bad channel must not take a recorder's other sixty three offline.
        # Said once, with the channels named, because the alternative is a user
        # wondering why one camera is missing and finding nothing in the log.
        _LOGGER.warning(
            "%s set up %d of %d channels. These did not answer and will be "
            "retried on the next poll: %s",
            entry.data.get(CONF_ADDRESS),
            len(coordinators),
            len(built),
            ", ".join(str(channel) for channel, _ in failures),
        )

    # A new serial must not reach the platforms unless its registry migration
    # completed. Otherwise an error or unavailable backup creates duplicate
    # entities and strands automations on the old IDs.
    try:
        from .migrate import SerialMigrationConflict, async_adopt_the_real_serial

        moved = await async_adopt_the_real_serial(hass, entry, coordinators)
        for template in (ISSUE_SERIAL_CONFLICT, ISSUE_SERIAL_CONFLICT_MANUAL):
            ir.async_delete_issue(hass, DOMAIN, template.format(entry.entry_id))
        # Anything that has been given a serial the device reported, rather
        # than one derived from its credentials, is held to it from now on.
        # Monitors reach this by answering over RPC2; a camera reaches it by
        # answering `getSerialNo` after `getSystemInfo` refused (#1128), or by
        # answering over RPC2 when its CGI answers are unreadable (#1176). All
        # of them have had their registries migrated onto that serial by the
        # call above, so a later setup that falls back to the hash would build a
        # second set of entities beside the migrated ones (@rroller, #1141).
        if any(
            (getattr(c.client, "_vth_identity", None) or {}).get("class") == "VTH"
            or getattr(c.client, "identity_from_alternate_cgi", False)
            or getattr(c.client, "identity_from_rpc2", False)
            for c in coordinators
        ) and not entry.data.get(CONF_REQUIRE_REPORTED_SERIAL):
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_REQUIRE_REPORTED_SERIAL: True}
            )
        if moved:
            _LOGGER.warning(
                "%s: %d entities adopted the reported serial; entity IDs are unchanged",
                entry.data.get(CONF_ADDRESS),
                moved,
            )
    except BaseException as error:
        await asyncio.gather(
            *[c.async_stop() for c in coordinators], return_exceptions=True
        )
        if isinstance(error, SerialMigrationConflict):
            # Permanent, and saying "will retry" about it is the complaint in
            # #1143. Two rows want one identity and no amount of retrying
            # changes that, so setup stops and a card offers the one thing
            # that does change it.
            _async_offer_to_clear_the_conflict(hass, entry, error)
            raise ConfigEntryError(
                "Serial registry migration cannot complete: " + str(error)
            ) from error
        if isinstance(error, Exception):
            raise ConfigEntryNotReady(
                "Serial registry migration could not complete: " + str(error)
            ) from error
        raise

    from .migrate import async_adopt_flat_channel_rows

    try:
        async_adopt_flat_channel_rows(hass, entry, coordinators)
    except BaseException:
        await asyncio.gather(
            *[c.async_stop() for c in coordinators], return_exceptions=True
        )
        raise

    entry.runtime_data = {c.get_channel(): c for c in coordinators}

    # https://developers.home-assistant.io/docs/config_entries_index/
    # Forward every platform in one call. Home Assistant gathers them into
    # concurrent tasks, so one call sets all of them up at once; calling it once
    # per platform instead serialised them, and an entry's setup budget then had
    # to cover the sum of six platforms rather than the slowest one. A device
    # answering slowly could exhaust it and take the whole entry down with a
    # CancelledError -- see #513.
    #
    # The platform list is per entry, so it is the same for every channel and the
    # forward happens once. Each coordinator still carries its own copy because
    # unload reads it back off them.
    # A siren the device refused before the restart starts unavailable rather
    # than being offered for one more refused press (#942). Before the forward,
    # because `available` reads it as the switch is added.
    from .refusal_store import async_restore as restore_refusals

    await restore_refusals(hass, entry.entry_id, coordinators)

    wanted = [p for p in PLATFORMS if entry.options.get(p, True)]
    for coordinator in coordinators:
        coordinator.platforms.extend(wanted)
    if wanted:
        await hass.config_entries.async_forward_entry_setups(entry, wanted)

    # Registry rows nothing is behind any more, offered together rather than
    # one at a time (@kmich on #1103). After the platforms, because what they
    # create is the whole evidence, and wrapped like the other registry jobs:
    # a tidy-up card must never be what stops a camera working.
    try:
        from .migrate import (
            async_offer_leftover_rows,
            async_recheck_leftover_rows_when_late_work_settles,
        )

        # Before the offer, not after. A capability that answers on the very
        # first poll can settle while this coroutine is still awaiting the
        # scan below, and a listener registered afterwards would miss the one
        # signal it exists for.
        async_recheck_leftover_rows_when_late_work_settles(hass, entry, coordinators)
        left = await async_offer_leftover_rows(hass, entry, coordinators)
        if left:
            _LOGGER.debug(
                "%s has %d registry rows with no entity behind them",
                entry.data.get(CONF_ADDRESS),
                left,
            )
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception(
            "Could not check %s for leftover registry rows. Nothing is wrong "
            "with the device and the entry is set up normally",
            entry.data.get(CONF_ADDRESS),
        )

    # Labels the user chose for this entry's devices. Home Assistant has no
    # DeviceInfo field for labels, unlike suggested_area, so they can only be
    # put on through the registry -- and only once the devices exist, which is
    # after the platforms have been forwarded.
    #
    # Add only here, and that falls out of the helper rather than being a
    # second rule: nothing has changed since last time, so the "stop asking
    # for" set is empty and a label somebody removed by hand is not re-added
    # until they change the option. The options flow passes the real previous
    # selection and so can also remove.
    _async_label_devices(hass, entry, coordinators)

    # Wrapped, because unloading does not clear an entry's update listeners.
    # A plain add_update_listener leaves one behind on every reload, and then a
    # single options change fires as many reloads as the entry has ever had --
    # against an NVR, exactly the burst that wedges it.
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    # Every channel gets its own shutdown hook. A single one would have left the
    # other channels' sessions and host pool references open on a Home Assistant
    # stop, which is the leak async_stop exists to prevent.
    for coordinator in coordinators:
        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, coordinator.async_stop)
        )

    return True


# Raised when an entry is removed and other entries for the same recorder are
# still configured. An NVR is one entry per channel, so "remove the recorder"
# is eleven deletions and nobody realises until they are eight in.
# Raised when a channel the user ticked on the channels step could not be added.
# That step spawns one import-sourced flow per channel, and an import flow renders
# no card at all, so its abort was invisible: somebody ticked sixteen channels, got
# twelve, and had nothing anywhere telling them which four or why.
ISSUE_CHANNEL_NOT_ADDED = "channel_not_added_{0}_{1}"

# Raised when an entry is added on an address and port another entry already
# holds. Not an abort: two entries on one device is legitimate with different
# credentials, which is why `_rpc2_config_write_lock` is keyed by device rather
# than by `_rpc2_key()`, and pre-#827 per-channel setups look the same way. It
# is a warning because the usual cause is an accident, and the usual accident
# is a device whose identity could not be read, where the serial-based guard in
# the add flow never runs. Raised in one place, the add flow's
# `_async_warn_duplicate_address`, and withdrawn in one,
# `async_reconcile_duplicate_addresses` below.
ISSUE_DUPLICATE_ADDRESS = "duplicate_address_{0}_{1}"
# What every duplicate card's id begins with, so the sweep below can find the
# cards that are up without parsing an address back out of one. Derived from the
# template rather than retyped: a prefix that stopped matching would withdraw
# nothing and turn the sweep into a no-op.
DUPLICATE_ADDRESS_PREFIX = ISSUE_DUPLICATE_ADDRESS.split("{", 1)[0]


@callback
def duplicate_address_key(data) -> tuple:
    """The (address, port) a duplicate warning is keyed on, from entry data or a flow dict.

    One function because the add flow decides a pair *is* a duplicate and
    `async_reconcile_duplicate_addresses` below decides it no longer is. A card
    raised under one spelling and withdrawn under another stays up for ever,
    which is the bug `_async_forget_host`'s docstring describes: everything host
    scoped goes through `normalize_address`, and the two places that only
    happened to agree were latent rather than fixed.

    Both halves as strings, because the port arrives as text from the form and
    as whatever was stored from an entry, and "80" and 80 are not one key.
    """
    return (
        normalize_address(data.get(CONF_ADDRESS)),
        str(data.get(CONF_PORT) or ""),
    )


@callback
def async_reconcile_duplicate_addresses(hass: HomeAssistant) -> None:
    """Withdraw the duplicate warning wherever there is no longer a duplicate.

    The card tells the owner to delete the entry they did not want, so it has
    to go when they do. It did not: nothing withdrew it, so following the card
    left it on the Settings page describing a duplicate that no longer existed,
    deleting both entries left it too, and being persistent it survived a
    restart (@rroller, #1212).

    **Withdraws, never raises.** Only the add flow decides a pair is a
    duplicate, and only on the manual step. A recorder whose migration refused
    legitimately has an entry per channel on one address and port, and so does
    any setup from before #827; raising from here would put a card on every one
    of them. Retaining a card that is still true needs nothing, because the
    issue is persistent and already in the registry.

    Sweeps the cards that are up and keeps the ones the live entries still
    justify, rather than sweeping the pairs the entries hold. One function
    serves both callers and neither hands in a pair: a removal's own entry is
    out of the registry by the time the hook runs, and a reconfiguration
    reloads through setup, which never sees the address the entry moved off.

    Reading the cards is what reaches a pair with no live entries at all.
    Removing both entries at once gets there: both are gone before either
    removal hook runs, so a sweep of live pairs visits that pair not at all,
    withdraws nothing, and the persistent card survives the restart as well
    (@rroller, #1212). An earlier version took the removed pair as an argument
    for that case, and I dropped it as a branch nothing reaches on the strength
    of the tests I had. Sweeping the cards covers the pair from whatever path
    empties it, which is the part an argument could not.
    """
    held: dict = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        key = duplicate_address_key(entry.data)
        if key[0]:
            held[key] = held.get(key, 0) + 1
    still_true = {
        ISSUE_DUPLICATE_ADDRESS.format(*key) for key, count in held.items() if count > 1
    }
    # Over a copy of the keys: withdrawing pops from the dict being read, and
    # one withdrawal is enough to end the iteration in a RuntimeError.
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain != DOMAIN or not issue_id.startswith(DUPLICATE_ADDRESS_PREFIX):
            continue
        if issue_id not in still_true:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


ISSUE_SIBLINGS_REMAIN = "siblings_remain_{0}"
# Raised when the removed entry was referenced by automations or scripts. Those
# break silently -- the entities simply stop existing and nothing fires.
ISSUE_REMOVAL_BROKE_THINGS = "removal_broke_things_{0}"
# Raised when this entry has registry rows no entity is behind any more, so
# they can be removed together instead of one at a time. Never persistent: it
# is recomputed from the registry on every start, and the flow recomputes it
# again before removing anything.
ISSUE_LEFTOVER_ROWS = "leftover_rows_{0}"
ISSUE_SERIAL_CONFLICT = "serial_conflict_{0}"
# Raised for the collisions the card above cannot clear. `_conflict_holders`
# only finds an identity somebody else is HOLDING, and three of the five
# things the migration refuses on are not that shape: two of this entry's own
# rows converging on one target, two of its devices converging, and another
# config entry already carrying the serial. Nothing is in the way to remove,
# so there is no list to confirm and no button that would help (@rroller,
# #1146). Not fixable, and therefore carries its own description.
ISSUE_SERIAL_CONFLICT_MANUAL = "serial_conflict_manual_{0}"


@callback
def _async_offer_to_clear_the_conflict(hass, entry, conflict) -> None:
    """Raise whichever of the two cards this collision actually has.

    A button that removes rows is only an answer where there are rows to
    remove. Asked on a collision of the other shape it finds an empty list,
    and an empty list used to read as "resolved": the card deleted itself and
    said nothing was standing in the way, while the entry stayed dead and
    nothing retried it (@rroller, #1146).

    So the shape is decided here, from the registry, by the same function the
    flow will use. Something is holding an identity: the card that offers to
    remove it. Nothing is: a card that explains it instead, which is not
    fixable because there is no safe automatic answer. Which of two
    duplicates should win is a decision about somebody's setup, and the
    refusals in `migrate.py` name both sides and stop there for that reason.

    Quiet about its own failures. A card is what makes a dead entry
    recoverable, and a card that raised on the way to raising would make the
    entry no worse but the log a great deal more confusing.
    """
    fixable = ISSUE_SERIAL_CONFLICT.format(entry.entry_id)
    manual = ISSUE_SERIAL_CONFLICT_MANUAL.format(entry.entry_id)
    try:
        from .migrate import serial_adoption_blockers, serial_conflicts

        serial = getattr(conflict, "serial", None)
        rows, devices = serial_conflicts(hass, entry, serial)
        # Something to remove is not the same as a removal that would help.
        # The migration reaches three of its five refusals only after the row
        # and device loops, so one of those two is raised first and hides
        # them. Offer the button on that and it deletes, reloads, and refuses
        # again on the condition underneath. So the whole move is replayed
        # with this removal plan subtracted, and anything still refusing
        # afterwards is a refusal the button cannot clear.
        remaining = serial_adoption_blockers(hass, entry, serial)
        offer = bool(rows or devices) and not remaining
        # Only ever one of the two on screen. A reload can change which shape
        # applies, and two cards for one entry is two answers to one question.
        ir.async_delete_issue(hass, DOMAIN, manual if offer else fixable)
        if offer:
            ir.async_create_issue(
                hass,
                DOMAIN,
                fixable,
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="serial_conflict",
                translation_placeholders={"name": entry.title or "untitled"},
                data={"entry_id": entry.entry_id, "serial": serial},
            )
            return
        # The refusal that was raised may be the removable one, because the
        # conditions underneath it are never reached. Printing only that
        # would send somebody to delete something and leave them exactly
        # where they started, so everything that would still be refusing is
        # named too. These messages name entity IDs, device names and entry
        # titles, and never a unique ID.
        reason = str(conflict)
        underneath = [other for other in remaining if other not in reason]
        if underneath:
            reason += (
                " Clearing that on its own would not finish the move. "
                + " ".join(underneath)
            )
        ir.async_create_issue(
            hass,
            DOMAIN,
            manual,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="serial_conflict_manual",
            translation_placeholders={
                "name": entry.title or "untitled",
                "serial": str(serial),
                # Safe to show: each of these refusals names entity IDs, device
                # names or an entry title, and `_named` exists so that none of
                # them prints an identifier. The identifier is an md5 of the
                # address, RTSP port, username and password, so a card that
                # printed one would be handing out an offline attack on the
                # password every time somebody screenshotted it.
                "reason": reason,
            },
        )
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception(
            "Could not raise the registry conflict card for %s",
            entry.data.get(CONF_ADDRESS),
        )


async def async_migrate_synthesised_unique_id(hass, entry) -> None:
    """Swap a credentials-derived unique_id for the serial the network offers.

    Only ever touches an entry whose id is md5 shaped, so a device that answered
    `magicBox.cgi` costs nothing here, not even the probe.

    Deliberately does **not** merge or delete anything. If the serial is already held by
    another entry then this camera is configured twice, which is #320, and both entries
    have their own entities and history. Saying so and leaving them alone is the only safe
    thing an automatic migration can do.
    """
    unique_id = entry.unique_id
    if not is_synthesised_identity(unique_id):
        return

    address = entry.data.get(CONF_ADDRESS)
    if not address:
        return

    found = await async_network_identity(hass, address)
    serial = (found or {}).get("SerialNo")
    if not serial:
        _LOGGER.debug(
            "%s still has a synthesised id and the network probe offered no serial, so "
            "it keeps the one it has",
            address,
        )
        return

    # Imported here because config_flow imports this module.
    from .config_flow import channel_unique_id

    wanted = channel_unique_id(serial, entry.data.get(CONF_CHANNEL, 0))
    if wanted == unique_id:
        return

    # No need to exclude this entry: its own id is md5 shaped and `wanted` is a device
    # serial, and the one case where they are equal already returned above.
    taken = [
        other
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.unique_id == wanted
    ]
    if taken:
        _LOGGER.warning(
            "%s reports serial %s over the network, but the entry %s already holds that "
            "identity, so this camera is configured twice. Leaving both alone: remove "
            "whichever one you do not want rather than have this pick for you",
            address,
            serial,
            taken[0].title,
        )
        return

    _LOGGER.info(
        "%s was identified by a hash of its own credentials, which changes whenever the "
        "password does. The network probe reports serial %s, so this entry is being moved "
        "onto it and will survive a credential change from now on",
        address,
        serial,
    )
    hass.config_entries.async_update_entry(entry, unique_id=wanted)


@callback
def _async_label_devices(hass: HomeAssistant, entry, coordinators) -> None:
    """Put the entry's chosen labels on each of its devices.

    Quiet about everything: a device that is not in the registry yet, a registry
    that will not take the update, no labels chosen at all. None of it is worth
    a camera failing to set up over, which is the mistake #1048 made with a
    repair card.
    """
    chosen = entry.options.get(CONF_LABELS, entry.data.get(CONF_LABELS)) or []
    if not chosen:
        return
    try:
        registry = dr.async_get(hass)
        for coordinator in coordinators:
            device = device_by_identifier(
                registry, (DOMAIN, coordinator.get_serial_number()), entry.entry_id
            )
            if device is None:
                continue
            wanted = dahua_utils.labels_for_device(device.labels, chosen, chosen)
            if wanted != set(device.labels):
                registry.async_update_device(device.id, labels=wanted)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.debug("Could not label the devices for %s", entry.title, exc_info=True)


async def async_unload_entry(hass: HomeAssistant, entry: DahuaConfigEntry) -> bool:
    """Handle removal of an entry."""
    # Before anything else, and before the early return below, because the
    # card must not outlive the setup that raised it. Unloading writes every
    # row of this entry as unavailable with `restored: True`, which is
    # indistinguishable from a leftover, so a card still on screen through a
    # reload would offer to delete the entry's whole entity set (@kmich on
    # #1114). The next successful setup raises it again if the leftovers are
    # still there.
    ir.async_delete_issue(hass, DOMAIN, ISSUE_LEFTOVER_ROWS.format(entry.entry_id))

    channels = entry_coordinators(entry)
    if not channels:
        # Setup may have failed before the coordinator was registered, or a
        # previous unload may already have removed it. Treat that as unloaded
        # so an options-triggered reload can continue cleanly.
        return True

    # What the device refused is forgotten here rather than kept for the life of
    # the process, so that reloading an entry really does ask again -- which is
    # what the warning about a refused infrared write tells the user to do. Per
    # channel, so one recorder reloading does not cost every other host a refusal.
    from .refusals import forget as forget_refusals

    for coordinator in channels.values():
        # First, so a refusal that arrives from a press still in flight is
        # dropped rather than learnt again after the forgetting below.
        coordinator.retired = True
        forget_refusals(coordinator)
    # And the copy kept for a restart, or a reload would ask nothing again.
    # Home Assistant does not unload entries when it stops, so this runs on a
    # reload, a disable or a removal, never on a restart.
    from .refusal_store import async_remove as remove_stored_refusals

    await remove_stored_refusals(hass, entry.entry_id)

    # Every channel is stopped, and all of them are stopped even if one raises.
    # A coordinator that keeps its session and its host pool reference is the
    # leak async_stop exists to prevent, so one failure must not strand the rest.
    for result in await asyncio.gather(
        *[coordinator.async_stop() for coordinator in channels.values()],
        return_exceptions=True,
    ):
        if isinstance(result, BaseException):
            _LOGGER.debug(
                "Stopping a Dahua channel failed during unload", exc_info=result
            )

    # The union across channels: a platform is forwarded once per entry however
    # many channels asked for it, so unloading it once per channel would fail.
    wanted = {
        platform
        for coordinator in channels.values()
        for platform in coordinator.platforms
    }
    unloaded = all(
        await asyncio.gather(
            *[
                hass.config_entries.async_forward_entry_unload(entry, platform)
                for platform in PLATFORMS
                if platform in wanted
            ]
        )
    )
    # Nothing to pop: Home Assistant deletes runtime_data itself when an entry
    # unloads. Which also means this function must not read it again below.

    # The host-scoped cleanup that used to live here has moved to
    # async_remove_entry. It could never run from this function: Home Assistant
    # unloads an entry *before* it deletes it, so _entries_for_address still
    # counted the entry being unloaded and the "last one for this host" test was
    # never true. It also should not run on a reload, which is the other reason
    # this function is called -- dropping the failure count there would reset the
    # poll backoff every time somebody saved an option.
    return unloaded


@callback
def _async_forget_host(hass: HomeAssistant, address: str) -> None:
    """Drop what is remembered about a host, and withdraw what we said about it.

    Only correct once the last entry for the address has gone. The failure count
    drives the poll backoff and the two issues are per host, so a host that still
    has entries must keep all of it.

    Normalised here rather than trusted from the caller. Six stores and two
    repair ids are keyed below, every one of them written under
    `normalize_address`, so one raw address reaching this leaves all six behind
    for good and withdraws neither card -- and the single caller happens to
    normalise, which is what makes that a latent bug rather than a reported
    one. `normalize_address` says "everything host scoped goes through this",
    and this is one of the two places where that was a claim rather than a
    fact.
    """
    address = normalize_address(address)
    _HOST_FAILURES.pop(address, None)
    _HOST_UPTIME_STATE.pop(address, None)
    _HOST_UPTIME_LOCKS.pop(address, None)
    # The RPC2 poller's own state. Safe only here: the active set deliberately outlives
    # a reload, because a Start whose Stop was lost is still owed one, and clearing it
    # while the host still had entries would leave those sensors stuck on. With the last
    # entry gone there is nobody left to owe.
    _HOST_RPC2_EVENT_POLL.pop(address, None)
    _HOST_RPC2_EVENT_STATE.pop(address, None)
    # Which channels have already been reported as refusing a capability. Keyed by
    # device_key, which is "address:port", so this matches on the address part.
    for target in [
        t for t in _CAPABILITY_REFUSALS_REPORTED if str(t[0]).split(":")[0] == address
    ]:
        _CAPABILITY_REFUSALS_REPORTED.discard(target)
    ir.async_delete_issue(hass, DOMAIN, ISSUE_UNREACHABLE.format(address))
    ir.async_delete_issue(hass, DOMAIN, ISSUE_HTTP_DEAD_HTTPS_AVAILABLE.format(address))
    ir.async_delete_issue(hass, DOMAIN, ISSUE_MOTION_NOT_PUSHED.format(address))


@callback
def _async_dependents(hass: HomeAssistant, entry_id: str) -> dict:
    """What referenced this entry, by kind, so a removal can say what it broke.

    Home Assistant computes this; it is the same call the frontend's "related"
    panel makes. Only reachable from async_remove_entry: it reads the entity and
    device registry rows for the entry, and Home Assistant clears those
    immediately afterwards.

    Deliberately forgiving. This is a courtesy on a teardown path and nothing
    here is worth failing a removal over, so an unavailable search component or
    a changed signature degrades to "nothing found" rather than raising into a
    hook whose exceptions are only logged anyway.
    """
    try:
        # Imported here because the search component is an after_dependency:
        # available in practice, but not something to fail setup over.
        from homeassistant.components.search import (  # pylint: disable=import-outside-toplevel
            ItemType,
            Searcher,
        )
        from homeassistant.helpers.entity import (  # pylint: disable=import-outside-toplevel
            entity_sources,
        )

        found = Searcher(hass, entity_sources(hass)).async_search(
            ItemType.CONFIG_ENTRY, entry_id
        )
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Could not work out what referenced %s: %s", entry_id, err)
        return {}

    # Only the kinds that break *silently*. A dashboard card that points at a
    # missing entity says so on screen; an automation just stops firing. Scenes
    # and groups are listed for the same reason.
    return {
        kind: sorted(found.get(kind) or ())
        for kind in ("automation", "script", "scene", "group")
        if found.get(kind)
    }


def _describe_dependents(dependents: dict) -> str:
    """ "3 automations and 1 script", or "" when nothing referenced it."""
    words = {
        "automation": "automation",
        "script": "script",
        "scene": "scene",
        "group": "group",
    }
    parts = [
        "%d %s%s" % (len(items), words[kind], "" if len(items) == 1 else "s")
        for kind, items in dependents.items()
    ]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device: DeviceEntry
) -> bool:
    """May the user delete this device from the device page?

    Defining this at all is what puts a Delete button on a device card. Without it
    `entry.supports_remove_device` is False and there is no button, so removing one
    camera meant finding its config entry instead -- which on a recorder means
    finding the right one of sixteen.

    An entry owns one device per channel, and each identifier is derived from the
    serial that channel reports (`serial`, or `serial_N` above channel 0). So none of
    the devices this entry *currently* creates may be removable: Home Assistant would
    delete the row and the next reload would put it straight back, which looks like
    the button did nothing.

    Every channel, not the first one. This read
    `next(iter(channels.values())).get_serial_number()` while an entry was one
    channel, and #827 made an entry own all of them. On a ten channel recorder that
    offered a Delete button on nine live devices, and taking one deletes its entities
    from the registry along with whatever the user had set on them.

    A device whose identifier is not the one this entry now produces is stale, and
    that really happens. A camera that answered with a synthesised identity and later
    reported its real serial leaves the old record behind -- #583 has two device rows
    for one camera, the live one carrying the fallback identity and the stale one
    carrying the real model name. Those are exactly what the button is for.

    Refusing when the coordinator is missing is deliberate. Setup failed or the entry
    is unloaded, so nothing can be said about which device is current, and deleting
    the live one on a guess is worse than leaving a stale row alone for now.
    """
    channels = entry_coordinators(entry)
    if not channels:
        return False

    live = {coordinator.get_serial_number() for coordinator in channels.values()}
    return not any(
        domain == DOMAIN and value in live for domain, value in device.identifiers
    )


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Withdraw anything said about a host once its last entry is removed.

    This hook exists because unloading and removing are different things and
    only this one means removal. Home Assistant deletes the entry from its own
    registry *before* calling it, so unlike in async_unload_entry the count
    below correctly excludes the entry that has just gone.

    Without it a device that was unreachable, or that was offered the HTTPS
    switch, left its Repairs card on the Settings page after being deleted --
    pointing at an address with no entries, offering to reconfigure nothing, and
    with no way for the user to dismiss it. The remembered failure count stayed
    for the life of the process too, so re-adding the device inherited a backoff
    it had not earned.

    Deliberately takes no interest in whether setup ever succeeded. The card is
    most likely to be there precisely when it did not.
    """
    # An entry whose setup failed was never unloaded, so its stored refusals
    # are removed here as well.
    from .refusal_store import async_remove as remove_stored_refusals

    await remove_stored_refusals(hass, entry.entry_id)

    address = normalize_address(entry.data.get(CONF_ADDRESS))
    # Read before anything else: Home Assistant clears the registry rows this
    # depends on as soon as this hook returns.
    dependents = _async_dependents(hass, entry.entry_id)
    # Normally none: #827 merged each recorder onto one entry, so removing "the
    # recorder" is one deletion and there is nothing left to offer. This is kept
    # for the case that migration refused, where a host really does still have an
    # entry per channel and the offer is the only thing that makes removing it
    # bearable. Dormant rather than dead.
    siblings = _entries_for_address(hass, address) if address else []

    if address and not siblings:
        _async_forget_host(hass, address)
        _LOGGER.debug(
            "Last entry for %s removed; forgot its host state and withdrew its repairs",
            address,
        )

    # Outside that block on purpose. The duplicate card is the one case where
    # something has to be withdrawn while the host still has entries: deleting
    # the second entry is exactly what the card asked for, `siblings` is then
    # not empty, and `_async_forget_host` does not run. Its key is address and
    # port, which `siblings` could not answer either, matching as it does on the
    # address alone.
    async_reconcile_duplicate_addresses(hass)

    await _async_forget_entry_storage(hass, entry)

    _async_report_removal(hass, entry, address, siblings, dependents)


async def _async_forget_entry_storage(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the lighting state this entry had stored, and say what it strands.

    Three stores are keyed by config entry id: the lighting-scheme restore
    modes, the channel snapshots, and one override store per illuminator
    entity. Removing the entry left all of them in `.storage` for ever, and
    unreachable with it, because a re-add gets a new entry id.

    The illuminator entities are found through the entity registry, which Home
    Assistant still has at this point and clears as soon as this hook returns --
    the same window `_async_dependents` reads in.

    Deliberately forgiving, for the reason that function gives: this is tidying
    on a teardown path, nothing here is worth failing a removal over, and an
    exception from a removal hook is only logged anyway.

    A channel whose tables the override still held is named in a warning. Those
    cameras are left in WhiteMode and the snapshot that was the only way back
    goes with the entry. Removing an entry always did that; it was silent.
    """
    try:
        # Imported here rather than at module scope: illuminator_restore is a
        # sibling this module's own importers pull in, and a top-level import
        # would be circular.
        from .illuminator_restore import (  # pylint: disable=import-outside-toplevel
            OVERRIDE_UNIQUE_ID_SUFFIX,
            async_forget_entry_storage,
        )
        from homeassistant.helpers import (  # pylint: disable=import-outside-toplevel
            entity_registry as er,
        )

        registry = er.async_get(hass)
        overrides = [
            row.unique_id
            for row in er.async_entries_for_config_entry(registry, entry.entry_id)
            if row.unique_id.endswith(OVERRIDE_UNIQUE_ID_SUFFIX)
        ]
        stranded = await async_forget_entry_storage(hass, entry.entry_id, overrides)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.debug(
            "Could not clear the stored lighting state for %s",
            entry.entry_id,
            exc_info=True,
        )
        return

    if stranded:
        _LOGGER.warning(
            "%s was removed while Home Assistant was holding the white light on "
            "for channel(s) %s. Those cameras are still forced to white light, "
            "and the saved copy of their own lighting settings went with the "
            "entry, so the mode has to be put back on the device itself",
            entry.title or entry.entry_id,
            ", ".join(str(channel) for channel in stranded),
        )


@callback
def _async_report_removal(
    hass: HomeAssistant,
    entry: ConfigEntry,
    address: str,
    siblings: list,
    dependents: dict,
) -> None:
    """Say what the removal left behind, and offer to finish it.

    At most one card, because two would be noise on a single deletion:

    - other entries for the same recorder -> offer to remove them too, and
      mention anything that referenced the one just removed
    - nothing left for the host but things referenced it -> say what they were

    Nothing to say means nothing raised. Removing a standalone camera that no
    automation touched is silent, which is the common case.

    Persistent on purpose: a removal is usually followed by a restart, and a
    card that vanishes over one is no use to somebody who wanted to read it
    afterwards.
    """
    described = _describe_dependents(dependents)

    if siblings:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_SIBLINGS_REMAIN.format(address),
            is_fixable=True,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="siblings_remain",
            # The title's placeholders, and only those. The fix flow fills its
            # own form separately, from `data` below -- a placeholder named here
            # but not there renders literally as {removed} on screen.
            translation_placeholders={
                "address": address,
                "count": str(len(siblings)),
            },
            data={
                "address": address,
                "removed": entry.title or "untitled",
                # A whole sentence or nothing, so the form reads correctly
                # either way. A bare count would leave a dangling clause.
                "dependents_note": (
                    (
                        "%s also referenced the entry you removed, and are not "
                        "repaired by this." % described.capitalize()
                    )
                    if described
                    else ""
                ),
            },
        )
        return

    if described:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_REMOVAL_BROKE_THINGS.format(entry.entry_id),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="removal_broke_things",
            translation_placeholders={
                "removed": entry.title or "untitled",
                "dependents": described,
                "names": ", ".join(
                    name for items in dependents.values() for name in items
                ),
            },
        )


DATA_PENDING_RELOADS = f"{DOMAIN}_pending_reloads"


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry, coalescing back-to-back updates in the same turn."""
    pending: set[str] = hass.data.setdefault(DATA_PENDING_RELOADS, set())
    if entry.entry_id in pending:
        return
    pending.add(entry.entry_id)
    try:
        await asyncio.sleep(0)
    finally:
        pending.discard(entry.entry_id)
    await hass.config_entries.async_reload(entry.entry_id)
