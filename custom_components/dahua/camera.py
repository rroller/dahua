"""This component provides basic support for Dahua IP cameras."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import time
import voluptuous as vol
from aiohttp import ClientError

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_platform
from homeassistant.helpers import config_validation as cv
from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
    async_get_still_stream,
)
from homeassistant.util import dt as dt_util

# CameraEntityCapabilities arrived in Home Assistant 2026.11. The integration
# still supports older cores, which simply get no talk button.
try:
    from homeassistant.components.camera import CameraEntityCapabilities
except ImportError:  # pragma: no cover - HA before 2026.11
    CameraEntityCapabilities = None

from custom_components.dahua import DahuaDataUpdateCoordinator, entry_coordinators
from custom_components.dahua import dahua_utils
from custom_components.dahua import request_tally
from custom_components.dahua.audio import (
    AUDIO_FORMATS,
    DEFAULT_AUDIO_FORMAT,
    async_resolve_media,
    async_transcode,
    resolve_format,
)
from custom_components.dahua.client import (
    MAX_CONCURRENT_REQUESTS_PER_HOST,
    REQUEST_REACHED_DEVICE,
    DahuaWriteDeclined,
)
from custom_components.dahua.entity import DahuaBaseEntity
from custom_components.dahua.infrared import MODE_BY_OPTION, async_write_infrared_mode
from custom_components.dahua.model_profiles import is_sdt4e425, uses_rpc2_presets
from custom_components.dahua.rpc2 import Rpc2MethodRefused
from custom_components.dahua.vto import CancelCallRefused

from .const import (
    BACKCHANNEL_STREAM_MAIN,
    BACKCHANNEL_STREAM_SUB,
    BACKCHANNEL_STREAM_SUB_2,
    BACKED_UP_TABLES,
    CONF_BACKCHANNEL_STREAM,
    CONF_DISABLE_BACKCHANNEL,
    DEFAULT_BACKCHANNEL_STREAM,
    DOMAIN,
    REDACTED_BACKUP_FIELDS,
)

_LOGGER: logging.Logger = logging.getLogger(__package__)

# This service handled setting the infrared mode on the camera to Off, Auto, or Manual... along with the brightness
SERVICE_SET_INFRARED_MODE = "set_infrared_mode"
SERVICE_SET_ILLUMINATOR_MODE = "set_illuminator_mode"
# This service handles setting the video profile mode to day or night
SERVICE_SET_VIDEO_PROFILE_MODE = "set_video_profile_mode"
SERVICE_SET_FOCUS_ZOOM = "set_focus_zoom"
SERVICE_AUTOFOCUS = "autofocus"
SERVICE_SET_PRIVACY_MASKING = "set_privacy_masking"
SERVICE_SET_PRIVACY_MODE = "set_privacy_mode"
SERVICE_SET_CHANNEL_TITLE = "set_channel_title"
SERVICE_SET_TEXT_OVERLAY = "set_text_overlay"
SERVICE_SET_CUSTOM_OVERLAY = "set_custom_overlay"
SERVICE_SET_RECORD_MODE = "set_record_mode"
SERVICE_ENABLE_CHANNEL_TITLE = "enable_channel_title"
SERVICE_ENABLE_TIME_OVERLay = "enable_time_overlay"
SERVICE_ENABLE_TEXT_OVERLAY = "enable_text_overlay"
SERVICE_ENABLE_CUSTOM_OVERLAY = "enable_custom_overlay"
SERVICE_ENABLE_ALL_IVS_RULES = "enable_all_ivs_rules"
SERVICE_ENABLE_IVS_RULE = "enable_ivs_rule"
SERVICE_PLAY_AUDIO = "play_audio"
SERVICE_SET_TIME = "set_time"
SERVICE_SET_NTP_SERVER = "set_ntp_server"
SERVICE_VTO_OPEN_DOOR = "vto_open_door"
SERVICE_VTO_CANCEL_CALL = "vto_cancel_call"
SERVICE_VTO_CALL = "vto_call"
SERVICE_SET_DAY_NIGHT_MODE = "set_video_in_day_night_mode"
SERVICE_REBOOT = "reboot"
SERVICE_GOTO_PRESET_POSITION = "goto_preset_position"
SERVICE_GET_OVERLAY_TEXT = "get_overlay_text"
SERVICE_GET_CHANNEL_TITLE = "get_channel_title"
SERVICE_GET_CONFIG = "get_config"
SERVICE_BACKUP_CONFIG = "backup_config"
SERVICE_COMPARE_CONFIG = "compare_config"

# How many changed keys a comparison will name before it stops listing them.
# A whole-device backup is a few hundred keys per table, and a comparison
# across a firmware upgrade can move most of them. The count is always
# exact; only the listing is capped, because a service response is read by a
# person.
COMPARISON_LIMIT = 200

# What a configManager config name may contain. A name goes straight into the
# getConfig URL, so this keeps it from smuggling in another CGI parameter (an
# "&action=setConfig..." tail, say); the brackets and dots are for indexed names
# like "Lighting[0][0]". Anchored so the whole name matches, not just its start,
# and used as the service schema so an invalid name is refused before any call.
_CONFIG_NAME = re.compile(r"\A[A-Za-z0-9_.\[\]]+\Z")
SERVICE_PTZ_MOVE = "ptz_move"

# What ptz.cgi calls each direction. The eight compass moves plus the two
# zoom directions, which are the same mechanism with a different code.
# What the set_infrared_mode service's `mode` means to the device. "On" is
# Manual: the service has always leaned on the client method mapping it, and
# async_write_infrared_mode compares the device's read-back against the mode it
# was given, so the translation has to happen before the call rather than inside
# it.
# `on` is the alias: the service offers On/Off/Auto and the mode select offers
# auto/manual/off, and they mean the same three device words. Built from
# MODE_BY_OPTION so there is one mapping rather than two.
INFRARED_SERVICE_MODES = {**MODE_BY_OPTION, "on": "Manual"}

PTZ_MOVE_CODES = {
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "up_left": "LeftUp",
    "up_right": "RightUp",
    "down_left": "LeftDown",
    "down_right": "RightDown",
    "zoom_in": "ZoomTele",
    "zoom_out": "ZoomWide",
}


def _read_backup(filename: str) -> dict:
    """Read a backup written by backup_config. Runs in an executor: this blocks."""
    with open(filename, encoding="utf-8") as handle:
        return json.load(handle)


def _compare_tables(was: dict, now: dict) -> dict:
    """What changed between two {table: {key: value}} maps.

    Three kinds, kept apart because they mean different things. A *changed* key
    is a setting somebody moved. A key only in the backup is one the device has
    stopped reporting, which is usually a table it no longer serves rather than
    a setting that vanished. A key only in the device is the reverse.
    """
    changed: dict = {}
    only_in_backup: dict = {}
    only_on_device: dict = {}
    for table in sorted(set(was) | set(now)):
        before = was.get(table) or {}
        after = now.get(table) or {}
        if not isinstance(before, dict) or not isinstance(after, dict):
            continue
        for key in sorted(set(before) | set(after)):
            if key not in after:
                only_in_backup.setdefault(table, []).append(key)
            elif key not in before:
                only_on_device.setdefault(table, []).append(key)
            elif str(before[key]) != str(after[key]):
                changed.setdefault(table, {})[key] = {
                    "was": before[key],
                    "now": after[key],
                }
    return {
        "changed": changed,
        "only_in_backup": only_in_backup,
        "only_on_device": only_on_device,
    }


def _count_and_cap(diff: dict, limit: int) -> dict:
    """Exact counts always; the listing capped so a person can read it."""
    changed_keys = sum(len(keys) for keys in diff["changed"].values())
    out = {
        "changed_count": changed_keys,
        "only_in_backup_count": sum(len(v) for v in diff["only_in_backup"].values()),
        "only_on_device_count": sum(len(v) for v in diff["only_on_device"].values()),
    }
    listed: dict = {}
    remaining = limit
    for table, keys in diff["changed"].items():
        if remaining <= 0:
            break
        take = dict(list(keys.items())[:remaining])
        listed[table] = take
        remaining -= len(take)
    out["changed"] = listed
    out["listing_truncated"] = changed_keys > limit
    out["only_in_backup"] = diff["only_in_backup"]
    out["only_on_device"] = diff["only_on_device"]
    return out


def _redacted(table: dict) -> dict:
    """A table with its secrets replaced, ready to be written to a file.

    The backup exists to say what a setting used to be. A cloud key, a cloud
    login and the device's serial are none of those, and VSP_PaaS carries all
    three beside the one flag the cloud switch writes. Diagnostics already
    redacts the serial for the same reason; this is that rule on the one other
    thing the integration hands to a person to send on.
    """
    return {
        key: ("REDACTED" if key.rsplit(".", 1)[-1] in REDACTED_BACKUP_FIELDS else value)
        for key, value in table.items()
    }


def _write_backup(filename: str, backup: dict) -> None:
    """Write the backup as JSON. Runs in an executor: this blocks."""
    with open(filename, "w", encoding="utf-8") as handle:
        json.dump(backup, handle, indent=2, sort_keys=True)


# One at a time, because streams and PTZ actions and these devices are measurably intolerant of
# concurrent requests: MAX_CONCURRENT_REQUESTS_PER_HOST is 2 for the same reason,
# and the login storms behind #577 and #603 are what happens without it. A
# coordinator does not help here, since it only centralises inbound reads and
# leaves outbound actions uncontrolled.
PARALLEL_UPDATES = 1


# The last `vto_open_door` call each doorbell was asked to act on, keyed by the
# device rather than by the address, so one press opens the door once.
#
# `client.device_key` and not `get_address()`: two Dahua boxes can sit behind one
# IP on different ports, which `_device_key` in client.py exists for, and keying
# on the address alone would open whichever of them answered first and silently
# skip the other.
#
# **Why this is needed.** A camera entity is created per stream, and an entity
# service runs on every entity the call resolves to. Aiming `vto_open_door` at
# the *device*, which is what Developer tools offers first, therefore sends one
# `openDoor` per enabled stream. Measured on a DHI-VTO2201F-P (#154): the first
# request opened the gate and the second, 365ms later, was answered
# `400 Bad Request`, so the error the user saw belonged to a door that had just
# opened. Two back-to-back `openDoor` requests by curl reproduce the 400 with no
# Home Assistant involved, so the device is entitled to refuse the second one.
#
# **Why the call itself is the key.** Home Assistant hands *the same*
# `ServiceCall` object to every entity one call fans out to, and builds a new
# one per call even inside a script, where the `Context` is shared between
# steps. So identity separates "this press reaching a second camera" from "a
# second press", which neither a timer nor the context id can do.
#
# Only the door. `vto_call`, `vto_cancel_call`, `reboot` and the rest fan out
# the same way; none of them is a device that refuses to be told twice.
_OPEN_DOOR_CALLS: dict[str, ServiceCall] = {}


async def _async_open_door_once(entity, call: ServiceCall) -> None:
    """Open the door for the first camera entity this call reaches on a device.

    Registered as a callable rather than by method name, which is what makes
    Home Assistant hand over the `ServiceCall` instead of its data.

    The entity method is left alone and still does the work, so a call aimed at
    one entity behaves exactly as it always has, including when that entity is a
    sub stream nobody else targeted.
    """
    device = entity._coordinator.client.device_key  # pylint: disable=protected-access
    if _OPEN_DOOR_CALLS.get(device) is call:
        # A sibling stream of this doorbell already opened it for this press.
        _LOGGER.debug(
            "%s: door already opened for this call, %s is not asking again",
            device,
            entity.entity_id,
        )
        return
    # Recorded before the await, so two entities of one fan-out cannot both get
    # past this while the first request is in flight.
    _OPEN_DOOR_CALLS[device] = call
    await entity.async_vto_open_door(call.data["door_id"])


def _stills_come_from_the_stream(coordinator) -> bool:
    """Whether this channel's stills have to be rendered from its stream.

    A recorder serves no `snapshot.cgi` for a channel it does not reach over its
    own Dahua protocol. `is_onvif_channel` records that for ONVIF, measured on a
    DHI-NVR5464-16P-EI: snapshot.cgi answers 400 there while every
    Dahua-protocol channel on the same recorder returns an image. A channel
    attached as generic RTSP answers the same way -- measured on a
    DHI-NVR5232-16P-EI, `ProtocolType=General` stalls 10-15s and then answers
    500, never an image.

    Being slow is not the whole cost. MAX_CONCURRENT_REQUESTS_PER_HOST is 2, so
    one channel that cannot produce an image holds half the host's request budget
    for those seconds and starves the channels that do: all 14 stills of that
    recorder requested together returned 10/14, and 14/14 once those two entities
    stopped asking.

    What a `General` channel does serve is RTSP -- `hevc 2592x1944` on the main
    substream and `hevc 800x600` on the sub, straight off the recorder -- so the
    still is rendered from the stream instead. For those cameras it is the
    difference between no image in Home Assistant and an image.

    `general` positively, rather than everything that is not `private`, because
    ONVIF is measured the other way: `is_onvif_channel` records that its RTSP
    path times out as well, so sending an ONVIF channel down here would trade a
    snapshot that fails fast for a stream worker that never produces a frame. A
    negative rule would also be deciding for every spelling of this field that
    nobody has measured yet.

    The protocol is read off the coordinator, which already holds it from the
    RemoteDevice read it does at setup for _channel_model, settled before the
    platforms are forwarded. So this costs no request of its own.
    """
    return coordinator.get_channel_protocol() == "general"


async def async_setup_entry(hass: HomeAssistant, config_entry, async_add_entities):
    """Add a Dahua IP camera from a config entry."""

    # Listed once: the capability checks further down need every channel, not
    # whichever one the loop below happened to leave behind.
    coordinators = list(entry_coordinators(config_entry).values())

    for coordinator in coordinators:
        # An indoor monitor that says it has no camera gets no camera entities.
        # getattr because the stand-in coordinators in the tests predate the
        # question.
        no_video = getattr(coordinator, "is_indoor_monitor_without_video", None)
        if no_video is not None and no_video():
            continue
        if is_sdt4e425(coordinator.get_model()):
            # This physical camera exposes two sensors. Preserve RRoller's native
            # Main/Sub/Sub_2 creation for each media channel from one config entry.
            sensors = (
                # logical channel, media channel, display name, unique-id prefix
                (0, 1, "Panorama", ""),
                (1, 2, "PTZ", "1_"),
            )
            entities = []
            for logical_channel, media_channel, sensor_name, unique_prefix in sensors:
                for stream_index in range(coordinator.get_max_streams()):
                    stream_name = coordinator.client.to_stream_name(stream_index)
                    display_name = (
                        sensor_name
                        if stream_index == 0
                        else f"{sensor_name} {stream_name}"
                    )
                    entities.append(
                        DahuaCamera(
                            coordinator,
                            stream_index,
                            config_entry,
                            logical_channel=logical_channel,
                            media_channel=media_channel,
                            display_name=display_name,
                            unique_suffix=f"{unique_prefix}{stream_name}",
                            stream_stills=_stills_come_from_the_stream(coordinator),
                        )
                    )
            async_add_entities(entities, config_subentry_id=coordinator.subentry_id)
        else:
            max_streams = coordinator.get_max_streams()
            # Note the stream_index is 0 based. The main stream is index 0
            for stream_index in range(max_streams):
                async_add_entities(
                    [
                        DahuaCamera(
                            coordinator,
                            stream_index,
                            config_entry,
                            stream_stills=_stills_come_from_the_stream(coordinator),
                        )
                    ],
                    config_subentry_id=coordinator.subentry_id,
                )

    # Registered once for the platform rather than once per channel:
    # entity services are platform wide, and registering the same name
    # twice raises. Note this sits outside the loop above.
    platform = entity_platform.async_get_current_platform()

    # https://developers.home-assistant.io/docs/dev_101_services/
    # "async_set_video_profile_mode" is called upon calling the service. Defined below in the DahuaCamera class
    platform.async_register_entity_service(
        SERVICE_SET_VIDEO_PROFILE_MODE,
        {
            vol.Required("mode"): vol.In(
                [
                    "Day",
                    "day",
                    "Night",
                    "night",
                ]
            )
        },
        "async_set_video_profile_mode",
    )

    platform.async_register_entity_service(
        SERVICE_SET_FOCUS_ZOOM,
        {
            vol.Required("focus", default=""): str,
            vol.Required("zoom", default=""): str,
        },
        "async_adjustfocus",
    )

    platform.async_register_entity_service(SERVICE_AUTOFOCUS, {}, "async_autofocus")

    platform.async_register_entity_service(
        SERVICE_SET_PRIVACY_MASKING,
        {
            vol.Required("index", default=0): int,
            vol.Required("enabled", default=False): bool,
        },
        "async_set_privacy_masking",
    )

    platform.async_register_entity_service(
        SERVICE_SET_PRIVACY_MODE,
        {
            vol.Required("enabled", default=False): bool,
        },
        "async_set_privacy_mode",
    )

    platform.async_register_entity_service(
        SERVICE_ENABLE_CHANNEL_TITLE,
        {
            vol.Required("enabled", default=True): bool,
        },
        "async_set_enable_channel_title",
    )

    platform.async_register_entity_service(
        SERVICE_ENABLE_TIME_OVERLay,
        {
            vol.Required("enabled", default=True): bool,
        },
        "async_set_enable_time_overlay",
    )

    platform.async_register_entity_service(
        SERVICE_ENABLE_TEXT_OVERLAY,
        {
            vol.Required("group", default=1): int,
            vol.Required("enabled", default=False): bool,
        },
        "async_set_enable_text_overlay",
    )

    platform.async_register_entity_service(
        SERVICE_ENABLE_CUSTOM_OVERLAY,
        {
            vol.Required("group", default=0): int,
            vol.Required("enabled", default=False): bool,
        },
        "async_set_enable_custom_overlay",
    )

    platform.async_register_entity_service(
        SERVICE_ENABLE_ALL_IVS_RULES,
        {
            vol.Required("enabled", default=True): bool,
        },
        "async_set_enable_all_ivs_rules",
    )

    platform.async_register_entity_service(
        SERVICE_ENABLE_IVS_RULE,
        {
            vol.Required("index", default=1): int,
            vol.Required("enabled", default=True): bool,
        },
        "async_enable_ivs_rule",
    )

    platform.async_register_entity_service(
        SERVICE_VTO_OPEN_DOOR,
        {
            vol.Required("door_id", default=1): int,
        },
        _async_open_door_once,
    )

    platform.async_register_entity_service(
        SERVICE_PLAY_AUDIO,
        {
            vol.Required("media_content_id"): cv.string,
            # Validated here as well as in `resolve_format`, so a typo is
            # refused by the service dialog rather than after a file has been
            # fetched and converted.
            vol.Optional("audio_format", default=DEFAULT_AUDIO_FORMAT): vol.In(
                sorted(AUDIO_FORMATS)
            ),
        },
        "async_play_audio",
    )

    platform.async_register_entity_service(
        SERVICE_SET_TIME,
        {
            # Left out means "now", which is the whole point of the service:
            # an automation should not have to template the current time in.
            vol.Optional("time"): cv.datetime,
        },
        "async_set_time",
    )

    platform.async_register_entity_service(
        SERVICE_SET_NTP_SERVER,
        {
            vol.Required("address"): vol.All(str, vol.Strip, vol.Length(min=1)),
            vol.Optional("port", default=123): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
            vol.Optional("update_period"): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
        },
        "async_set_ntp_server",
    )

    platform.async_register_entity_service(
        SERVICE_VTO_CANCEL_CALL, {}, "async_vto_cancel_call"
    )

    platform.async_register_entity_service(
        SERVICE_VTO_CALL,
        {
            vol.Required("room"): vol.All(str, vol.Strip, vol.Length(min=1)),
        },
        "async_vto_call",
    )

    platform.async_register_entity_service(
        SERVICE_SET_CHANNEL_TITLE,
        {
            vol.Optional("text1", default=""): str,
            vol.Optional("text2", default=""): str,
        },
        "async_set_service_set_channel_title",
    )
    platform.async_register_entity_service(
        SERVICE_SET_TEXT_OVERLAY,
        {
            vol.Required("group", default=1): int,
            vol.Optional("text1", default=""): str,
            vol.Optional("text2", default=""): str,
            vol.Optional("text3", default=""): str,
            vol.Optional("text4", default=""): str,
            vol.Optional("lines"): vol.All(cv.ensure_list, [cv.string]),
        },
        "async_set_service_set_text_overlay",
    )

    platform.async_register_entity_service(
        SERVICE_SET_CUSTOM_OVERLAY,
        {
            vol.Required("group", default=0): int,
            vol.Optional("text1", default=""): str,
            vol.Optional("text2", default=""): str,
        },
        "async_set_service_set_custom_overlay",
    )

    platform.async_register_entity_service(
        SERVICE_SET_DAY_NIGHT_MODE,
        {
            vol.Required("config_type"): vol.In(
                ["general", "General", "day", "Day", "night", "Night", "0", "1", "2"]
            ),
            vol.Required("mode"): vol.In(
                [
                    "color",
                    "Color",
                    "brightness",
                    "Brightness",
                    "blackwhite",
                    "BlackWhite",
                    "Auto",
                    "auto",
                ]
            ),
        },
        "async_set_video_in_day_night_mode",
    )

    platform.async_register_entity_service(SERVICE_REBOOT, {}, "async_reboot")

    platform.async_register_entity_service(
        SERVICE_SET_RECORD_MODE,
        {
            vol.Required("mode"): vol.In(
                [
                    "On",
                    "on",
                    "Off",
                    "off",
                    "Auto",
                    "auto",
                    "0",
                    "1",
                    "2",
                ]
            )
        },
        "async_set_record_mode",
    )

    # Exposes a service to enable setting the cameras infrared light to Auto, Manual, and Off along with the brightness
    #
    # `any`, not the loop variable. Entity services are registered once for the
    # whole platform, so a recorder asking the last channel it happened to iterate
    # decided this for every channel: a recorder whose channel 0 has an
    # illuminator and whose last channel does not lost the service for all of
    # them. And an entry with no channels -- what entry_coordinators returns for a
    # setup that failed or one being torn down -- left `coordinator` unbound and
    # raised UnboundLocalError here, taking the platform's other services with it.
    if any(c.supports_infrared_light() for c in coordinators):
        # "async_set_infrared_mode" is the method called upon calling the service. Defined below in DahuaCamera class
        platform.async_register_entity_service(
            SERVICE_SET_INFRARED_MODE,
            {
                vol.Required("mode"): vol.In(
                    ["On", "on", "Off", "off", "Auto", "auto"]
                ),
                # No default here: the method fills in 100, and has to know
                # whether a level was asked for (#1230).
                vol.Optional("brightness"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=100)
                ),
            },
            "async_set_infrared_mode",
        )

    # The light entity can only say on or off. Off is not the same as automatic,
    # and without this there is no way back to the camera's own behaviour.
    if any(c.supports_illuminator() for c in coordinators):
        platform.async_register_entity_service(
            SERVICE_SET_ILLUMINATOR_MODE,
            {
                vol.Required("mode"): vol.In(
                    ["On", "on", "Off", "off", "Auto", "auto"]
                ),
                # No default, so the method can tell a level that was asked for
                # from one that was not.
                vol.Optional("brightness"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=100)
                ),
            },
            "async_set_illuminator_mode",
        )

    platform.async_register_entity_service(
        SERVICE_PTZ_MOVE,
        {
            vol.Required("direction"): vol.In(sorted(PTZ_MOVE_CODES)),
            vol.Optional("speed", default=4): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=8)
            ),
            vol.Optional("duration", default=0.5): vol.All(
                vol.Coerce(float), vol.Range(min=0.1, max=10)
            ),
        },
        "async_ptz_move",
    )

    platform.async_register_entity_service(
        SERVICE_GET_OVERLAY_TEXT,
        {
            vol.Optional("group", default=1): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=100)
            ),
        },
        "async_get_overlay_text",
        supports_response=SupportsResponse.ONLY,
    )

    platform.async_register_entity_service(
        SERVICE_GET_CHANNEL_TITLE,
        {},
        "async_get_channel_title",
        supports_response=SupportsResponse.ONLY,
    )

    platform.async_register_entity_service(
        SERVICE_GET_CONFIG,
        {vol.Required("name"): vol.All(str, vol.Match(_CONFIG_NAME))},
        "async_get_config_service",
        supports_response=SupportsResponse.ONLY,
    )

    platform.async_register_entity_service(
        SERVICE_COMPARE_CONFIG,
        {vol.Required("filename"): vol.All(str, vol.Length(min=1))},
        "async_compare_config",
        supports_response=SupportsResponse.ONLY,
    )

    platform.async_register_entity_service(
        SERVICE_BACKUP_CONFIG,
        {vol.Optional("filename"): vol.All(str, vol.Length(min=1))},
        "async_backup_config",
        # OPTIONAL, not ONLY: the backup is useful on screen in Developer
        # Tools and useful as a file, and which one somebody wants depends on
        # whether they are looking or keeping.
        supports_response=SupportsResponse.OPTIONAL,
    )

    platform.async_register_entity_service(
        SERVICE_GOTO_PRESET_POSITION,
        {
            vol.Required("position", default=1): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=10)
            ),
        },
        "async_goto_preset_position",
    )


BACKCHANNEL_STREAM_INDEX = {
    BACKCHANNEL_STREAM_MAIN: 0,
    BACKCHANNEL_STREAM_SUB: 1,
    BACKCHANNEL_STREAM_SUB_2: 2,
}


def stream_disables_backchannel(
    disable_backchannel: bool,
    backchannel_stream: str = DEFAULT_BACKCHANNEL_STREAM,
    stream_index: int = 0,
    max_streams: int | None = None,
) -> bool:
    """Whether this stream's RTSP source should close the backchannel (#595, #1253).

    `disable_backchannel` closes it on every stream. Otherwise, selecting a
    specific stream closes the backchannel on all other streams so a dashboard
    watching Main does not hold the camera's single backchannel away from Sub.

    A chosen stream the channel does not have is treated as "All streams".
    Closing the backchannel on every stream it does have would be
    `disable_backchannel` by another name, with no explanation (#1272 review).
    """
    if disable_backchannel:
        return True
    wanted_index = BACKCHANNEL_STREAM_INDEX.get(backchannel_stream)
    if wanted_index is None:
        return False
    if max_streams is not None and wanted_index >= max_streams:
        return False
    return stream_index != wanted_index


def _coordinator_max_streams(coordinator) -> int | None:
    """Return the channel's stream count, or None when an uninitialised double lacks it."""
    getter = getattr(coordinator, "get_max_streams", None)
    if getter is None:
        return None
    try:
        return getter()
    except AttributeError:
        return None


# Whether the address is being asked for by Home Assistant's own player. A
# context variable, so go2rtc asking at the same moment, in a task of its own,
# is still given the note.
_ASKED_BY_PLAYER = contextvars.ContextVar("dahua_stream_asked_by_player", default=False)


def rtsp_stream_source(url: str, disable_backchannel: bool) -> str:
    """The RTSP URL handed to Home Assistant's stream consumers.

    go2rtc opens the RTSP backchannel (two-way audio) by default and holds it
    for as long as it streams. Doorbells only have one, so while HA watches,
    the doorbell shows a call in progress and the vendor app cannot talk.
    go2rtc reads the #backchannel=0 fragment and leaves the channel alone.
    FFmpeg does not: see DahuaCamera.async_create_stream.
    """
    if disable_backchannel:
        return url + "#backchannel=0"
    return url


# Where Home Assistant keeps a camera entity's Orientation: the entity
# registry's options, under the camera integration's own name. 1 is "No
# transform" (`homeassistant.components.stream.Orientation`, which follows the
# EXIF orientation tags, so the numbers are not Home Assistant's to change).
CAMERA_OPTIONS = "camera"
ORIENTATION_OPTION = "orientation"
NO_TRANSFORM = 1


def stream_is_transformed(registry_entry) -> bool:
    """Whether Home Assistant rotates, mirrors or flips this camera's stream.

    Set per camera entity, under the entity's settings. With anything but "No
    transform", Home Assistant's go2rtc integration stops handing go2rtc the
    camera's RTSP address and hands it an ffmpeg source built from it:

        ffmpeg:rtsp://...#video=h264#audio=copy#rotate=90

    The talk-back track belongs to the RTSP session with the camera, and an
    ffmpeg source has none. @mrhteriyaki measured it in #1254 on a
    DH-IPC-HDW3849H-AS-PV: the button was shown, the browser sent its
    microphone, and go2rtc had nowhere to forward it.

    An entity not in the registry yet, or one with no such option, is not
    transformed. A value that cannot be read as a number is treated as a
    transform: it is not the one value known to leave the stream alone.
    """
    options = getattr(registry_entry, "options", None) or {}
    orientation = (options.get(CAMERA_OPTIONS) or {}).get(ORIENTATION_OPTION)
    if orientation is None:
        return False
    try:
        return int(orientation) != NO_TRANSFORM
    except (TypeError, ValueError):
        return True


def two_way_audio_supported(
    can_be_talked_to: bool, disable_backchannel: bool, transformed: bool = False
) -> bool:
    """Whether Home Assistant may offer talking through this stream (#1162).

    Home Assistant 2026.11 sends the browser's microphone over WebRTC to its
    go2rtc, which forwards it on the RTSP backchannel of the stream source.
    That needs a device with somewhere to play it, and a stream source without
    #backchannel=0. Measured on a VTO2311R-WP.

    Which devices those are is the coordinator's `supports_talking`: a
    doorbell, or a directly connected camera that says it has an audio output
    (#177).

    And not while Home Assistant transforms the stream, which takes the
    backchannel away as surely as the option does: see `stream_is_transformed`
    (#1254).
    """
    return bool(can_be_talked_to) and not disable_backchannel and not transformed


class DahuaCamera(DahuaBaseEntity, Camera):
    """An implementation of a Dahua IP camera."""

    # Named on the class as well as in __init__ because the tests build cameras
    # with object.__new__ and set only the attributes they care about, so a new
    # one read by async_camera_image has to have a value without them.
    _media_channel: int | None = None
    _disable_backchannel: bool = False
    _player_source: str | None = None

    @property
    def extra_state_attributes(self):
        """The base attributes, plus what this stream actually carries.

        Put here rather than on a sensor of its own because a recorder has one
        camera entity per stream already, and twelve channels would otherwise
        mean twelve more entities to say something about streams that are right
        there. Added only where the device said, so a camera whose Encode table
        was refused grows nothing.
        """
        attributes = dict(super().extra_state_attributes or {})
        codec = self._coordinator.get_stream_codec(self._stream_index)
        if codec:
            attributes["video_codec"] = codec
        audio = self._coordinator.get_stream_has_audio(self._stream_index)
        if audio is not None:
            attributes["audio"] = audio
        # Which audio, which is what decides whether the talk button can play
        # anything (#1162): PCM at 16000 Hz is silence on a VTO3211D and G.711A
        # at 8000 Hz works. Read from the same Encode answer as the two above,
        # so no request is added.
        audio_codec = self._coordinator.get_stream_audio_codec(self._stream_index)
        if audio_codec:
            attributes["audio_codec"] = audio_codec
        audio_rate = self._coordinator.get_stream_audio_rate(self._stream_index)
        if audio_rate is not None:
            attributes["audio_sample_rate"] = audio_rate
        return attributes

    def __init__(
        self,
        coordinator: DahuaDataUpdateCoordinator,
        stream_index: int,
        config_entry,
        *,
        logical_channel: int | None = None,
        media_channel: int | None = None,
        display_name: str | None = None,
        unique_suffix: str | None = None,
        stream_stills: bool = False,
    ):
        """Initialize the Dahua camera."""
        DahuaBaseEntity.__init__(self, coordinator, config_entry)
        Camera.__init__(self)
        stream_name = coordinator.client.to_stream_name(stream_index)
        self._logical_channel = (
            coordinator.get_channel() if logical_channel is None else logical_channel
        )
        self._channel_number = (
            coordinator.get_channel_number() if media_channel is None else media_channel
        )
        # A dual-sensor camera names the media channel for both paths, so its
        # still stays on the sensor it was built for. Everything else asks the
        # coordinator when the still is fetched -- see _snapshot_channel.
        self._media_channel = media_channel
        self._coordinator = coordinator
        self._stream_stills = stream_stills
        self._name = display_name if display_name else stream_name
        suffix = unique_suffix or stream_name
        self._unique_id = coordinator.get_serial_number() + "_" + suffix
        self._stream_index = stream_index
        self._motion_status = False
        disable_backchannel = stream_disables_backchannel(
            bool(coordinator.channel_option(CONF_DISABLE_BACKCHANNEL, False)),
            coordinator.channel_option(
                CONF_BACKCHANNEL_STREAM, DEFAULT_BACKCHANNEL_STREAM
            ),
            stream_index,
            _coordinator_max_streams(coordinator),
        )
        # What the device is asked for, and the same with go2rtc's note on it.
        self._player_source = coordinator.client.get_rtsp_stream_url(
            self._channel_number, stream_index
        )
        self._stream_source = rtsp_stream_source(
            self._player_source, disable_backchannel
        )
        self._disable_backchannel = disable_backchannel
        self._refresh_talking()

    def _refresh_talking(self) -> None:
        """Hand Home Assistant the current answer to "can this be talked to".

        At build, and again after every poll: a camera that did not answer
        about its audio output at setup is asked again by a later poll, and
        the button has to turn up on the stream that already exists (#177).
        Home Assistant reads the capability each time the stream is opened.

        And when the entity joins Home Assistant and whenever its registry
        entry changes, because that is where the Orientation lives (#1254).
        At build there is no registry entry yet, so the first answer cannot
        know about a rotation.

        Assigned only when it changed, because assigning is what makes Home
        Assistant drop the value it holds.
        """
        if CameraEntityCapabilities is None:
            return
        supports_talking = getattr(self._coordinator, "supports_talking", None)
        wanted = CameraEntityCapabilities(
            two_way_audio=two_way_audio_supported(
                supports_talking is not None and supports_talking(),
                self._disable_backchannel,
                stream_is_transformed(getattr(self, "registry_entry", None)),
            )
        )
        if getattr(self, "_attr_camera_entity_capabilities", None) != wanted:
            self._attr_camera_entity_capabilities = wanted

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._refresh_talking()

    @callback
    def async_registry_entry_updated(self) -> None:
        """The Orientation is a registry option, so this is where it changes.

        Home Assistant writes the entity's state straight after calling this.
        """
        super().async_registry_entry_updated()
        self._refresh_talking()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._refresh_talking()
        super()._handle_coordinator_update()

    @property
    def unique_id(self):
        """Return the entity unique ID."""
        return self._unique_id

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Only the main stream is enabled to begin with.

        Every stream the device can serve gets an entity, whether or not it is
        enabled on the device, because which ones exist cannot be known without
        asking and asking costs a request per channel. Most people watch one stream
        per camera, so on an eleven channel recorder serving three streams each that
        was thirty three camera entities to go and delete by hand -- which the README
        said to do, in as many words.

        Created but not enabled is the difference: the entity is still listed, and
        anyone pointing a card at a sub stream turns it on once. Derived from the
        stream index rather than stored in `_attr_entity_registry_enabled_default`,
        so there is one place it can be wrong and it can be read off an instance
        without the entity machinery.

        This is consulted only when an entity is first registered, so nothing that
        already exists changes: an existing sub stream camera stays exactly as its
        owner left it.
        """
        return self._stream_index == 0

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ):
        """Return a still image response from the camera, or None if it refused.

        These devices refuse a snapshot under load, and a recorder refuses more
        often because every channel is competing for the same box. Letting that
        out of here turns an ordinary transient refusal into a failed
        `camera.snapshot` service call, which is what #290 is: an automation
        that saves a picture stops working for reasons that have nothing to do
        with the automation.

        Returning None is what Home Assistant expects from a camera that cannot
        produce an image right now, and it leaves the previous one in place
        rather than replacing it with an error.

        Only transport failures are caught. Anything else still comes out,
        because a bug in here should not be quietly turned into a blank frame.

        **A still can also be abandoned rather than refused.** Home Assistant
        gives a camera 10 seconds and then cancels, while this integration
        allows up to MAX_QUEUE_WAIT_SECONDS for a request slot and
        TIMEOUT_SECONDS for the device after that. The caller therefore gives
        up first, and it arrives here as a CancelledError, which is a
        BaseException and so passes straight through the handler below. Nothing
        was logged, Home Assistant answered the dashboard with its own
        "Unable to get image", and #1197 is what that costs: an HTTP 500 with
        an empty log and no way to tell a queue from a slow device. So the
        cancellation is reported on its way past, saying which of the two it
        was and never swallowing it.
        """
        # Reset first: this task may have served an earlier still, and a stale
        # True would describe that one rather than this.
        REQUEST_REACHED_DEVICE.set(False)
        started = time.monotonic()
        try:
            return await self._coordinator.client.async_get_snapshot(
                self._snapshot_channel()
            )
        except (ClientError, TimeoutError, asyncio.TimeoutError) as error:
            _LOGGER.debug("%s: could not fetch a snapshot: %s", self._name, error)
            return None
        except asyncio.CancelledError:
            # Only ever describes what was measured. Home Assistant giving up,
            # the entry unloading and Home Assistant shutting down all cancel
            # here, and naming a cause would be wrong for two of the three.
            if REQUEST_REACHED_DEVICE.get():
                _LOGGER.debug(
                    "%s: the still was given up on after %.1fs; the request had "
                    "reached the device and the device had not answered",
                    self._name,
                    time.monotonic() - started,
                )
            else:
                _LOGGER.debug(
                    "%s: the still was given up on after %.1fs without ever "
                    "being sent; it was still waiting for one of this host's "
                    "%d request slots",
                    self._name,
                    time.monotonic() - started,
                    MAX_CONCURRENT_REQUESTS_PER_HOST,
                )
            raise

    def _snapshot_channel(self) -> int:
        """The channel number this still is asked for.

        Not `_channel_number`, which numbers the stream. A device can number
        the two paths differently, and one did: see
        DahuaDataUpdateCoordinator.get_snapshot_channel and #1151.

        A dual-sensor camera was built with its media channel named for both
        paths, so that stands.

        getattr because the stand-in coordinators in the tests predate the
        question, and a camera built around one should still fetch a still
        rather than raise.
        """
        if self._media_channel is not None:
            return self._media_channel
        ask = getattr(self._coordinator, "get_snapshot_channel", None)
        if ask is None:
            return self._channel_number
        return ask()

    @property
    def use_stream_for_stills(self) -> bool:
        """Whether this channel's still is rendered from its stream.

        Decided once at setup -- see _stills_come_from_the_stream.
        """
        return self._stream_stills

    async def _async_stream_image(self) -> bytes | None:
        """This channel's still, rendered from its stream.

        What Home Assistant does for a camera with use_stream_for_stills, in the
        order it does it: the WebRTC provider where there is one, the decode
        worker otherwise. Written out rather than imported, because the function
        Home Assistant does it with is private to its camera component.
        `wait_for_next_keyframe` is False because this answers every frame of an
        MJPEG response, not a one-off snapshot.
        """
        if (provider := self.webrtc_provider) and (
            image := await provider.async_get_image(self)
        ) is not None:
            return image
        if not self.stream and CameraEntityFeature.STREAM in self.supported_features:
            self.stream = await self.async_create_stream()
        if self.stream:
            return await self.stream.async_get_image(wait_for_next_keyframe=False)
        return None

    async def handle_async_still_stream(self, request, interval):
        """Serve the MJPEG stream from wherever this channel's stills come from.

        Home Assistant consults `use_stream_for_stills` in `async_get_image` and
        in the snapshot service, but not here: this handler hands
        `async_camera_image` to `async_get_still_stream` directly, and
        `handle_async_mjpeg_stream` is built on this one. So a channel the
        recorder serves no snapshot for produced a blank
        `/api/camera_proxy_stream/` response however the flag was set -- and
        spent a recorder request on every frame of it, which is the starvation
        the flag exists to stop.

        Reported by rroller on #1072, who reproduced the first-frame callback
        against Home Assistant 2026.8: one snapshot call, no stream-image call,
        and no image despite an available stream.
        """
        if not self.use_stream_for_stills:
            return await super().handle_async_still_stream(request, interval)
        return await async_get_still_stream(
            request, self._async_stream_image, self.content_type, interval
        )

    @property
    def supported_features(self):
        """Flag supported features."""
        return CameraEntityFeature.STREAM

    async def stream_source(self):
        """Return the RTSP stream source, with go2rtc's note where it has one."""
        if _ASKED_BY_PLAYER.get() and self._player_source is not None:
            return self._player_source
        return self._stream_source

    async def async_create_stream(self):
        """Build Home Assistant's own player on the address without the note.

        HLS and `camera.record` open the address with FFmpeg, which sends the
        `#backchannel=0` fragment to the device as part of it. A VTO2211G
        answered 404, so the stream never opened and the recording never
        returned (#1327). FFmpeg does not ask for the talk channel, so it has
        no use for the note either.

        The base method asks `stream_source` for the address, so that is told
        who is asking. Correcting the finished stream with `update_source`
        instead asks it to restart: on Home Assistant 2026.9 that request
        outlives the first start, and `stop` then opens the camera again and
        never returns.
        """
        token = _ASKED_BY_PLAYER.set(True)
        try:
            return await super().async_create_stream()
        finally:
            _ASKED_BY_PLAYER.reset(token)

    @property
    def motion_detection_enabled(self):
        """Camera Motion Detection Status."""
        return self._coordinator.is_motion_detection_enabled()

    async def async_enable_motion_detection(self):
        """Enable motion detection in camera."""
        try:
            channel = self._logical_channel
            await self._coordinator.client.enable_motion_detection(channel, True)
            await self._coordinator.async_refresh()
        except TypeError:
            _LOGGER.debug(
                "Failed enabling motion detection on '%s'. Is it supported by the device?",
                self._name,
            )

    async def async_disable_motion_detection(self):
        """Disable motion detection."""
        try:
            channel = self._logical_channel
            await self._coordinator.client.enable_motion_detection(channel, False)
            await self._coordinator.async_refresh()
        except TypeError:
            _LOGGER.debug(
                "Failed disabling motion detection on '%s'. Is it supported by the device?",
                self._name,
            )

    @property
    def name(self):
        """Return the name of this camera."""
        return self._name

    async def async_set_infrared_mode(self, mode: str, brightness: int | None = None):
        """Handles the service call from SERVICE_SET_INFRARED_MODE to set infrared mode and brightness

        Through the same path the light entity and the mode select use. This
        called the v1 client method directly, so it got none of what that path
        has learnt: the fallback to Lighting_V2 on a channel whose `Lighting`
        writes the device refuses outright (measured on a DHI-NVR5464-16P-EI,
        403 `Authority:check failure.` on every channel over both transports),
        the refusal store that stops asking after one of those, and the
        read-back check that turns a write the device accepted and ignored into
        an error the caller sees. So on those channels the light entity worked
        and this service failed silently.
        """
        level_given = brightness is not None
        if not level_given:
            brightness = 100
        if self._logical_channel != self._coordinator.get_channel():
            # The SDT4E425's second sensor is a camera entity on another channel
            # of one coordinator. async_write_infrared_mode reads the profile,
            # the brightness bank, the Lighting_V2 row and the refusal store off
            # the coordinator's own channel, so it cannot address this one, and
            # its read-back would compare the wrong row. Keep the direct write,
            # which is what this entity has always done.
            await self._coordinator.client.async_set_lighting_v1_mode(
                self._logical_channel,
                mode,
                brightness,
                self._coordinator.get_infrared_profile(),
                self._coordinator.get_infrared_bank(),
            )
            await self._coordinator.async_refresh()
            return

        # async_write_infrared_mode refreshes the coordinator itself.
        await async_write_infrared_mode(
            self._coordinator,
            INFRARED_SERVICE_MODES[mode.lower()],
            brightness,
            level_given=level_given,
        )

    async def async_set_illuminator_mode(
        self, mode: str, brightness: int | None = None
    ):
        """Handles SERVICE_SET_ILLUMINATOR_MODE: illuminator mode and brightness.

        Uses the same resolved light index and brightness bank as the light
        entity, so the service and the toggle address the same physical light.

        And the same two rows on a camera that switches between Day and Night by
        itself: Auto handed back to Day alone leaves the light on at night.
        Each keeps its own level there unless one was asked for.

        Every row in one turn, shared with the light entity: two of these calls
        overlapping left Day off and Night on, and both said they had worked.
        """
        channel = self._logical_channel
        coordinator = self._coordinator
        async with coordinator.illuminator_lock(channel):
            rows = [
                (
                    coordinator.get_profile_mode(),
                    coordinator.get_illuminator_index(),
                    coordinator.get_illuminator_bank(),
                )
            ]
            # The coordinator's rows are its own channel's, and the SDT4E425's
            # second sensor is an entity on another.
            if channel == coordinator.get_channel():
                other = coordinator.get_illuminator_other_row()
                if other is not None:
                    rows.append(other)
            for profile, index, bank in rows:
                level = 100 if brightness is None else brightness
                if brightness is None and len(rows) > 1:
                    held = coordinator.data.get(
                        f"table.Lighting_V2[{channel}][{profile}][{index}]"
                        f".{bank}[0].Light"
                    )
                    level = held if held not in (None, "") else level
                await coordinator.client.async_set_lighting_v2_mode(
                    channel, mode, level, profile, index, bank
                )
        await self._coordinator.async_refresh()

    async def async_ptz_move(self, direction: str, speed: int, duration: float):
        """Move the camera in a direction for a moment.

        #534 and #720 both asked for this. Everything here drove ptz.cgi
        already, but only ever with GotoPreset, so a camera that can pan
        and tilt could only be sent to positions somebody had saved on it
        first.
        """
        code = PTZ_MOVE_CODES[direction]
        await self._coordinator.client.async_ptz_move(
            self._channel_number, code, speed, duration
        )
        # Not awaited, and not a full refresh: presses run one at a time, so
        # each one waited for the last one's poll of everything (#1326).
        self._coordinator.async_read_ptz_position_soon()

    async def async_goto_preset_position(self, position: int):
        """Go to a preset, over RPC2 on the models whose CGI refuses it."""
        channel = self._channel_number
        if uses_rpc2_presets(self._coordinator.get_model()):
            await self._coordinator.client.async_goto_preset_rpc2(1, position)
        else:
            await self._coordinator.client.async_goto_preset_position(channel, position)
        await self._coordinator.async_read_ptz_position()

    async def async_set_video_in_day_night_mode(self, config_type: str, mode: str):
        """Handles the service call from SERVICE_SET_DAY_NIGHT_MODE to set the day/night color mode"""
        channel = self._logical_channel
        # Same as the select: follow the write to whichever table took
        # it, so the select beside this service does not go stale (#1194).
        table = await self._coordinator.client.async_set_video_in_day_night_mode(
            channel, config_type, mode
        )
        self._coordinator.note_day_night_write_table(table)
        await self._coordinator.async_refresh()

    async def async_set_time(self, time=None):
        """Set the device's clock, defaulting to Home Assistant's own (#436).

        **This sets the whole device, not this channel.** A clock belongs to
        an address, so calling it against one channel of a recorder moves the
        recorder's clock and every channel on it.

        Local time, measured: a VTO2000A took the value as its own local time
        and applied no daylight saving shift on top. Home Assistant's local
        time is what goes out, so a device whose timezone is set to something
        else will end up reading Home Assistant's wall clock rather than its
        own. That is the behaviour this service is for, and the alternative
        is `set_ntp_server` on a device that has the field.
        """
        when = time or dt_util.now()
        # The device takes a naive local stamp, so an aware datetime is
        # converted rather than having its offset dropped: a caller passing
        # a UTC time should land on the right wall clock, not 11 hours out.
        if when.tzinfo is not None:
            when = when.astimezone(dt_util.DEFAULT_TIME_ZONE).replace(tzinfo=None)
        try:
            await self._coordinator.client.async_set_device_time(when)
        except DahuaWriteDeclined as declined:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="clock_not_accepted",
                translation_placeholders={
                    "device": self._coordinator.get_device_name(),
                    "reason": str(declined),
                },
            ) from declined
        except (Rpc2MethodRefused, ClientError, OSError) as error:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="clock_could_not_be_set",
                translation_placeholders={
                    "device": self._coordinator.get_device_name(),
                    "reason": str(error),
                },
            ) from error

    async def async_set_ntp_server(
        self, address: str, port: int = 123, update_period: int = None
    ):
        """Point the device at an NTP server (#436).

        A device whose NTP table holds no server yet is given the fields
        rather than refused: a VTO2000A reports only its timezone until
        something writes a server, and a doorbell is exactly what #436 asked
        about. A device that will not take them still fails loudly rather
        than being reported as done.

        Like `set_time`, this is the whole device and not one channel.
        """
        try:
            await self._coordinator.client.async_set_ntp_server(
                address, port=port, update_period=update_period
            )
        except (DahuaWriteDeclined, ValueError) as declined:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ntp_server_not_accepted",
                translation_placeholders={
                    "device": self._coordinator.get_device_name(),
                    "reason": str(declined),
                },
            ) from declined
        except (ClientError, OSError) as error:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ntp_server_could_not_be_set",
                translation_placeholders={
                    "device": self._coordinator.get_device_name(),
                    "reason": str(error),
                },
            ) from error

    async def async_play_audio(self, media_content_id: str, audio_format: str = None):
        """Play a clip through this channel's own speaker (#177).

        Three steps, each of which can fail for its own reason and says so:
        work out what was pointed at, convert it to the format asked for, and
        push it. The conversion uses Home Assistant's configured ffmpeg
        binary for every clip.

        `audio_format` is the caller's, with a default rather than a probe,
        because nothing measured so far says what a given speaker accepts.
        `audio.py` has the reasoning and the table.
        """
        clip_format = resolve_format(audio_format)
        url = await async_resolve_media(self.hass, media_content_id)
        audio = await async_transcode(self.hass, url, clip_format)
        try:
            await self._coordinator.client.async_play_audio(
                audio,
                clip_format.content_type,
                clip_format.byte_rate,
                self._channel_number,
            )
        except DahuaWriteDeclined as declined:
            # The device said no, which for this CGI can arrive as a 200.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="audio_declined",
                translation_placeholders={
                    "device": self._coordinator.get_device_name(),
                    "reason": str(declined),
                },
            ) from declined
        except (TimeoutError, asyncio.TimeoutError) as timeout:
            # Carries its own account of which limit ran out and why, and
            # that is the useful half of this message.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="audio_stopped",
                translation_placeholders={
                    "device": self._coordinator.get_device_name(),
                    "reason": str(timeout) or "it stopped taking audio",
                },
            ) from timeout
        except ClientError as error:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="audio_could_not_be_sent",
                translation_placeholders={
                    "device": self._coordinator.get_device_name(),
                    "reason": str(error),
                },
            ) from error

    async def async_reboot(self):
        """Handles the service call from SERVICE_REBOOT to reboot the device"""
        await self._coordinator.client.reboot()

    async def async_set_record_mode(self, mode: str):
        """Handles the service call from SERVICE_SET_RECORD_MODE to set the record mode"""
        channel = self._logical_channel
        await self._coordinator.client.async_set_record_mode(channel, mode)
        await self._coordinator.async_refresh()

    async def async_set_video_profile_mode(self, mode: str):
        """Handles the service call from SERVICE_SET_VIDEO_PROFILE_MODE to set profile mode to day/night"""
        channel = self._logical_channel
        model = self._coordinator.get_model()
        # Some NVRs like the Lorex DHI-NVR4108HS-8P-4KS2 change the day/night mode through a switch
        if any(substring in model for substring in ["NVR4108HS", "IPC-Color4K"]):
            await self._coordinator.client.async_set_night_switch_mode(channel, mode)
        else:
            # VideoInMode comes in three shapes, and this writes Config[0], which only
            # selects the profile in the ordinary one. On the IL (ConfigEx) and general
            # (Config[0]=2) shapes the write does not switch the profile: the #458
            # reporter's camera threw on it, and a recorder measured here accepted it
            # with 200 and rendered from the profile it was already on. Either way the
            # service cannot do what it says, so it refuses with a reason rather than
            # firing a write that errors or is silently ignored. The shape is read per
            # channel from the last poll, because one recorder carries all three at once.
            if not self._coordinator.video_profile_mode_is_writable():
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="video_profile_not_switchable",
                    translation_placeholders={
                        "device": self._coordinator.get_device_name(),
                        "shape": self._coordinator.describe_video_profile_shape(),
                    },
                )
            await self._coordinator.client.async_set_video_profile_mode(channel, mode)
        # The profile decides which Lighting row every light command writes to,
        # and the poll is what reads it back. Without this the next light
        # command in the same poll window is written to the row the camera is
        # not rendering from, where the device accepts and ignores it.
        await self._coordinator.async_refresh()

    async def async_adjustfocus(self, focus: str, zoom: str):
        """Handles the service call from SERVICE_SET_INFRARED_MODE to set zoom and focus"""
        await self._coordinator.client.async_adjustfocus_v1(focus, zoom)
        await self._coordinator.async_refresh()

    async def async_autofocus(self):
        """Ask the camera to focus without changing its zoom."""
        await self._coordinator.client.async_autofocus()

    async def async_set_privacy_masking(self, index: int, enabled: bool):
        """Handles the service call from SERVICE_SET_PRIVACY_MASKING to control the privacy masking

        The channel goes with it because one of the two tables this can write is
        channel scoped, and a recorder channel's covers are not channel 0's.
        """
        try:
            await self._coordinator.client.async_setprivacymask(
                index, enabled, self._coordinator.get_channel()
            )
        except ValueError as unknown_mask:
            # The camera has no mask at that index in either table, or would not
            # say. Raised rather than swallowed: the service used to answer
            # successfully while changing nothing (#1184).
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="privacy_mask_not_found",
                translation_placeholders={
                    "device": self._coordinator.get_device_name(),
                    "reason": str(unknown_mask),
                },
            ) from unknown_mask

    async def async_set_privacy_mode(self, enabled: bool):
        """Handles the service call from SERVICE_SET_PRIVACY_MODE to control the lens privacy mask"""
        await self._coordinator.client.async_set_privacy_mode(enabled)
        await self._coordinator.async_refresh()

    async def async_set_enable_channel_title(self, enabled: bool):
        """Handles the service call from SERVICE_ENABLE_CHANNEL_TITLE"""
        channel = self._logical_channel
        await self._coordinator.client.async_enable_channel_title(channel, enabled)

    async def async_set_enable_time_overlay(self, enabled: bool):
        """Handles the service call from SERVICE_ENABLE_TIME_OVERLAY"""
        channel = self._logical_channel
        await self._coordinator.client.async_enable_time_overlay(channel, enabled)

    async def async_set_enable_text_overlay(self, group: int, enabled: bool):
        """Handles the service call from SERVICE_ENABLE_TEXT_OVERLAY"""
        channel = self._logical_channel
        await self._coordinator.client.async_enable_text_overlay(
            channel, group, enabled
        )

    async def async_set_enable_custom_overlay(self, group: int, enabled: bool):
        """Handles the service call from SERVICE_ENABLE_CUSTOM_OVERLAY"""
        channel = self._logical_channel
        await self._coordinator.client.async_enable_custom_overlay(
            channel, group, enabled
        )

    async def async_set_enable_all_ivs_rules(self, enabled: bool):
        """Handles the service call from SERVICE_ENABLE_ALL_IVS_RULES"""
        channel = self._logical_channel
        await self._coordinator.client.async_set_all_ivs_rules(channel, enabled)

    async def async_enable_ivs_rule(self, index: int, enabled: bool):
        """Handles the service call from SERVICE_ENABLE_IVS_RULE"""
        channel = self._logical_channel
        await self._coordinator.client.async_set_ivs_rule(channel, index, enabled)

    async def async_vto_open_door(self, door_id: int):
        """Handles the service call from SERVICE_VTO_OPEN_DOOR"""
        # The service is offered on every camera entity, and the Open Door
        # button is only created on a doorbell; aimed at anything else the CGI
        # endpoint is not there and the user gets a raw HTTP error. The sibling
        # cancel-call service says which device it is for, so this one does too.
        # getattr because tests build stand-in coordinators without the method.
        is_doorbell = getattr(self._coordinator, "is_doorbell", None)
        if is_doorbell is not None and not is_doorbell():
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="open_door_needs_a_doorbell",
                translation_placeholders={
                    "device": self._coordinator.get_device_name()
                },
            )
        await self._coordinator.client.async_access_control_open_door(door_id)

    async def async_vto_cancel_call(self):
        """Handles the service call from SERVICE_VTO_CANCEL_CALL to cancel VTO calls"""
        # The service is offered on every camera entity, and only a doorbell
        # ever has a VTO client: on anything else this is None, and so was the
        # error -- AttributeError on NoneType, with a traceback and no clue that
        # the wrong entity had been picked. A doorbell between reconnects lands
        # here too.
        vto_client = self._coordinator.get_vto_client()
        if vto_client is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="no_vto_connection_for_service",
                translation_placeholders={
                    "device": self._coordinator.get_device_name()
                },
            )
        try:
            await vto_client.cancel_call()
        except CancelCallRefused as refused:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cancel_call_refused",
                translation_placeholders={"reason": str(refused)},
            ) from refused

    async def async_vto_call(self, room: str):
        """Handles the service call from SERVICE_VTO_CALL to ring a room from a VTO"""
        # Offered on every camera entity, like open door, and for the same reason
        # it says so when aimed at something that is not a doorbell rather than
        # leaving the user an RPC2 refusal from a camera that has no VideoTalkPhone.
        is_doorbell = getattr(self._coordinator, "is_doorbell", None)
        if is_doorbell is not None and not is_doorbell():
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="vto_call_needs_a_doorbell",
                translation_placeholders={
                    "device": self._coordinator.get_device_name()
                },
            )
        try:
            await self._coordinator.client.async_vto_call(room)
        except Rpc2MethodRefused as refused:
            # The device's own reason, code and message, is the useful part: a
            # room it does not know and a login it will not take read the same
            # from here otherwise.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="vto_call_refused",
                translation_placeholders={"room": room, "reason": str(refused)},
            ) from refused

    async def async_set_service_set_channel_title(self, text1: str, text2: str):
        """Handles the service call from SERVICE_SET_CHANNEL_TITLE to set profile mode to day/night"""
        channel = self._logical_channel
        await self._coordinator.client.async_set_service_set_channel_title(
            channel, text1, text2
        )

    async def async_get_overlay_text(self, group: int) -> dict:
        """Read back the overlay text this camera is showing.

        #461. Five services write overlays and none of them read one, so
        the text could be set from here and never asked about again, and
        it can be changed on the camera itself as well.

        The two names mirror the services that write them, which is the
        only thing that makes them guessable: set_text_overlay writes
        CustomTitle and set_custom_overlay writes UserDefinedTitle.
        Reading them back under the writer's name rather than the table's
        keeps the pair usable together.
        """
        channel = self._logical_channel
        data = await self._coordinator.client.async_get_video_widget()
        return {
            "text_overlay": dahua_utils.parse_overlay_lines(
                data.get(
                    "table.VideoWidget[{0}].CustomTitle[{1}].Text".format(
                        channel, group
                    )
                )
            ),
            "custom_overlay": dahua_utils.parse_overlay_lines(
                data.get(
                    "table.VideoWidget[{0}].UserDefinedTitle[{1}].Text".format(
                        channel, group
                    )
                )
            ),
        }

    async def async_get_channel_title(self) -> dict:
        """Read back this channel's title overlay.

        #980, the companion to set_channel_title the way get_overlay_text is to
        the overlay setters. A separate service rather than another key on
        get_overlay_text so #461's response shape does not change, and because
        the title has no overlay group to pass. Reads the same ChannelTitle
        table the add flow already reads, and returns "" rather than null for a
        channel the device does not list, so a template can use it directly.
        """
        titles = dahua_utils.parse_channel_titles(
            await self._coordinator.client.async_get_config("ChannelTitle")
        )
        return {"channel_title": titles.get(self._logical_channel, "")}

    async def async_get_config_service(self, name: str) -> dict:
        """Read any configuration table from the device, for diagnostics.

        A deliberate read-only escape hatch: this integration wraps the common
        config tables, but a device has many model-specific ones it does not,
        and inspecting them meant enabling debug logging. getConfig cannot change
        the device, so unlike an arbitrary-CGI passthrough this cannot be used to
        write, which matters here -- several config writes on these devices are
        irreversible or accepted-but-ignored.

        The name is validated by the service schema (_CONFIG_NAME) before this
        runs, because it goes straight into the getConfig URL and an unchecked
        name could append another CGI parameter.
        """
        # The name is the caller's, so the request is counted as `(custom)`
        # and the name itself stays out of the diagnostics file (#1248).
        with request_tally.custom_request():
            return {"config": await self._coordinator.client.async_get_config(name)}

    async def async_compare_config(self, filename: str) -> dict:
        """What has changed on this device since a backup was taken.

        A backup nobody can compare against is a file, not a tool. The question
        people actually have is "what moved since I took this", and answering it
        by hand means diffing a few hundred keys across up to nineteen tables.

        It matters more here than in most places because several Dahua config
        writes cannot be undone from Home Assistant -- VideoAnalyseRule enables
        over CGI and will not disable, and some writes are accepted and then
        ignored. The discipline that works on this hardware is to record the
        settings, make one change, and look at what actually moved. This is the
        looking.

        Read-only at both ends: it re-reads the same tables `backup_config`
        reads, and the file is opened through the same allowlist.
        """
        if not self.hass.config.is_allowed_path(filename):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="backup_path_not_allowed",
                translation_placeholders={"filename": filename},
            )
        try:
            saved = await self.hass.async_add_executor_job(_read_backup, filename)
        except (OSError, ValueError) as error:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="backup_could_not_be_read",
                translation_placeholders={
                    "filename": filename,
                    "reason": str(error),
                },
            ) from error

        if not isinstance(saved, dict) or not isinstance(saved.get("tables"), dict):
            # Named rather than treated as an empty backup, which would report
            # every setting as newly appeared and read as a catastrophe.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="backup_is_not_a_backup",
                translation_placeholders={"filename": filename},
            )

        current = await self.async_backup_config()
        diff = _compare_tables(saved["tables"], current["tables"])
        answer = _count_and_cap(diff, COMPARISON_LIMIT)
        answer["backup_taken"] = saved.get("created")
        answer["compared_at"] = current["created"]
        answer["backup_device"] = saved.get("device")
        answer["device"] = current["device"]
        # A table the device has stopped serving is reported here rather than as
        # several hundred vanished keys, because that is what it means.
        answer["refused_now"] = current["refused"]
        answer["refused_when_backed_up"] = saved.get("refused", [])
        return answer

    async def async_backup_config(self, filename: str | None = None) -> dict:
        """Read back every setting this integration can change.

        Asked for because a Dahua config write is frequently not reversible
        from here: VideoAnalyseRule enables over CGI and will not disable, and
        several writes are accepted and then ignored. Once something has
        changed there is often no way to find out what it used to be, and the
        device's own interface does not keep history either.

        So this is a backup in the useful sense -- a record of what the
        settings were -- rather than anything that can restore them by itself.
        Restoring means setting them back one at a time, and this says what to
        set them to. Claiming more than that would be a lie: the write side
        cannot put several of these back.

        Scope is BACKED_UP_TABLES, which is every table with a write path in
        this integration, kept honest by a test rather than by hand. A table
        the device does not serve comes back empty -- async_get_config returns
        {} for a refused read -- so it is reported under `refused` rather than
        silently missing, because "this model has no such table" and "the
        backup skipped it" look identical otherwise.

        With a filename it also writes the backup as JSON, through the same
        allowlist Home Assistant puts on every other path an integration
        writes to. Without one it just returns, which is what Developer Tools
        shows.

        **It covers the whole device, not one channel.** `getConfig` reads a
        whole table and most of these have no per-channel form, so running this
        against one channel of a recorder returns every channel's values --
        measured as 390 VideoColor keys across twelve channels on a
        DHI-NVR5464-16P-EI. That makes one call per device enough, and it makes
        the channel the call was made from almost irrelevant, which is why the
        answer says so rather than labelling itself with that channel.
        """
        tables: dict = {}
        refused: list = []
        for name in BACKED_UP_TABLES:
            answer = await self._coordinator.client.async_get_config(name)
            if answer:
                tables[name] = _redacted(answer)
            else:
                refused.append(name)

        backup = {
            "created": dt_util.utcnow().isoformat(),
            "device": {
                "name": self._coordinator.get_device_name(),
                "model": self._coordinator.get_model(),
                "firmware": self._coordinator.get_firmware_version(),
                # The channel this was *run from*, which is not the channel the
                # backup is of -- see `covers` below. Named as such because the
                # first version called it "channel" beside a table holding
                # every channel on the recorder, and that reads as a per
                # channel backup to anybody restoring from it.
                "read_from_channel": self._coordinator.get_channel(),
            },
            # Measured on a DHI-NVR5464-16P-EI the day this shipped: running
            # this against one channel returned VideoColor carrying all twelve
            # of the recorder's channels, 390 keys. getConfig reads a whole
            # table; there is no per-channel form of most of these. So the
            # backup is of the device, and saying so is the difference between
            # a useful record and a misleading one.
            "covers": (
                "every channel of this device. These are whole-table reads, so "
                "a table here holds the values for all channels, not only the "
                "one this was run from."
            ),
            "tables": tables,
            # Named, not omitted. See the docstring.
            "refused": refused,
        }

        if filename:
            # The same check camera snapshots use. Without it a service call
            # could write anywhere the Home Assistant process can reach.
            if not self.hass.config.is_allowed_path(filename):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="backup_path_not_allowed",
                    translation_placeholders={"filename": filename},
                )
            try:
                await self.hass.async_add_executor_job(_write_backup, filename, backup)
            except OSError as error:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="backup_could_not_be_written",
                    translation_placeholders={
                        "filename": filename,
                        "reason": str(error),
                    },
                ) from error
            backup["written_to"] = filename

        return backup

    async def async_set_service_set_text_overlay(
        self,
        group: int,
        text1: str = "",
        text2: str = "",
        text3: str = "",
        text4: str = "",
        lines: list | None = None,
    ):
        """Handles the service call from SERVICE_SET_TEXT_OVERLAY.

        `lines` is the way to write more than four (#312): the four numbered
        fields were the whole service until now, and a camera in that issue
        takes fourteen. They are kept so every existing automation calls this
        exactly as before.

        Giving both is refused rather than resolved. Either answer throws away
        text somebody typed, and a service that quietly drops half its input
        is the failure this issue is already about.
        """
        numbered = [text1, text2, text3, text4]

        if lines is not None and any(numbered):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="overlay_lines_and_numbered_text",
            )

        channel = self._logical_channel
        await self._coordinator.client.async_set_service_set_text_overlay(
            channel, group, *(numbered if lines is None else lines)
        )

    async def async_set_service_set_custom_overlay(
        self, group: int, text1: str, text2: str
    ):
        """Handles the service call from SERVICE_SET_CUSTOM_OVERLAY to set profile mode to day/night"""
        channel = self._logical_channel
        await self._coordinator.client.async_set_service_set_custom_overlay(
            channel, group, text1, text2
        )
