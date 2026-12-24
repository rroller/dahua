"""The per channel coordinator, and the pure functions that read a device.

Where Home Assistant expects an integration's coordinator to live, which is the
`common-modules` quality scale rule. It was in __init__.py together with the
config entry lifecycle and the host level machinery that is now host.py.

The helpers above the class are pure: given what a device said, what does it mean.
They are module level rather than methods because a test can then call them
without building a coordinator at all, which is what most of the suite does with
them.
"""

from collections import deque
from datetime import time as datetime_time
from datetime import timedelta
from enum import Enum
from typing import Any, Dict
import asyncio
import hashlib
import logging
import re
import time

from aiohttp import ClientError, ClientResponseError, ClientSession

from homeassistant.components.tag import async_scan_tag
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import dahua_utils
from . import refusals
from .audio import (
    AUDIO_CONTROLS,
    audio_row_owner,
    audio_table_prefix,
)
from .client import (
    VIDEO_IN_DAY_NIGHT,
    VIDEO_IN_OPTIONS,
    VTH_PHONE_TABLE,
    DahuaClient,
    _describe_client_error,
    parse_alarm_inputs,
    parse_storage_disks,
    rpc2_refusal_is_a_failed_login,
    rpc2_refusal_is_a_stale_login,
)
from .late import async_notify_capability_discovered, async_notify_late_work_settled
from .profile import (
    DAY_NIGHT_SWITCH_PROFILES,
    PROFILE_MANAGEMENT_VALUES_BY_OPTION,
    ProfileScheduleTimes,
    profile_switches_by_itself,
    resolve_profile_management_mode,
    resolve_profile_schedule_times,
    video_in_mode_channel_is_rejected,
)
from .rpc2 import Rpc2MethodRefused
from .const import (
    CAMERA,
    CONF_AREA,
    CONF_AUTHORIZED_HOLD_TIME,
    CONF_AUTHORIZED_PLATES,
    CONF_AUTO_DETECT_CHANNEL,
    CONF_SNAPSHOT_CHANNEL_FROM_ZERO,
    CONF_MANUAL_SECURITY_LIGHT,
    CONF_MANUAL_SIREN,
    CONF_NVR_ACTIVE_DETERRENCE,
    CONF_SCAN_INTERVAL,
    CONF_RPC2_OVER_DHIP,
    CONF_REQUIRE_REPORTED_SERIAL,
    VTH_PHONE_SETTINGS,
    CONF_USE_RPC2,
    CONF_POLL_VIDEO_MOTION,
    DEFAULT_AUTHORIZED_HOLD_TIME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_DAHUA_ANPR_RECOGNIZED,
    EVENT_DAHUA_FACE_RECOGNITION,
    FIRMWARE_UPGRADE_REFRESH_SECONDS,
    ISSUE_URL,
    LIGHT,
    MIN_SCAN_INTERVAL,
    NUMBER,
    SELECT,
    SENSOR,
    SWITCH,
    UPDATE,
    TIME,
    TEXT,
    DOORBELL_CHIME_OPTION_BY_TYPE,
    EXPOSURE_ANTI_FLICKER_OPTION_BY_VALUE,
    EXPOSURE_ANTI_FLICKER_VALUE_BY_OPTION,
    EXPOSURE_COMPENSATION_MAX,
    EXPOSURE_COMPENSATION_MIN,
    EXPOSURE_MODE_OPTION_BY_VALUE,
    EXPOSURE_MODE_OPTIONS,
    EXPOSURE_MODE_OPTIONS_BY_ANTI_FLICKER,
    EXPOSURE_MODE_VALUE_BY_OPTION,
    LEGACY_EXPOSURE_MODE_OPTION_BY_VALUE,
    LEGACY_EXPOSURE_MODE_OPTIONS,
    LEGACY_EXPOSURE_MODE_VALUE_BY_OPTION,
    VIDEO_COLOR_STYLE_OPTION_BY_VALUE,
    VIDEO_COLOR_STYLE_VALUE_BY_OPTION,
    VIDEO_IMAGE_CONTROL_FIELDS,
    VIDEO_IMAGE_CONTROL_TABLE,
    VIDEO_IMAGE_CONTROL_TABLES,
)
from .dahua_utils import cloud_upgrade_version, parse_event
from .deterrence import (
    product_definition_supports_security_light,
    product_definition_supports_siren,
    security_light_definition_failure_reason,
    siren_definition_failure_reason,
)
from .host import (
    MAX_AUTH_REFUSALS,
    host_auth_budget_exhausted,
    MAX_BACKOFF_DOUBLINGS,
    _CAPABILITY_REFUSALS_REPORTED,
    _acquire_connector,
    _async_get_host_uptime_generation,
    _host_stream,
    _release_connector,
    _release_host_stream,
    async_alarm_input_carrier,
    async_device_is_zero_indexed,
    async_refresh_host_subscription,
    async_record_host_auth_refusal,
    async_record_host_failure,
    async_record_host_success,
    event_stream_retry_delay,
    stream_lifetime,
)
from .illuminator_restore import IlluminatorRestoreStore, ChannelLightingSnapshotStore
from .infrared import scheme_holding_infrared
from .ivs import ivs_discovery_diagnostics, ivs_rules_for_channel
from .model_profiles import is_sdt4e425
from .vto import DahuaVTOClient

_LOGGER: logging.Logger = logging.getLogger(__package__)

# A capability probe that times out has told us what an errored probe tells us:
# this device will not serve that call, so do not offer the entity. Timeouts are
# not aiohttp.ClientError -- asyncio.TimeoutError is the builtin -- so before
# this they escaped the probe, hit the outer handler, and failed the whole
# config entry with ConfigEntryNotReady. One slow capability check took the
# device down and Home Assistant retried it forever. See #594 and #631.
PROBE_FAILED = (ClientError, TimeoutError)


def probe_failure_is_temporary(exception) -> bool:
    """Whether a failed probe is the device failing, not the device saying no.

    A timeout or a dropped connection has no status and always was. A 5xx is
    the same thing with a status on it: the device took the question and broke
    answering it, which says nothing about whether it has the table. 501 is
    the exception, because that is how a device says an endpoint is not there
    (`CONFIG_CGI_ABSENT`). 408 and 429 are it asking to be asked later.

    Everything else with a status is an answer: 403 is the account's rights,
    400 and 404 are a table or a path the device does not serve.
    """
    status = getattr(exception, "status", None)
    if status is None:
        return not getattr(exception, "answered", False) and (
            getattr(exception, "code", None) is None
        )
    return status in (408, 429) or (status >= 500 and status != 501)


# How many later polls will re-ask a capability question the device never
# answered. Silence is not an answer (#1057), but it cannot be chased for ever
# either: on the recorder in #1043 twelve probes went unanswered, and asking all
# of them on every poll would spend twelve timeouts a cycle instead of twelve
# once. Three is chosen from what that install measured, where the set of probes
# that failed was different on every run, so an answer that exists turns up
# within a couple of attempts or the device is genuinely mute.
MAX_CAPABILITY_RETRIES = 3

# How long after the last movement command the position is read (#1326). Long
# enough that a run of presses costs one read rather than one each.
PTZ_POSITION_DELAY_SECONDS = 2

# One card per device, naming the channels whose main stream a browser cannot
# be given.
#
# Per channel was the first shape and it was wrong. Measured on a
# DHI-NVR5464-16P-EI: eight of its twelve channels carry H.265 with no audio,
# so that would raise eight cards on an install whose owner views sub streams
# and has never noticed. One card that names them is the same information
# without the pile.
ISSUE_WEBRTC_CANNOT_PLAY = "webrtc_cannot_play_{0}"

# Which channels of each host are in that state, so the one card can name them.
# Channels of a recorder set up concurrently, so each adds its own verdict and
# the card is rewritten each time: an early partial list is replaced rather than
# duplicated, because the issue id is the same.
_HOST_UNPLAYABLE: dict = {}

# Where an indoor monitor's camera links live in the poll's data: see
# client.vth_camera_links for the shape.
VTH_CAMERA_LINKS = "vth.camera_links"

# The one key each disarming switch reads, named once so the probe that decides
# whether to create the switch and the accessor that fills it cannot drift. A
# device that does not report the key cannot answer the switch, so the probe
# asks for exactly what the accessor will go looking for.
#
# Both tables are unindexed, measured on a DHI-NVR5464-16P-EI:
# `table.DisableLinkage.Enable=false` for the whole box rather than per
# channel.
DISARMING_LINKAGE_ENABLE = "table.DisableLinkage.Enable"
EVENT_NOTIFY_ENABLE = "table.DisableEventNotify.Enable"

# The one key the cloud connection switch reads, and the one its probe judges
# on. VSP_PaaS is Dahua's easy4ip connection, the one a DMSS call arrives
# over. A VTO2000A answers HTTP 500 for this table while serving T2UServer,
# and T2UServer is a different feature: turning that one off does not stop a
# DMSS call (#591).
CLOUD_CONNECTION_ENABLE = "table.VSP_PaaS.Enable"

# The one key the H.265 Auto Switch reads, and the one its probe judges on.
# Unindexed: one setting for the whole recorder.
H265_AUTO_SWITCH_ENABLE = "table.SyncLocalityConfig.H265Enable"

# The keys the doorbell chime select reads (#1258), and the first is the one
# its probe judges on. Unindexed, measured on an AD410: a doorbell has one
# chime output, and `table.ExternalDoorBell.Type=1` is the whole address.
DOORBELL_CHIME_TYPE = "table.ExternalDoorBell.Type"
DOORBELL_CHIME_TIME = "table.ExternalDoorBell.Time"

# The one key the AI tour switch reads, per channel. IntelliTour is indexed by
# channel and a channel with no tour plan is reported as a null row rather than
# left out, so the presence of this exact key is what says the channel has a
# tour (#1051, measured on a DH-SDT6E432-8P-MB-A-PV1 whose row [0] is null and
# whose row [1] carries Enable).
INTELLI_TOUR_ENABLE = "table.IntelliTour[{0}].Enable"

# The coaxial probe deliberately only treats an HTTP error response as "not
# supported"; a connection failure there should still fail setup. Timeouts join
# it for the reason above, without widening the rest.
PROBE_REFUSED = (ClientResponseError, TimeoutError)


def vto_retry_state(
    lived_seconds: float, consecutive_failures: int, received_data: bool
) -> tuple:
    """How long to wait before re-attaching to a doorbell, and the new count.

    The doorbell's event connection had two fixed delays -- five seconds after a
    disconnect, thirty after a failure -- and no notion of a device that is
    simply refusing. A doorbell that has been unplugged was therefore contacted
    2,880 times a day, forever, where the same device as an IP camera would have
    been backed off to one attempt every ten minutes.

    The rule is the one the camera stream already uses, and it judges on whether
    the device spoke rather than on how long the socket lasted: `received_data`
    resets the count and makes the lifetime count for something, and its absence
    means this attach achieved nothing however long it sat there.
    """
    failures = 0 if received_data else consecutive_failures + 1
    delay = event_stream_retry_delay(
        stream_lifetime(lived_seconds, received_data), failures, received_data
    )
    return delay, failures


# A single missed poll is a blip -- a snapshot timing out, a device busy writing
# to disk -- and backing off on one would make the integration feel sluggish for
# no reason. Past that, the device is not answering and polling it on the
# configured cadence only adds to whatever is wrong.
FAILURES_BEFORE_BACKOFF = 2

# However long the poll interval is, never leave a failing device unpolled for
# longer than this, or a device that recovers stays missing for an afternoon.
POLL_BACKOFF_CAP = timedelta(minutes=15)


def failure_backoff(base: timedelta, consecutive: int) -> timedelta:
    """The interval to poll at, given this many consecutive failures.

    Returns the configured interval until the failures stop looking incidental,
    then doubles per failure up to a ceiling.
    """
    if consecutive <= FAILURES_BEFORE_BACKOFF:
        return base
    doublings = min(consecutive - FAILURES_BEFORE_BACKOFF, MAX_BACKOFF_DOUBLINGS)
    # Never shorter than the interval the user asked for: someone already
    # polling every half hour is not the problem this is here to solve, and
    # backing "off" to something faster would be worse than doing nothing.
    return min(base * (2**doublings), max(POLL_BACKOFF_CAP, base))


# Lighting_V2 lists a device's lights by index, and the index order is not the
# same on every model. The device names each one in LightType, so it does not
# have to be guessed.
WHITE_LIGHT = "WhiteLight"
INFRARED_LIGHT = "InfraredLight"

MAX_LIGHTING_V2_LIGHTS = 4

# A light's brightness lives in one of several named banks, and which one is not
# the same for every light or every model. MiddleLight first, so a device that
# exposes more than one keeps the bank this integration has always used.
LIGHT_BRIGHTNESS_BANKS = ("MiddleLight", "NearLight", "FarLight")


def illuminator_brightness_bank(
    data: dict, channel: int, profile_mode, light_index: int
) -> str:
    """Which brightness bank this light actually uses on this device.

    The bank was hardcoded to MiddleLight, which is right for the infrared
    emitter on most models and frequently wrong for the white one. Measured:
    an IPC-HFW2449T-AS-IL reports `[0] InfraredLight -> MiddleLight` but
    `[1] WhiteLight -> NearLight`, and a DHI-NVR5464-16P-EI channel reports a
    WhiteLight row with no brightness bank at all.

    Since #652 the illuminator writes to the row the device calls white, so a
    hardcoded MiddleLight now aims brightness at a bank that row may not have.

    Falls back to MiddleLight when the device names none, which is what every
    caller did before this existed.
    """
    for bank in LIGHT_BRIGHTNESS_BANKS:
        key = "table.Lighting_V2[{0}][{1}][{2}].{3}[0].Light".format(
            channel, profile_mode, light_index, bank
        )
        if key in data:
            return bank
    return LIGHT_BRIGHTNESS_BANKS[0]


def infrared_brightness_bank(data: dict, channel: int, profile) -> str:
    """Which brightness bank this channel's infrared emitter really uses.

    The v1 `Lighting` table has the same problem the v2 one had, and the fix for
    v2 (#652, `illuminator_brightness_bank`) never reached it: `MiddleLight[0].Light`
    was hardcoded in the write and in both readers.

    Measured on a DHI-NVR5464-16P-EI, channel 3:

        table.Lighting[3][0].FarLight[0].Light=50
        table.Lighting[3][0].NearLight[0].Light=50
        table.Lighting[3][0].Mode=Auto          <- and no MiddleLight at all

    while channel 6 of the same recorder has MiddleLight and no other bank. So
    naming the wrong one makes the device answer 200 with the body "Error", which
    read as success, and makes the level read as nothing at all.

    Returns None when the row has no brightness bank at all, which is a doorbell:
    a VTO2000A and a VTO2202F serve Lighting[0][0] as Mode only, with no
    MiddleLight/NearLight/FarLight field (measured; #963). Defaulting to
    MiddleLight there sent the write a `MiddleLight[0].Light` term for a field the
    row does not have, and the device threw on it. None means the caller writes the
    mode alone.
    """
    for bank in LIGHT_BRIGHTNESS_BANKS:
        key = "table.Lighting[{0}][{1}].{2}[0].Light".format(channel, profile, bank)
        if key in data:
            return bank
    return None


def infrared_v2_row(
    data: dict, channel: int, profile_mode, *, banked_only: bool = False
):
    """(profile, index, bank) for this channel's infrared emitter in Lighting_V2.

    None when the device serves no such row, which is the signal to use the v1
    `Lighting` table instead.

    **Why this exists.** Measured on a DHI-NVR5464-16P-EI, with every write setting
    a field to the value it already held:

        Lighting_V2[11][0][0].Mode  (LightType=InfraredLight)   200 'OK'
        Lighting_V2[1][0][0].Mode   (LightType=InfraredLight)   200 'OK'
        Lighting[11][0].Mode                                    403 'Authority:check failure.'
        Lighting[1][0].Mode                                     403 'Authority:check failure.'

    and then with a real change, which is the part that settles it: v2
    `Mode` moved `ZoomPrio` -> `Manual` and read back `Manual`. So on that recorder
    the infrared emitter is writable through v2 and refused through v1, and the
    integration only ever wrote v1. Twelve of its fifteen channels have no v2 row
    and keep the old path, where the refusal is real.

    The index is found by what the device calls the row rather than assumed,
    exactly as `illuminator_light_index` does for the white light: channel 11
    reports index 0 as `InfraredLight` and 1 as `WhiteLight`. The bank comes from
    the row too -- channel 11's infrared carries `NearLight` and `FarLight` while
    channel 1's carries `MiddleLight`.

    The live profile is tried first and then 0, the same fallback
    `infrared_profile` uses, because a device can serve nine profiles (channel 11
    reports 0 through 8) and the poll only holds the one it reads.

    `banked_only` steps over a row that names infrared and has no brightness
    bank. It is for a channel that declares a banked emitter somewhere: there
    the bankless row is a stub for an emitter that is not fitted. A channel with
    no banked declaration has nothing better, so its row is still answered, with
    the first bank name.
    """
    for profile in dict.fromkeys([str(profile_mode), "0"]):
        profile_prefix = "table.Lighting_V2[{0}][{1}][".format(channel, profile)
        for index in range(MAX_LIGHTING_V2_LIGHTS):
            base = "{0}{1}].".format(profile_prefix, index)
            if data.get(base + "LightType") != INFRARED_LIGHT:
                continue
            bank = next(
                (
                    candidate
                    for candidate in LIGHT_BRIGHTNESS_BANKS
                    if base + candidate + "[0].Light" in data
                ),
                None,
            )
            if bank is None:
                if banked_only:
                    continue
                bank = LIGHT_BRIGHTNESS_BANKS[0]
            return (profile, index, bank)
        # Do not borrow profile 0's infrared row when the active profile is
        # explicitly present in Lighting_V2 and has no usable InfraredLight.
        if any(key.startswith(profile_prefix) for key in data):
            return None
    return None


def infrared_transport(v2_row, v1_refused: bool) -> str:
    """Which lighting table to drive this channel's infrared through: "v1" or "v2".

    v1 unless the device has refused it outright for this channel *and* serves a
    v2 row to fall back to.

    **The order matters and the obvious rule is wrong.** The first version of this
    preferred v2 wherever a v2 row existed, which decides from what a device
    *reports it has*. Deciding from what the device *accepts* instead keeps every
    working camera where it is and only moves the ones that have actually refused.
    That is the shape this codebase has arrived at independently three times --
    `_HOST_CGI_CONFIG_ABSENT`, `_RPC2_TABLE_UNAVAILABLE` and `refusals` all learn
    from the device rather than from a claim -- while the fifteen capabilities
    still gated on a model string are the recurring bug class (#570, #676, #690).

    **But "refused" is not the only way a device says no, and this rule used to
    miss the other way.** It was written when the IPC-T5442TM-AS-6mm in #647 was
    only *presumed* to accept v1, and the note here said a v2 write had been proved
    to move the mode but never the light. Both halves have since been measured on
    that camera, and they go the other way:

        setConfig&Lighting[0][0].Mode=Manual        200 'OK'
        getConfig&name=Lighting       [0][0].Mode=Manual   <- the write is stored
        getConfig&name=Lighting_V2 [0][0][0].Mode=Off      <- and the LED is dark
        setConfig&Lighting_V2[0][0][0].Mode=Manual  turns the physical emitter on

    So on that firmware the two tables are unlinked -- they do not even carry the
    same number of profiles, four against three -- and v1 is a store that answers
    `OK` and drives nothing. A rule that only learns from a refusal can never leave
    it, because it is never refused.

    This function is unchanged by that, deliberately: v1 still goes first, and no
    camera is moved on the strength of a row it merely reports. What changed is
    that `async_write_infrared_mode` now checks the v2 row after a v1 write and
    counts "accepted and then nothing moved" as a refusal too, so the device still
    gets to decide. There is as yet no measured device with a v2 InfraredLight row
    whose emitter v1 actually drives; if one appears, it keeps v1 under this rule.
    """
    if v1_refused and v2_row is not None:
        return "v2"
    return "v1"


SMART_MOTION_ROW = re.compile(r"^table\.SmartMotionDetect\[(\d+)\]")


def smart_motion_row_indices(table) -> tuple:
    """Which channel rows a device reports in its SmartMotionDetect table.

    The presence of this channel's row is what decides whether it gets a smart
    motion switch (#635), so when the answer surprises someone this is the fact
    they need. Nothing logged it: the integration never logs a response body, so
    #669 spent two rounds inferring the shape of a table that could simply have
    been printed.

    Returns a sorted tuple of the indices found, empty when the table is empty
    or not a dict -- never raising, because a diagnostic that can take setup
    down is worse than no diagnostic.
    """
    if not isinstance(table, dict):
        return ()
    found = set()
    for key in table:
        match = SMART_MOTION_ROW.match(str(key))
        if match:
            found.add(int(match.group(1)))
    return tuple(sorted(found))


def infrared_profile(data: dict, channel: int, profile_mode) -> str:
    """Which Lighting profile this channel's infrared light is really using.

    The v1 Lighting table is indexed [channel][profile], exactly as Lighting_V2
    is, and the profiles genuinely differ. Measured on a DHI-NVR5464-16P-EI,
    where five of fifteen channels report four profiles apiece and their modes
    disagree:

        table.Lighting[3][0].Mode=Auto
        table.Lighting[3][1].Mode=ZoomPrio
        table.Lighting[3][2].Mode=ZoomPrio
        table.Lighting[3][3].Mode=ZoomPrio

    The poll already fetches the *live* profile --
    async_get_config_lighting(channel, self._profile_mode) -- while the reader
    and the writer both hardcoded profile 0. On a camera running anything but
    day that means the data holds one profile and the entity reads another, so
    the light reports off whatever it is doing, and every write lands on a
    profile the camera is not rendering from.

    Falls back to profile 0 when the live one is not in what the device
    returned, which is the single-profile case and also what keeps a channel
    working if VideoInMode names a profile the Lighting table does not have.
    Unlike the row 0 fallbacks removed in #679 and #683, this one stays inside
    the same channel -- it can only ever return this camera's own row.
    """
    live = str(profile_mode)
    if "table.Lighting[{0}][{1}].Mode".format(channel, live) in data:
        return live
    return "0"


# VideoInOptions[channel].DayNightColor, as the device spells the Day/Night
# setting. The names are the ones the existing set_video_in_day_night_mode
# service already accepts, so the select and the service speak the same words.
DAY_NIGHT_NAMES = {"0": "Color", "1": "Auto", "2": "BlackWhite"}


def day_night_color_name(data: dict, channel: int):
    """This channel's Day/Night mode by name, or None if it did not report one.

    None rather than a default: a device that does not carry this setting must
    not be shown as though it were in Color, and an unrecognised value is a
    device telling us something this mapping does not cover.
    """
    value = data.get("table.VideoInOptions[{0}].DayNightColor".format(channel))
    if value is None:
        return None
    return DAY_NIGHT_NAMES.get(str(value).strip())


# VideoInDayNight[channel][2].Mode, as that table spells the same setting.
# `Brightness` is what the device calls the automatic mode, and it is the word
# `async_set_video_in_day_night_mode` writes for `Auto`.
DAY_NIGHT_MODE_NAMES = {
    "brightness": "Auto",
    "color": "Color",
    "blackwhite": "BlackWhite",
}

# Row 2 of VideoInDayNight[channel], and only row 2.
#
# The table has a row per condition and the write targets row 2, which
# @jpeu77's SD1A404DB-GNY names `Normal` (#1194). Measured there: switching the
# select moved `[0][2].Mode` from Color to BlackWhite and the picture followed,
# while rows 0, 1 and 3 to 8 stayed on `Brightness` throughout. Reading any
# other row would therefore report `Auto` on a camera showing black and white,
# which is the bug this is fixing with a different row number.
DAY_NIGHT_GENERAL_ROW = 2


def day_night_mode_name(data: dict, channel: int):
    """This channel's Day/Night mode as VideoInDayNight holds it, or None.

    None for a word this mapping does not cover, exactly as
    `day_night_color_name` does for a value outside 0/1/2. A device naming a
    mode we do not model is saying something, and showing `Auto` for it would
    be inventing an answer.
    """
    value = data.get(
        "table.VideoInDayNight[{0}][{1}].Mode".format(channel, DAY_NIGHT_GENERAL_ROW)
    )
    if value is None:
        return None
    return DAY_NIGHT_MODE_NAMES.get(str(value).strip().lower())


def resolve_profile_mode(data: dict, channel: int):
    """Resolve this channel's active VideoInMode profile using supported semantics."""
    if video_in_mode_channel_is_rejected(data, channel):
        return None

    config = data.get(f"table.VideoInMode[{channel}].Config[0]")
    if config == "2":
        return "2"

    config_ex = data.get(f"table.VideoInMode[{channel}].ConfigEx")
    if config_ex is not None:
        named = str(config_ex).strip().lower()
        if named == "night":
            return "1"
        if named == "day":
            return "0"
    return config


def active_profile_index(data: dict, channel: int) -> int | None:
    """Return this channel's resolved and validated active profile index."""
    raw = resolve_profile_mode(data, channel)
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        index = raw
    elif isinstance(raw, str):
        try:
            index = int(raw.strip())
        except ValueError:
            return None
    else:
        return None
    return index if index >= 0 else None


def exposure_anti_flicker_option(
    data: dict, channel: int, profile_index: int
) -> str | None:
    """Read a supported AntiFlicker value from one exact channel/profile row."""
    raw = data.get(
        "table.VideoInExposure[{0}][{1}].AntiFlicker".format(channel, profile_index)
    )
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        try:
            value = int(raw.strip())
        except ValueError:
            return None
    else:
        return None
    return EXPOSURE_ANTI_FLICKER_OPTION_BY_VALUE.get(value)


def _exposure_integer(raw) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError:
            return None
    return None


def exposure_mode_value(data: dict, channel: int, profile_index: int) -> int | None:
    """Read a supported Mode value from one exact channel/profile row."""
    raw = data.get(f"table.VideoInExposure[{channel}][{profile_index}].Mode")
    value = _exposure_integer(raw)
    if value not in EXPOSURE_MODE_OPTION_BY_VALUE:
        return None
    return value


def exposure_mode_option(data: dict, channel: int, profile_index: int) -> str | None:
    value = exposure_mode_value(data, channel, profile_index)
    if value is None:
        return None
    return EXPOSURE_MODE_OPTION_BY_VALUE[value]


def legacy_exposure_mode_option(data: dict, channel: int) -> str | None:
    """Read the legacy VideoInOptions value from this channel's own row."""
    if not isinstance(data, dict):
        return None
    value = _exposure_integer(data.get(f"table.VideoInOptions[{channel}].ExposureMode"))
    return LEGACY_EXPOSURE_MODE_OPTION_BY_VALUE.get(value)


def exposure_mode_options(
    data: dict,
    channel: int,
    profile_index: int,
    anti_flicker_supported: bool = False,
) -> tuple[str, ...]:
    """Return Mode options valid for the exact active exposure row."""
    if exposure_mode_option(data, channel, profile_index) is None:
        return ()

    if not anti_flicker_supported:
        return EXPOSURE_MODE_OPTIONS

    anti_flicker_key = f"table.VideoInExposure[{channel}][{profile_index}].AntiFlicker"
    if anti_flicker_key not in data:
        return ()

    anti_flicker = exposure_anti_flicker_option(data, channel, profile_index)
    if anti_flicker is None:
        return ()
    value = EXPOSURE_ANTI_FLICKER_VALUE_BY_OPTION[anti_flicker]
    return EXPOSURE_MODE_OPTIONS_BY_ANTI_FLICKER[value]


def exposure_compensation_value(
    data: dict, channel: int, profile_index: int
) -> int | None:
    """Read one exact channel/profile Compensation value, if it is usable."""
    raw = data.get(f"table.VideoInExposure[{channel}][{profile_index}].Compensation")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        try:
            value = int(raw.strip())
        except ValueError:
            return None
    else:
        return None
    if value < EXPOSURE_COMPENSATION_MIN or value > EXPOSURE_COMPENSATION_MAX:
        return None
    return value


def exposure_compensation_is_applicable(
    data: dict,
    channel: int,
    profile_index: int,
) -> bool:
    """Whether Compensation is applicable without changing its stored value."""
    mode_key = f"table.VideoInExposure[{channel}][{profile_index}].Mode"
    if mode_key not in data:
        return True
    mode = exposure_mode_value(data, channel, profile_index)
    if mode is None:
        return True
    return mode != EXPOSURE_MODE_VALUE_BY_OPTION["Manual"]


# The picture controls exposed from VideoColor, as the device spells them.
# ChromaSuppress was ported from the Intelbras fork, where it was measured on an
# iME-360-C and a VIP-1220 (50 -> 55 -> read back 55 -> restored 50).
VIDEO_COLOR_FIELDS = (
    "Brightness",
    "Contrast",
    "Saturation",
    "Hue",
    "Gamma",
    "ChromaSuppress",
    "Style",
)


# The VideoInOptions fields used by the image controls. The table is read with
# Day/Night, so adding these fields costs no extra request. `WideDynamicRange`
# is the level that must be written with the mode. ExposureMode is the legacy
# Exposure Mode transport and remains independently discoverable from WDR.
IMAGE_OPTION_FIELDS = (
    "WideDynamicRangeMode",
    "WideDynamicRange",
    "ExposureMode",
)


class ExposureModeTransport(Enum):
    """The one VideoInOptions or Profile-aware owner selected for this channel."""

    PROFILE = "profile"
    LEGACY = "legacy"


# As the device spells the values, and the words the selects show. WDR mode 2
# is left as "Mode 2" rather than "Auto": the reference accepted 0/1/2 on two
# cameras but only Off and On were validated, and the vendor's name for 2 was
# not confirmed (v1.14.1 renamed it back from "Auto").
WIDE_DYNAMIC_RANGE_OPTIONS = {"0": "Off", "1": "On", "2": "Mode 2"}
WIDE_DYNAMIC_RANGE_LEVEL = 50


def video_color_style_option(
    data: dict, channel: int, profile_index: int
) -> str | None:
    """Map the exact channel/profile wire Style to its Home Assistant option."""
    if not isinstance(data, dict):
        return None
    raw = data.get(f"table.VideoColor[{channel}][{profile_index}].Style")
    return VIDEO_COLOR_STYLE_OPTION_BY_VALUE.get(raw)


def video_color_style_supported(data: dict, channel: int) -> bool:
    """Whether this channel reports any recognized profile-owned Style."""
    if not isinstance(data, dict):
        return False
    prefix = f"table.VideoColor[{channel}]["
    suffix = "].Style"
    return any(
        key.startswith(prefix)
        and key.endswith(suffix)
        and value in VIDEO_COLOR_STYLE_OPTION_BY_VALUE
        for key, value in data.items()
    )


def image_option_fields(data: dict, channel: int) -> frozenset:
    """Which VideoInOptions controls this channel reports.

    Judged on this channel's own keys for the same reason video_color_fields
    is: VideoInOptions is host-wide and indexed by channel, so a 200 for the
    table says nothing about whether this channel is in it. Per field, because
    a device can serve either WDR field without the other.
    """
    if not isinstance(data, dict):
        return frozenset()
    fields = set()
    for field in IMAGE_OPTION_FIELDS:
        if data.get("table.VideoInOptions[{0}].{1}".format(channel, field)) is None:
            continue
        if (
            field == "ExposureMode"
            and legacy_exposure_mode_option(data, channel) is None
        ):
            continue
        fields.add(field)
    return frozenset(fields)


# The overlay visibility fields inside VideoWidget, and the group whose custom
# title the switch follows. Only EncodeBlend is written: Intelbras measured
# that these cameras accept a PreviewBlend write with `OK` and never read it
# back, so a switch on that field would control nothing.
#
# Group 1 matches the enable_text_overlay service default and set_text_overlay
# after the group defaults were brought into line with services.yaml; group 0
# was ignored on the VIP-1220 the reference measured.
VIDEO_WIDGET_OVERLAY_FIELDS = (
    "TimeTitle.EncodeBlend",
    "ChannelTitle.EncodeBlend",
    "CustomTitle[1].EncodeBlend",
)

# The custom title's text, beside its visibility field. The text entity is its
# only reader, and it shares the VideoWidget read the switches already make.
CUSTOM_TITLE_TEXT_FIELD = "CustomTitle[1].Text"
VIDEO_WIDGET_TEXT_FIELDS = (CUSTOM_TITLE_TEXT_FIELD,)

# One channel's row in ChannelTitle, the table the channel-title text entity
# reads and writes. The title itself is ChannelTitle[ch].Name.
CHANNEL_TITLE_KEY = "table.ChannelTitle[{0}].Name"


def video_widget_fields(data: dict, channel: int) -> frozenset:
    """Which VideoWidget fields this channel reports.

    Both the overlay visibility switches and the custom-title text entity read
    this one table, so the capability is collected once. VideoWidget is
    host-wide and indexed by channel, so the same per-channel rule applies as
    image_option_fields.
    """
    if not isinstance(data, dict):
        return frozenset()
    return frozenset(
        field
        for field in VIDEO_WIDGET_OVERLAY_FIELDS + VIDEO_WIDGET_TEXT_FIELDS
        if data.get("table.VideoWidget[{0}].{1}".format(channel, field)) is not None
    )


def video_color_fields(data: dict, channel: int) -> frozenset:
    """Which picture adjustments this channel reports, as a set of field names.

    VideoColor is host-wide and indexed [channel][profile], so a 200 for the
    table says nothing about whether *this* channel is in it. Judged on the
    channel's own row for the same reason read_profile_mode and
    _smart_motion_row are: a recorder answers one request for every channel,
    and taking another channel's row as evidence is how a control comes to
    report a camera it is not attached to.

    Per field rather than a single yes, so a device gets entities only for the
    fields it reports.

    Empty when the device named none, which covers both a table it does not
    have and the empty 200 some firmware answers for one -- the same thing
    async_detect_lighting_support judges on.
    """
    if not isinstance(data, dict):
        return frozenset()
    return frozenset(
        field
        for field in VIDEO_COLOR_FIELDS
        if data.get("table.VideoColor[{0}][0].{1}".format(channel, field)) is not None
    )


# DeviceType values that name a class of device rather than a model. Measured on
# a DHI-NVR5464-16P-EI, which answers "IP Camera" and "IPC" for most channels and
# a real model for one; the Lorex N843A8 on #669 answers a model for every
# populated channel. Treating these as a model would be worse than having none.
GENERIC_DEVICE_TYPES = {"", "ip camera", "ipc", "camera", "ip dome", "unknown"}


def remote_device_model(data: dict, channel: int):
    """The model of the camera on this NVR channel, or None if it did not say.

    Every channel of a recorder reports the *recorder's* model, because that is
    what magicBox.cgi getSystemInfo answers. The camera's own model is in
    RemoteDevice, indexed by channel:

        table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_6.DeviceType=B451AJ

    Both spellings are accepted: this uuid-keyed form, measured on a
    DHI-NVR5464-16P-EI and on the Lorex N843A8 of #669, and the plain bracket
    form in case firmware elsewhere uses it.

    Returns None rather than a guess when the value names a class of device
    instead of a model -- see GENERIC_DEVICE_TYPES. A caller that cannot tell
    "no answer" from "IP Camera" would confidently misidentify every channel of
    a recorder like mine.
    """
    if not isinstance(data, dict):
        return None
    for key in (
        "table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_{0}.DeviceType",
        "table.RemoteDevice[{0}].DeviceType",
    ):
        value = data.get(key.format(channel))
        if value is None:
            continue
        value = str(value).strip()
        if value.lower() in GENERIC_DEVICE_TYPES:
            return None
        return value
    return None


def model_name(resolved, reported) -> str:
    """The model string to gate capabilities on, never None.

    getSystemInfo answers `deviceType` for cameras, but recorders answer a
    number (Lorex sends 31) or omit it entirely, with the real model in
    `updateSerial`. #59 was a DVR that omitted it, and setup died on
    `'NoneType' object has no attribute 'upper'`. That was fixed by falling
    back to `updateSerial`, and then to getDeviceType.

    Both fallbacks can still come back empty -- getDeviceType answering an
    empty body, or an error string with no "=" in it, leaves `.get("type")`
    None again -- so the crash is still reachable by a different road. Two
    things keep it shut:

    `reported` is the generic value the fallback chain set out to improve on.
    Preferring it to nothing means a device calling itself "IP Camera" stays
    "IP Camera" instead of becoming None the moment the more specific lookups
    come back empty.

    And the result is always a string, so a device that answers nothing useful
    ends up with "" -- which every capability check reads as a model matching
    no prefix, leaving its feature off. That is the right outcome for an
    unknown device, and it is what the attribute is initialised to.
    """
    return (resolved or reported or "").strip()


def remote_device_protocol(data: dict, channel: int):
    """How the recorder reaches the camera on this channel, lowercased.

    Sits beside the ProtocolType that remote_device_model reads DeviceType
    from, and accepts the same two spellings:

        table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_10.ProtocolType=Onvif

    Measured on a DHI-NVR5464-16P-EI, fifteen populated channels: fourteen
    report `Private` and one reports `Onvif`. That one is the reason this
    exists -- see is_onvif_channel.
    """
    if not isinstance(data, dict):
        return None
    for key in (
        "table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_{0}.ProtocolType",
        "table.RemoteDevice[{0}].ProtocolType",
    ):
        value = data.get(key.format(channel))
        if value is None:
            continue
        value = str(value).strip().lower()
        return value or None
    return None


def is_onvif_channel(data: dict, channel: int) -> bool:
    """True when the recorder reaches this camera over ONVIF rather than Dahua.

    Such a channel is not served on the recorder's own Dahua paths. Measured on
    a DHI-NVR5464-16P-EI, same recorder, same request, same minute:

        index 10  ch=11  Onvif    snapshot.cgi -> 400 Bad Request, no image
        index  1  ch=2   Private  snapshot.cgi -> 200, 1,420,074 bytes
        index 11  ch=12  Private  snapshot.cgi -> 200,   175,172 bytes

    Its RTSP path times out as well. So the camera exists, streams, and is
    visible to the recorder -- and nothing this integration asks for reaches it.
    """
    return remote_device_protocol(data, channel) == "onvif"


# The codes whose Pulse carries a `Data.State` that decides the sensor. Every
# other Pulse is a moment -- something happened -- and reading a State out of one
# that has none produced 0, which was then treated as "not ringing" and wrote the
# sensor off. Thirteen of the forty-two selectable codes are Pulse shaped, so
# thirteen sensors could never turn on (#573, and part of #336 and #456).
#
# `DoorbellPressed` is what BackKeyLight and PhoneCallDetect are translated to.
# `AccessControl` belongs here too and is easy to miss: its Pulse carries a State
# where 1 is a granted card and 0 is not, so treating it as a bare moment would
# raise the sensor on a *refused* card. A pre-existing test caught that.
# `DoorStatus` is handled separately above, on Open and Close rather than State.
PULSE_STATE_CODES = frozenset({"DoorbellPressed", "AccessControl"})

# BackKeyLight State values that mean the doorbell is ringing. See
# myhomeiot/DahuaVTO, which documents the wider set: 4 voice message,
# 5 answered from the VTH, 6 not answered, 7 VTH calling the VTO, 8 unlock,
# 9 unlock failed, 11 rebooted. Only a ring should raise the button sensor.
DOORBELL_RINGING_STATES = frozenset({1, 2})

# The raw codes whose payload really does carry the call state above, so an
# absent one from them is a device saying something unexpected rather than a
# code with no such field. Anything else translated into DoorbellPressed was
# decided to be a press before it got here and has nothing left to test.
#
# A list of the codes that DO carry it, rather than of the ones that do not:
# a new spelling arriving is the common case, and the safe default for one
# nobody has measured is to trust the translation rather than read a missing
# field as "not ringing", which is what made @DrSpaldo's press silent (#1121).
DOORBELL_STATE_SOURCES = frozenset({"BackKeyLight"})

# How many recent events diagnostics keeps per device.
#
# Ten rather than fifty: an ANPR event measured about 5 KB, so ten is a diagnostics
# file somebody can still attach, and the questions this answers, which Code did
# the device send and which field carries the state, are answered by the last few
# rather than by a history.
RECENT_EVENT_COUNT = 10

# How many distinct codes keep their most recent event alongside the list above.
#
# Measured on a live VTO2000A: one doorbell press, and thirty seconds later the
# press had already gone. `MDResult` arrived 40 times in that window, plus
# motion and video-blind edges, so the ten slots held nothing but the flood and
# the thing the reporter had just been asked for was not in the dump. The field
# exists so a reporter can be asked for diagnostics after pressing a button;
# on a busy device it could not answer that.
#
# One per code rather than a bigger list, because a bigger list loses the same
# race a little later: a code arriving eight times a second will fill whatever
# it is given. Keeping the newest of each code bounds the cost by how many
# different things a device says, which is small, instead of by how often it
# says them.
#
# Capped anyway. The bound is a defence against a device inventing codes, not
# an expectation: the busiest device here says about a dozen different things.
RECENT_EVENT_CODES = 25

# BackKeyLight State values that are not about ringing at all, and the event
# each one deserves. Measured on a VTO2000A: opening the door through the
# integration produces State 8 within a second, and no AccessControl event.
# 9 is documented by myhomeiot/DahuaVTO as the failed counterpart.
DOORBELL_STATE_EVENTS = {8: "DoorUnlocked", 9: "DoorUnlockFailed"}

# BackKeyLight States that are known, documented above, and simply not a ring.
#
# These were warned about as though nobody had ever seen them, which is the
# opposite of what the warning is for: it exists to surface a doorbell reporting
# its ring as a number we cannot read, and a number we can already name is not
# that. #872 is a VTO2311R-WP reporting 5 during the call teardown -- after
# HungupPhone, Hangup and IgnoreInvite, immediately before idle -- on a press
# that had already raised the sensor from States 1 and 2. Nothing was missed and
# the reporter was asked for it anyway.
#
# Deliberately not merged into DOORBELL_STATE_EVENTS: these raise no event of
# their own. They are only reasons not to complain.
DOORBELL_KNOWN_QUIET_STATES = frozenset({4, 5, 6, 7, 11})

# Call states known not to be a ring on ONE model, keyed by the raw code that
# carried them and the model that sent them. The values vary by model, which is
# why these are not in the shared set above: there they would also silence the
# warning for every other model sending the same number, and the warning is the
# only way a doorbell that rings with it would ever be noticed.
#
# #1305: an AD110 on 1.000.00AC006.0.R (build 2020-09-22) sends BackKeyLight
# State 15 each time the integration reconnects to it, with nobody at the
# button. That report is the whole of what is known about 15, so it is quiet
# for that code on that model and nowhere else.
DOORBELL_MODEL_QUIET_STATES = {("BackKeyLight", "AD110"): frozenset({15})}


def event_payload(event: dict) -> dict:
    """An event's payload object, whichever transport delivered it.

    The two streams spell it differently. DHIP sends `Data`, and the CGI wire
    format is `Code=X;action=Y;index=Z;data={json}`, which `parse_event` splits
    on `=` -- so that path produces a lowercase `data`, as the example payloads
    in `on_receive`'s docstring show.

    `_dispatch_event` is shared by both, and several of its reads named only
    `Data`. On the CGI path those found nothing: a `DoorStatus` Pulse read
    closed while the door stood open, a `BackKeyLight` press never raised the
    button, and an `AccessControl` card was never handed to `async_scan_tag` --
    which is the behaviour sharing the function was meant to give that
    transport. Reachable by any doorbell that does not answer `getDeviceClass`
    and is not in `is_doorbell`'s model-prefix list, which is the #690 rebadge
    class.

    Returns {} for a payload that is not a dict. A truncated CGI event leaves
    the raw string there, and `.get` on a string raises AttributeError -- out
    of here, out of `handle_event`, out of `on_receive` and out of the stream
    loop, which wraps it in try/finally with no handler. One malformed event
    took every channel on the host down that way (#475), and the guards in
    `translate_event_code` and `_extract_event_details` are the same guard for
    the same reason.
    """
    data = event.get("data", event.get("Data", {}))
    return data if isinstance(data, dict) else {}


def doorbell_state(event: dict):
    """The BackKeyLight State as an int, or None if it did not say.

    The payload is JSON over DHIP, so this is normally already an int, but
    nothing guarantees it and a string must not read as a different state.
    """
    value = event_payload(event).get("State")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def door_index(event: dict) -> int:
    """Which door a VTO DoorStatus event is about.

    The door number arrives in the event's `Index`, 0-based. A VTO paired with
    an access control extension module has a second door and reports it as 1
    (#488).

    Anything missing, negative or unreadable is the first door. That is what a
    single-door VTO sends -- and `Index: -1` is what the same device puts on a
    BackKeyLight event, so a negative is "not a door number" rather than a door.

    Both casings, for the reason `event_payload` gives: DHIP sends `Index` and
    the CGI wire format parses to `index`. Reading only the first meant that on
    the CGI path every door looked like door 0, so a second door's Open and
    Close wrote to the first door's sensor -- which is exactly what #488 added
    this function to stop.
    """
    try:
        index = int(event.get("Index", event.get("index")))
    except (TypeError, ValueError):
        return 0
    return max(0, index)


# What a call event's `Index` means on a door station with more than one call
# button, and which button each measured value is.
#
# A mapping rather than arithmetic. 999 and 1999 look exactly like
# `button * 1000 - 1`, and two values from one model cannot tell that apart from
# a lookup the firmware keeps, or from 999 being a sentinel with 1999 meaning
# "the second of anything". A three-button station would settle it and nobody on
# https://github.com/rroller/dahua/issues/175 has one, so an index that is not
# in here is reported as itself and no button is claimed for it.
#
# Measured by @altserg over five calls on a two-button VTO3221D, and the point
# is that it held still: 999 for the first button when the call was answered,
# rejected and left ringing, 1999 for the second on both of its. That is what
# rules out a call counter, which the first two samples could not.
#
# One device, and the only one. Every CallNoAnswered line in
# https://github.com/rroller/dahua/issues/175 is from that VTO3221D, so which
# physical button is "button 1" is that station's own numbering and nothing
# corroborates it on other hardware yet.
CALL_BUTTON_BY_INDEX = {999: 1, 1999: 2}

# The events whose `Index` identifies which call button rang rather than a video
# channel or a door. `BackKeyLight`, the press itself, carries `Index: -1` on the
# same device, so it cannot answer this and is not in here.
CALL_BUTTON_EVENTS = frozenset({"CallNoAnswered"})


def call_button_index(event: dict):
    """Which call button this event reports, or None if it did not say.

    Deliberately not `door_index` above, which answers a different question:
    that one folds anything missing or negative onto door 0, because a
    single-door VTO sends nothing and 0 is the honest answer. Here there is no
    such default. A door station that does not report a button must produce no
    button attribute at all rather than claim the first one, and `Index: -1`
    means "not a button" exactly as it means "not a door".

    Read before anything looks the value up, because the index is whatever JSON
    arrived: `CALL_BUTTON_BY_INDEX.get([])` raises `TypeError` inside the event
    handler, which is the #475 failure that takes the stream down for every
    event after it. Nothing reaches the mapping until it is known to be an int.

    Both casings and both types, for the reason `event_payload` gives: DHIP
    sends `Index` as a number, and the CGI wire format `index=999` parses to the
    string `"999"`.
    """
    index = event.get("Index")
    if index is None:
        index = event.get("index")
    # bool is an int in Python, and `Index: true` is not button 1.
    if isinstance(index, bool):
        return None
    if isinstance(index, int):
        return index
    if isinstance(index, str):
        try:
            return int(index.strip())
        except ValueError:
            return None
    return None


def door_status_is_relay(event: dict) -> bool:
    """Whether a DoorStatus event is about the relay rather than the door.

    A VTO2202F-P-S2 sends two shapes of `DoorStatus` in the same few
    milliseconds while a gate is opening (#1166):

        {"Relay": true,   "Status": "Close"}      the relay
        {"DoorIndex": 0,  "Status": "Close"}      the contact
        {"DoorIndex": 0,  "Status": "Open"}

    Both reach the one Door Status sensor, which exists to report the physical
    contact, so the relay's `Close` wrote the gate shut while it was still
    swinging.

    **The key decides, not the value.** Both relay lines in the report carry
    `Relay: true` while the gate is in opposite states, so that `true` reads as
    "this event is the relay" rather than as the relay's own position. Nothing
    has been seen sending `Relay: false`, so nothing here reads the value.

    **Only the shape that was reported.** A payload that also names a
    `DoorIndex` is left alone: a device that says which door an event is about
    is telling us something about a door, and no such payload has been
    measured. Widening this needs a device that sends one.
    """
    payload = event_payload(event)
    return "Relay" in payload and "DoorIndex" not in payload


# The two values a DoorStatus payload has ever been seen to carry, and the two
# the sensor below can act on: it opens on exactly "Open" and closes on
# anything else. A third spelling would therefore read as closed, so it is not
# a door status this integration can report and it is not in here.
#
# A tuple rather than a set on purpose. `in` on a set hashes the value, and a
# payload is whatever JSON arrived: `{"Status": []}` would raise TypeError
# inside the event handler, which is the #475 failure that takes the stream
# down for every event after it. A tuple compares with `==` instead.
DOOR_CONTACT_STATUSES = ("Close", "Open")


def door_status_is_contact(event: dict) -> bool:
    """Whether a DoorStatus event reports a door contact this sensor can read.

    The complement of `door_status_is_relay` over the payloads that say
    something, which is not the same as its negation: an event can be neither.
    `{}` is what `event_payload` returns for a truncated frame, for `Data:
    null` and for a payload that is not an object at all, and a payload can
    arrive with no `Status` or with one this integration does not know.

    None of those is evidence that the device has a door contact. The flag they
    were setting is permanent, so one unreadable frame used to retire the relay
    fallback for the rest of the session and leave a relay-only device's sensor
    stuck wherever it was (rroller's review on #1169, reproduced on both
    transports). A frame we cannot read tells us nothing about the hardware.
    """
    if door_status_is_relay(event):
        return False
    return event_payload(event).get("Status") in DOOR_CONTACT_STATUSES


def illuminator_light_index(data: dict, channel: int, profile_mode) -> int:
    """Which Lighting_V2 light index is the white illuminator on this device.

    This was hardcoded to 0, and on most cameras 0 is the white light. On some
    it is not: the HFW3449E-S-IL in #647 reports index 0 as `InfraredLight` and
    the white light at 1. Driving 0 there turns the *infrared* emitter up and
    down -- the write is accepted, the config changes, and the user sees nothing
    happen, because infrared is invisible. The white light is never touched.

    Only moves off 0 when the device positively says 0 is something other than
    the white light, so a device that reports no LightType keeps exactly the
    behaviour it has always had.
    """
    key = "table.Lighting_V2[{0}][{1}][{2}].LightType"
    declared = data.get(key.format(channel, profile_mode, 0))
    if declared is None or declared == WHITE_LIGHT:
        return 0
    for index in range(1, MAX_LIGHTING_V2_LIGHTS):
        if data.get(key.format(channel, profile_mode, index)) == WHITE_LIGHT:
            return index
    # It says 0 is not the white light and names no other. Changing the index on
    # that basis would be a guess, and the old behaviour is the better guess.
    return 0


def describe_update_failure(exception: BaseException) -> str:
    """A short phrase naming why a poll failed, for a log line and the UI.

    `str()` on the exceptions this actually raises is very often empty --
    `asyncio.TimeoutError` and most `aiohttp.ClientError` subclasses carry no
    message -- so formatting one straight into a log gives the reader a blank
    where the cause should be. Falling back to the class name is the difference
    between "TimeoutError" and nothing at all.
    """
    return str(exception).strip() or type(exception).__name__


def get_configured_scan_interval(entry: ConfigEntry) -> timedelta:
    """Returns how often this entry polls its device.

    Options win when present. Values below MIN_SCAN_INTERVAL are raised to it,
    so a hand-edited entry cannot hammer the device.
    """
    seconds = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        seconds = DEFAULT_SCAN_INTERVAL
    return timedelta(seconds=max(seconds, MIN_SCAN_INTERVAL))


# Whether a device numbers its channels from zero, decided once for the whole
# device rather than once per config entry.
#
# Every entry used to probe this for itself, and the probe is the same URL for
# all of them -- snapshot.cgi?channel=0. Six entries on one recorder therefore
# fired six identical requests at setup, through a semaphore two wide, and at
# the time that semaphore was queued for inside the request's own timeout, so a
# request could expire having never been sent (separated in #1043). On a busy
# XVR some won and some timed out, and a timeout was read as a definite no:
#
#     PROBE_FAILED = (ClientError, TimeoutError)
#
# so those entries kept channel + 1 and pointed at the next channel's video
# while their neighbours pointed at their own. That is #724: channels
# duplicating, cameras vanishing, and a different arrangement on every
# restart, because which entry won the race changed each time.
#
# Keyed by device rather than address because one address can answer for more
# than one device, the same reason the digest state is keyed that way.
# Statuses that mean "this device does not serve that here", as opposed to a device that
# cannot be reached. A 400 is what a recorder returns for a capability endpoint it does not
# implement on a channel: measured on a DHI-NVR5464, where `coaxialControlIO.cgi` has
# answered 400 on seven different channels, and it is the same shape as `LightingScheme`
# answering 400 on recorders. 404 and 501 are the CGI-absent pair already used for the
# event and config endpoints.
CAPABILITY_REFUSED = (400, 404, 501)


def alarm_input_index(event: dict) -> int:
    """Which alarm input terminal an `AlarmLocal` event is about.

    Measured on a DHI-NVR5464-16P-EI by flipping unwired inputs to `NC`, which
    makes an open circuit the alarm state: `Alarm[3]`, whose own name is
    `"Alarm-in Port4"`, produced `index=3`, and `Alarm[14]` produced `index=14`.
    So this is the position in the `Alarm[]` table, zero based, and the number
    printed on the chassis is one more.

    Both casings, for the reason `door_index` gives: DHIP sends `Index` and the
    CGI wire format parses to `index`.

    Anything missing or unreadable is terminal 0. There is nothing better to
    do with it -- the payload carries only `RealUTC` besides the index, so
    there is no second field to fall back on.
    """
    try:
        index = int(event.get("Index", event.get("index")))
    except (TypeError, ValueError):
        return 0
    return max(0, index)


def alarm_input_event_code(index: int) -> str:
    """The synthetic event code one alarm input terminal's sensor listens on.

    A recorder's `AlarmLocal` events all share one code and are told apart only
    by their index, so each terminal needs a key of its own to hold a timestamp
    under. Same device as `IVSRule_<id>`, which gives one rule its own sensor
    out of a code several rules share.

    The index here is the one the device sends, which is the position in
    `Alarm[]` and is zero based. The number a user sees is one higher; that
    belongs in the entity's name, not in its identity, so the id never has to
    be migrated if a firmware renumbers its labels.
    """
    return "AlarmInput_%d" % index


class DahuaDataUpdateCoordinator(DataUpdateCoordinator):

    # Tests also build coordinators with object.__new__. These defaults are
    # always replaced per instance before values are stored.
    _encode_audio_keys: tuple[str, ...] = ()
    _encode_audio_last_values: dict[str, str] = {}

    # Poll readers also run on coordinators built with object.__new__.
    # This flag identifies the profile transport, independently of legacy support.
    _supports_exposure_mode: bool = False

    # Declared on the class, not only assigned in __init__, because a great many
    # tests build a coordinator with object.__new__ and set only the attributes
    # they are about. channel_option reads this, and those tests reach it through
    # configured_area_name and the authorized plate list, so without a default
    # they fail on the attribute rather than on anything they are testing.
    _channel_config: dict = {}

    # Set as the entry unloads, before what this channel learnt is forgotten.
    # A press already waiting on the device when a reload starts is answered
    # after that, and its refusal must not be remembered or stored again,
    # or the reload would not ask afresh. The new coordinator has the same
    # address and channel, so only the old one can tell them apart. On the
    # class for the object.__new__ tests.
    retired: bool = False

    # The read of the PTZ position that is waiting for the presses to stop, and
    # how many such reads have been taken. On the class for the same tests.
    _ptz_position_timer: CALLBACK_TYPE | None = None
    _ptz_position_reads: int = 0

    # The recorder's disks (#745), on the class for the same reason: the poll and
    # the disk sensors read them, and the many object.__new__ tests do not set
    # them. Only ever reassigned, never mutated in place, so one shared default
    # is safe, like _channel_config above.
    _storage_disks: list = []
    _storage_last_refresh: float = 0.0
    # The last face a FaceRecognition event reported (#1089), and who to tell.
    # Class defaults for the same object.__new__ reason. The dict is only ever
    # reassigned; the listeners are a tuple replaced on every change rather
    # than a list appended to, so a shared default cannot collect one
    # coordinator's callbacks for another.
    _last_face_data: dict = {}
    _face_listeners: tuple = ()

    # The table the rule positions were last worked out from, what was asked of
    # it, and the answer (#1294). Replaced whole, never changed in place, so the
    # shared None is safe for the object.__new__ tests.
    _ivs_positions_held: tuple | None = None

    # Which transport this channel's coaxial status is read over, and whether
    # the other one has been tried (#555). On the class for the reason above,
    # and per channel rather than per device on purpose: one recorder answers
    # over CGI on some channels and only over RPC2 on others.
    _coaxial_status_over_rpc2: bool = False
    _coaxial_status_rpc2_asked: bool = False

    # How many times this channel has met a declined RPC2 login while
    # asking for the coaxial status, so the asking stops rather than
    # spending a login every poll for the life of the process.
    _coaxial_status_login_refusals: int = 0

    # The recorder's own alarm input terminals (#1090), on the class for the
    # same reason and with the same rule: reassigned, never mutated. Only the
    # one coordinator that probed them has a non-empty list, so these also
    # answer "is this the channel that carries the host's alarm entities".
    _alarm_inputs: list = []
    _alarm_input_slots: int = 0

    # What the device calls each relay output, keyed by index. On the class
    # for the same reason as everything above it: the switches read it and
    # the many object.__new__ tests do not set it. Reassigned, never mutated.
    _alarm_output_names: dict = {}

    # How many times the poll has read Lighting_V2 and got a real answer. It is
    # a count rather than a flag because the question callers ask is "did a
    # fresh sample arrive across this refresh", and only a value that moves can
    # answer that: `_async_fetch_lighting_v2` carries the previous table on a
    # read failure, and a refresh that fails outright leaves `data` untouched
    # without calling it at all. Both look identical in the data itself.
    #
    # On the class as well as in __init__ because a great many tests build a
    # coordinator with object.__new__ and set only what they are about.
    _lighting_v2_samples: int = 0

    # Whether the illumination modes in `data` were carried over from an earlier
    # poll because this one could not read them. A flag rather than a count,
    # because a camera can also have them read by the whole-table fetch, which
    # never carries anything: False is the right answer there without it having
    # to take part.
    _lighting_scheme_carried: bool = False

    # Whether this channel moves between its Day and Night profiles by itself,
    # so that `_profile_mode` cannot be believed. Kept across a poll that could
    # not read VideoInMode, as `_profile_mode` is.
    _profile_switches_by_itself: bool = False

    # Active profile index, whether Lighting_V2 declares profiles beyond 0, and
    # whether Lighting_V2 declares banked infrared emitters for this channel.
    # On the class as well as in __init__ because object.__new__ test doubles
    # set only the attributes they need.
    _profile_mode: str = "0"
    _lighting_v2_profiles: frozenset = frozenset()
    _lighting_v2_declared_infrared: bool | None = None

    # One per channel, built on first use. See `illuminator_lock`.
    _illuminator_locks: dict | None = None

    # Whether this device answered magicBox.getCPUUsage and getMemoryInfo at
    # setup. Both are RPC2 only with no CGI form, so a device with RPC2 off has
    # neither sensor -- which is why this is a probe rather than an assumption.
    _supports_system_load: bool = False

    # What each of this channel's streams carries, from the Encode table read
    # once at setup: {index: {"codec": str, "audio": bool}}. On the class as
    # well as in use because the camera entities read it and a great many tests
    # build a coordinator with object.__new__.
    _stream_codecs: dict = {}

    # The recorder's configured camera slots (RemoteDevice), read once at setup
    # like the disks. A diagnostic read is a login the device logs, and the slots
    # change rarely, so it is not polled. Empty on anything that is not a recorder.
    _remote_devices: dict = {}

    # How the recorder reaches the camera on this channel, lowercased, or None
    # where it did not say. Read from the same RemoteDevice table as
    # _channel_model, in the same place, so it costs no extra request.
    _channel_protocol: str | None = None

    # Which subentry of the entry this channel is, or None for a single camera.
    # Declared on the class for the same reason as the line above: a great many
    # tests build a coordinator with object.__new__, and the platforms read this
    # on every entity they add.
    subentry_id: str = None

    # Same reason, and None rather than {} because a dict here would be one dict
    # shared by every coordinator in the process: eleven channels of a recorder
    # would pool their counts and the field would name no channel in particular.
    _events_without_listener: dict = None

    # Whether this channel has ever been sent a DoorStatus event that was about
    # a door contact rather than about the relay. On the class for the reason
    # the lines above it are: the suite builds coordinators with object.__new__.
    #
    # False means every DoorStatus this device has sent so far has been the
    # relay form, and a device that only ever sends that form must keep driving
    # its sensor -- there is nothing else for it to report. See the DoorStatus
    # branch of _dispatch_event.
    _door_contact_seen: bool = False

    # The flood light's pre-force mode, captured by turn_on before it forces the
    # camera to manual so turn_off can put it back. None means nothing was
    # captured this session, and turn_off must then not write a mode at all --
    # see FloodLight.async_turn_off.
    _floodlight_mode: int = None

    # Which picture adjustments this channel reported at setup. On the class for
    # the reason the three above are: the suite builds coordinators with
    # object.__new__ and sets only what each test is about, and both the poll
    # and the number platform read this. Only ever reassigned, never mutated, so
    # one shared empty default is safe.
    _video_color_fields: frozenset = frozenset()
    _video_image_control_fields: frozenset = frozenset()
    _video_image_control_table: str = VIDEO_IMAGE_CONTROL_TABLE
    _audio_control_owners: dict = {}
    # The VideoInOptions controls beyond Day/Night, and the VideoWidget overlay
    # visibility fields. On the class for the same reason as the three above:
    # the suite builds coordinators with object.__new__ and both the poll and
    # the select/switch platforms read them.
    _image_option_fields: frozenset = frozenset()
    _video_widget_fields: frozenset = frozenset()
    # Whether this channel reported ChannelTitle[ch].Name, the table the title
    # text entity reads and writes.
    _supports_channel_title: bool = False
    # Which table this channel's Day/Night select reads. The doubles in the
    # tests are built with object.__new__, so this needs a class default.
    _reads_video_in_day_night: bool = False

    # Whether the device never answered what kind of device it is, as opposed to
    # answering that it does not serve the question. On the class for the reason
    # the defaults above are: the poll reads it, and the suite builds
    # coordinators with object.__new__ and sets only what each test is about.
    _device_class_unanswered: bool = False

    # Whether this device reports the key the event notifications switch reads.
    # On the class for the same reason: switch.py asks about this table in its
    # own right now rather than creating that switch from the linkage answer,
    # so every coordinator the platform is handed has to be able to answer it,
    # including the ones the suite builds with object.__new__.
    _supports_event_notifications: bool = False

    # Which of an indoor monitor's call settings it actually reported (#949,
    # #998). On the class, like the rest here, because the suite builds
    # coordinators with `object.__new__` and the platforms ask every one of
    # them what it supports.
    _vth_phone_fields: frozenset = frozenset()

    # Whether this device reports the key the cloud connection switch reads.
    # On the class for the same reason as the line above.
    _supports_cloud_connection: bool = False

    # Whether this recorder reports the key the H.265 Auto Switch reads. On the
    # class for the same reason as the line above.
    _supports_h265_auto_switch: bool = False

    # Whether this doorbell reports the key the chime select reads (#1258).
    # On the class for the same reason as the line above.
    _supports_doorbell_chime: bool = False

    # Whether the device said it has an audio output (#177). On the class for
    # the same reason as the line above.
    _supports_audio_output: bool = False

    # Whether THIS CHANNEL reports the key the AI tour switch reads. Per
    # channel rather than per device: a dual sensor camera carries the tour on
    # its PTZ channel only. On the class for the same reason as the line above.
    _supports_intelli_tour: bool = False

    """Class to manage fetching data from the API."""

    # The illumination modes this channel reports, or None where it reports
    # none and for every coordinator the suite builds with object.__new__ and
    # only some attributes set. A class default covers every reader at once;
    # scattering getattr over the call sites is how #1006 happened.
    _lighting_schemes: list[str] | None = None

    # Read bare by the lighting scheme probe below. It is assigned in
    # __init__, but the probe suites build coordinators with object.__new__
    # and set only the attributes their own case needs, so a bare read of it
    # raises AttributeError there. One class default serves every reader;
    # the scattered getattr the neighbouring code uses for the same flag is
    # the pattern #1006 came out of.
    _supports_channel_scoped_illuminator: bool = False

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        events: list,
        address: str,
        port: int,
        rtsp_port: int,
        username: str,
        password: str,
        name: str,
        channel: int,
        use_https: bool = None,
        channel_config: dict = None,
        subentry_id: str = None,
    ) -> None:
        """Initialize the coordinator.

        `channel_config` is this channel's own settings, which is a subentry's
        data on a merged recorder and None for a single camera (#827). It matters
        because several options were per entry, and an entry was a channel: a
        recorder where one camera has a siren and the rest do not would otherwise
        have had `manual_siren` applied to every channel at once the moment its
        entries were merged. See `channel_option`.
        """
        self._channel_config = dict(channel_config or {})
        self.subentry_id = subentry_id
        # Self signed certs are used over HTTPS so we'll disable SSL verification.
        # connector_owner=False keeps the shared pool alive when this session closes.
        self._session = ClientSession(
            connector=_acquire_connector(address), connector_owner=False
        )

        # From entry.data, not options: it is what the device is, settled by
        # the add flow, and not something to be toggled afterwards. Read before
        # the client is built because both it and the event transport need it.
        self._rpc2_over_dhip = entry.data.get(CONF_RPC2_OVER_DHIP, False)

        # The client used to communicate with Dahua devices
        self.client: DahuaClient = DahuaClient(
            username,
            password,
            address,
            port,
            rtsp_port,
            self._session,
            use_https,
            use_rpc2=entry.options.get(CONF_USE_RPC2, False),
            rpc2_over_dhip=self._rpc2_over_dhip,
            require_reported_serial=entry.data.get(CONF_REQUIRE_REPORTED_SERIAL, False),
            illuminator_restore_store=IlluminatorRestoreStore(hass, entry.entry_id),
            channel_snapshot_store=ChannelLightingSnapshotStore(hass, entry.entry_id),
        )

        # self.config_entry = entry
        self.platforms = []
        self.initialized = False
        self.model = ""
        self._firmware_version = ""
        # What the device calls itself, "" when it did not answer. See
        # async_get_device_class.
        self._device_class = ""
        self._device_class_unanswered = False
        self._siren_detection_sources = []
        self._security_light_detection_sources = []
        self._siren_detection_failures = []
        self._security_light_detection_failures = []
        self.connected = None
        self.events: list = events
        # Host-wide: DahuaHostEventStream turns this into one request for the
        # recorder, regardless of how many channels are configured.
        self.poll_video_motion = entry.options.get(CONF_POLL_VIDEO_MOTION, False)
        # None until the probe runs, and setup does not always run it: a channel
        # that drives deterrence over RPC2, or has nothing that reads the status,
        # is never asked. False meant both "the device said no" and "nobody
        # asked", and a dump could not tell them apart (#942, #1211). Falsy, so
        # every reader that asks "may I poll it" is unchanged. Set here rather
        # than left to a class default, because diagnostics lists the probed
        # flags from vars() and an unset one would vanish from the dump.
        self._supports_coaxial_control = None
        # Doorbell call states already complained about, so the warning below is
        # one per state rather than one per ring.
        self._unknown_doorbell_states: set = set()
        self._supports_rpc2_siren = False
        self._supports_rpc2_security_light = False
        self._alarm_output_slots = 0

        # Read off the local `entry` rather than through channel_option, because
        # that reads self.config_entry and DataUpdateCoordinator does not set it
        # until super().__init__ further down. The precedence is the same one
        # channel_option applies: this channel's own answer, then the entry's.
        def _channel_first(key, default=None):
            if key in self._channel_config:
                return self._channel_config[key]
            return entry.options.get(key, default)

        self._nvr_active_deterrence = _channel_first(CONF_NVR_ACTIVE_DETERRENCE, False)
        self._manual_siren = _channel_first(CONF_MANUAL_SIREN, False)
        self._manual_security_light = _channel_first(CONF_MANUAL_SECURITY_LIGHT, False)
        self._supports_disarming_linkage = False
        self._supports_event_notifications = False
        self._supports_cloud_connection = False
        self._supports_h265_auto_switch = False
        self._supports_doorbell_chime = False
        self._supports_audio_output = False
        self._supports_intelli_tour = False
        # What the device's own cloud OTA check last found, read from its
        # _DHCloudUpgrade_ config table. Reading it is local; see
        # _async_probe_cloud_upgrade.
        self._supports_cloud_upgrade = False
        self._cloud_firmware_version: str | None = None
        self._cloud_upgrade_checked_at: float | None = None
        self._ivs_rules = []
        self._supports_smart_motion_detection = False
        self._supports_ptz_position = False
        self._supports_lighting = False
        self._supports_day_night_color = False
        self._reads_video_in_day_night = False
        self._supports_exposure_anti_flicker = False
        self._supports_exposure_mode = False
        self._supports_exposure_compensation = False
        self._supports_profile_management = False
        self._profile_management_mode: str | None = None
        self._profile_schedule_times = None
        self._video_color_fields: frozenset = frozenset()
        self._video_image_control_fields: frozenset = frozenset()
        self._video_image_control_table: str = VIDEO_IMAGE_CONTROL_TABLE
        self._image_option_fields: frozenset = frozenset()
        self._video_widget_fields: frozenset = frozenset()
        self._supports_channel_title = False
        # What the device said when a probe failed, keyed by probe name.
        self._probe_refusals: Dict[str, dict] = {}
        self._audio_control_owners: dict[str, int | None] = {}
        self._channel_model = None
        self._supports_privacy_mode = False
        self._supports_floodlightmode = False
        self._serial_number: str
        self._profile_mode = "0"
        self._preset_position = "0"
        self._supports_profile_mode = False
        self._channel = channel
        self._address = address
        self._max_streams = 3  # 1 main stream + 2 sub-streams by default

        self._supports_lighting_v2 = False
        self._lighting_v2_profiles = frozenset()
        self._lighting_v2_declared_infrared = None
        self._supports_lighting_scheme_illuminator = False
        self._supports_channel_scoped_illuminator = False
        self._lighting_schemes = None
        self._encode_audio_keys: tuple[str, ...] = ()
        self._encode_audio_last_values: dict[str, str] = {}

        # Host-wide camera/NVR reboot generation.
        # Multiple NVR channel coordinators share the host uptime read.
        self._camera_reboot_generation = 0

        # channel_number is not the channel_index. channel_number is the index + 1.
        # So channel index 0 is channel number 1. Except for some older firmwares where channel
        # and channel number are the same! We check for this in _async_update_data and adjust the
        # channel number as needed.
        self._channel_number = channel + 1

        # This is the name for the device given by the user during setup
        self._name = name

        # This is the name as reported from the camera itself
        self.machine_name = ""

        # VTO connection credentials
        self._username = username
        self._password = password

        # The CGI event stream is not here: #615 moved it to one shared
        # DahuaHostEventStream per address, keyed in _HOST_STREAMS. The
        # _event_task that used to live here stayed behind as an attribute that
        # was always None, and diagnostics went on reporting it, so
        # stream_task_running read False for every device for three weeks.
        self._vto_task: asyncio.Task | None = None
        self._vto_client: DahuaVTOClient | None = None

        # A dictionary of event name (CrossLineDetection, VideoMotion, etc) to a listener for that event
        # The key will be formed from self.get_event_key(event_name) and includes the channel
        # A list, not one listener: two entities can want the same event, and
        # assignment meant the second silently replaced the first. Only the
        # binary sensor subscribed until now, one per code, so nothing had
        # collided yet -- but a doorbell press is wanted by a binary sensor and
        # an event entity at once (#715).
        self._dahua_event_listeners: Dict[str, list] = dict()

        # A dictionary of event name (CrossLineDetection, VideoMotion, etc) to the time the event fire or was cleared.
        # If cleared the time will be 0. The time unit is seconds epoch
        self._dahua_event_timestamp: Dict[str, int] = dict()

        # event_key -> the useful fields of the most recent event for that code
        # (rule name, direction, object type), for the sensor to expose as
        # attributes so an automation can tell which rule tripped (#373).
        self._dahua_event_details: Dict[str, dict] = dict()

        self._floodlight_mode = None

        # A recorder's disks (name, state, capacity, error), refreshed slowly
        # because each read costs a login the device logs. Empty on anything that
        # is not a recorder. See _async_refresh_storage (#745).
        self._storage_disks: list = []
        self._storage_last_refresh: float = 0.0

        self._last_plate_data: dict = {}
        self._last_plate_timestamp: int = 0
        self._plate_listeners: list = []

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=get_configured_scan_interval(entry),
        )

    async def async_start_event_listener(self):
        """Starts the event listeners for IP cameras (this does not work for doorbells (VTO))"""
        if self.is_indoor_monitor_without_video():
            # None of the camera events exist on it: see get_event_list.
            _LOGGER.debug(
                "%s is an indoor monitor without a camera; no camera event stream",
                self._address,
            )
            return
        # `getattr` rather than an attribute or a helper method, because the
        # suite calls this unbound on doubles that are not this class:
        #
        #     await DahuaDataUpdateCoordinator.async_start_event_listener(first)
        #
        # Neither a class attribute nor a method on the real coordinator is
        # reached that way, and requiring every double that borrows a method to
        # model a flag it is not about is the wrong direction. `diagnostics.py`
        # reads the same attribute the same way.
        if getattr(self, "_rpc2_over_dhip", False):
            if not self.events:
                return
            # There is no web server to attach to, so the CGI stream cannot be
            # the answer and neither can the RPC2 poll that stands in for it.
            # Measured on a VTH5221D on 3.000.0012000.0.R:
            #
            #   eventManager.attach {"codes":["All"]}   -> result true, SID 513
            #   eventManager.getEventIndexes {"code":X} -> refused, 268959743,
            #                                              for all nine codes
            #
            # and the device then pushed `client.notifyEventStream` down the
            # same socket unprompted, which is the shape vto.py already reads.
            # So this device takes the DHIP listener. Without this it joined
            # the host's CGI stream and spent its life failing to connect to a
            # port nothing is listening on.
            _LOGGER.debug(
                "%s serves no HTTP, so its events are taken over DHIP rather "
                "than from the CGI stream",
                self._address,
            )
            await self.async_start_vto_event_listener()
            return
        if self.events is not None:
            # Join this host's stream rather than opening another one. The
            # device sends every channel's events down any stream, so one is
            # enough no matter how many channels are configured.
            _host_stream(self.hass, self._address).register(self)

    async def async_start_vto_event_listener(self):
        """Starts the event listeners for doorbells (VTO). This will not work for IP cameras"""
        self._vto_task = asyncio.create_task(self._async_stream_vto_events())

    def _note_vto_login_refusal(self, reason) -> bool:
        """Count a refused doorbell login, and say whether to stop trying.

        The same budget and the same host-wide counter the polls and the CGI
        event stream use, so a doorbell cannot keep offering credentials while
        the coordinator has already given up on them, and any success on this
        host clears all of it.

        Counted under its own source name. `async_record_host_auth_refusal`
        returns the worst any one source has reached, so this listener spends
        its own budget rather than adding to the poll's -- a recorder's twelve
        channels refusing once each is one refusal, not twelve, and the same
        reasoning applies here.

        Stopping is the point. A Dahua box locks the source IP for around thirty
        minutes after repeated failed logins, so a listener that keeps
        reconnecting keeps renewing the lock, and the password typed into the
        reauth dialog is then refused along with everything else. Reauth itself
        is left to the coordinator's own poll, which meets the same 401 on CGI
        and raises ConfigEntryAuthFailed from `_auth_refused`; this is the
        same division of labour DahuaHostEventStream already follows.
        """
        refusals = async_record_host_auth_refusal(
            self._address, self._dhip_listener_auth_source()
        )
        if refusals < MAX_AUTH_REFUSALS:
            _LOGGER.warning(
                "The doorbell at %s refused these credentials (%d of %d), so the "
                "event connection will be retried more slowly: %s",
                self._address,
                refusals,
                MAX_AUTH_REFUSALS,
                reason,
            )
            return False
        _LOGGER.warning(
            "The doorbell at %s has refused these credentials %d times, so Home "
            "Assistant will stop connecting to its event stream. Repeated failed "
            "logins can lock a Dahua device out for around thirty minutes, so "
            "this stops until the credentials are re-entered: %s",
            self._address,
            refusals,
            reason,
        )
        return True

    def _dhip_listener_auth_source(self) -> str:
        """Whose budget this listener's refused logins come out of.

        `async_record_host_auth_refusal` returns the worst any one source has
        reached, and `MAX_AUTH_REFUSALS` is 3, so two sources on one device are
        six attempts before anything stops. A doorbell can afford that: its
        other transports are CGI, which is counted elsewhere and is not a DHIP
        login.

        A monitor with no web server cannot. Every read it serves is a DHIP
        login under "dhip transport", this listener is a second one on the same
        socket, and the device enforces `LockLoginTimes: 5` within
        `LoginFailLockTime: 300` (measured on a VTH5221D). Two independent
        budgets of three would reach six inside that window and lock Home
        Assistant's address out of the device, which is #729's shape and takes
        the owner's own correction with it.

        So on such a device the listener spends the transport's budget rather
        than one of its own, and three refusals stop both.
        """
        return (
            "dhip transport"
            if getattr(self, "_rpc2_over_dhip", False)
            else "vto listener"
        )

    # How many refusals in a row mean the port is shut rather than still coming
    # up. An embedded device brings its TCP stack and web server up before it
    # binds 5000, so a connect in that window is refused by a doorbell that is
    # merely rebooting, and Dahua's own Auto Maintain reboots one weekly. With
    # the backoff `vto_retry_state` applies, three refusals span minutes, which
    # outlasts a boot. Together with having never connected, that is what keeps
    # a working doorbell on its own transport.
    DHIP_REFUSALS_BEFORE_CGI = 3

    def _cgi_events_can_replace_dhip(self) -> bool:
        """Whether this doorbell could take its events from the CGI stream.

        Asked only when the DHIP port has been refused, because the answer is
        not "which transport is better" but "is there another one at all".

        A device that serves no HTTP has nothing to fall back to: every read it
        serves is a DHIP login, and the CGI stream would spend its life failing
        to reach a web server that does not exist. That is the shape #949 added
        `_rpc2_over_dhip` for.

        A selection is required too. `async_start_event_listener` registers
        nothing when no codes were chosen, so switching on that device would
        abandon the DHIP retry without putting anything in its place.
        """
        if getattr(self, "_rpc2_over_dhip", False):
            return False
        return self.events is not None

    async def _async_stream_vto_events(self):
        """Continuously stream VTO events from a doorbell, reconnecting on failure."""
        consecutive_failures = 0
        # Whether this listener has ever had a socket, and how many refusals it
        # has met in a row. Both are about handing the events to the CGI stream:
        # see DHIP_REFUSALS_BEFORE_CGI.
        ever_connected = False
        refusals_in_a_row = 0
        while True:
            if getattr(self, "_rpc2_over_dhip", False) and host_auth_budget_exhausted(
                self._address
            ):
                return
            protocol = None
            started = time.monotonic()
            try:
                _LOGGER.debug("Connecting to VTO event stream at %s", self._address)
                loop = asyncio.get_event_loop()
                _, protocol = await loop.create_connection(
                    lambda: DahuaVTOClient(
                        self._address,
                        self._username,
                        self._password,
                        False,
                        self.on_receive_vto_event,
                    ),
                    host=self._address,
                    port=5000,
                )
                self._vto_client = protocol
                # It bound the port, so this doorbell is not one that cannot.
                ever_connected = True
                refusals_in_a_row = 0
                await protocol.disconnected
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                # The doorbell is reachable and port 5000 is shut. Not every
                # doorbell has that port open, and a doorbell is the one device
                # that never joins the CGI event stream, so on this firmware it
                # had no event transport at all.
                #
                # Both halves were measured on the same model, a DH-DB6I, which
                # is why this is a fallback rather than a second stream:
                #
                #   fw 1.000.020000000.9.R   DHIP 5000 open, presses arrive
                #                            (@phabibjr, #1131)
                #   fw 2.820.010000000.33.R  DHIP 5000 refused, and the CGI
                #                            attach carries the press as
                #                            _DoTalkAction_ Invite and
                #                            PhoneCallDetect (@growlocally, #1187)
                #
                # Both of those codes are already translated to DoorbellPressed,
                # so the press needs no new parsing, only a socket that is open.
                #
                # `ConnectionRefusedError` rather than the `OSError` it derives
                # from, because the question is whether the port is shut and not
                # whether the doorbell is awake. A timeout or an unreachable
                # host is a doorbell that is off the network.
                #
                # A refusal alone is not enough either, and this is the case the
                # type check does not cover: a doorbell that is rebooting
                # answers the connect and refuses it, because the TCP stack is
                # up before the DHIP service has bound the port. So a working
                # VTO restarting, or Home Assistant restarting beside one, would
                # otherwise move to the CGI stream for the session and take the
                # hang-up service with it. Hence both conditions: this listener
                # has never had a socket, and the refusal has repeated.
                #
                # Returning is what keeps one transport running. The loop does
                # not go on retrying DHIP beside the CGI stream, so a press
                # cannot arrive down both and be reported twice, and the error
                # this handler logs every retry stops rather than repeating for
                # as long as Home Assistant is up.
                if isinstance(ex, ConnectionRefusedError):
                    refusals_in_a_row += 1
                else:
                    refusals_in_a_row = 0
                if (
                    refusals_in_a_row >= self.DHIP_REFUSALS_BEFORE_CGI
                    and not ever_connected
                    and self._cgi_events_can_replace_dhip()
                ):
                    _LOGGER.warning(
                        "The doorbell at %s refused a connection on port 5000 %d "
                        "times and has never answered there, so its events are "
                        "taken from the CGI event stream instead of the DHIP "
                        "listener: %s",
                        self._address,
                        refusals_in_a_row,
                        ex,
                    )
                    await self.async_start_event_listener()
                    return
                delay, consecutive_failures = vto_retry_state(
                    time.monotonic() - started,
                    consecutive_failures,
                    getattr(protocol, "received_data", False),
                )
                _LOGGER.error(
                    "VTO connection to %s failed, retrying in %ss: %s",
                    self._address,
                    round(delay),
                    ex,
                )
                await asyncio.sleep(delay)
                continue

            # A refused login, before the retry arithmetic. The doorbell had no
            # budget at all: the CGI event stream stops offering credentials a
            # device keeps refusing, and this listener reconnected within ten
            # seconds for ever, spending one failed login per attempt against a
            # box that locks the source IP for about half an hour. That is #729
            # on the other transport, and it was silent.
            refused = getattr(protocol, "login_refused", None)
            if refused is not None and self._note_vto_login_refusal(refused):
                return

            delay, consecutive_failures = vto_retry_state(
                time.monotonic() - started,
                consecutive_failures,
                # A refused login means the device spoke and the attach achieved
                # nothing, which is exactly what stream_lifetime separates: the
                # challenge and the refusal are not a connection that worked, so
                # this backs off instead of reconnecting at once.
                protocol.received_data and refused is None,
            )
            if delay:
                _LOGGER.warning(
                    "Disconnected from VTO at %s, reconnecting in %ss",
                    self._address,
                    round(delay),
                )
                await asyncio.sleep(delay)
            else:
                # It was connected and talking, so the socket ending is not the
                # device refusing us. Go straight back.
                _LOGGER.warning(
                    "Disconnected from VTO at %s, reconnecting", self._address
                )

    async def async_stop(self, event: Any = None):
        """Stop anything we need to stop"""
        self._cancel_ptz_position_timer()
        await _release_host_stream(self)
        if self._vto_task is not None:
            task = self._vto_task
            self._vto_task = None
            # Close the transport before cancelling: the task is parked on
            # `await protocol.disconnected`, and cancelling a task does not
            # close an asyncio transport. Leaving it open leaks the socket to
            # port 5000, its event subscription and its keep-alive for an entry
            # that no longer exists, once per reload.
            client = getattr(self, "_vto_client", None)
            if client is not None:
                client.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._close_session()

    async def _close_session(self) -> None:
        _LOGGER.debug("Closing Session")
        try:
            await self.client.close()
        except Exception:
            _LOGGER.debug("Failed to close the client's RPC2 session", exc_info=True)
        if self._session is not None:
            try:
                await self._session.close()
                self._session = None
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("serverConnect - failed to close session")
            finally:
                await _release_connector(self._address)

    def _restore_poll_interval(self) -> None:
        """Put the configured interval back after a device starts answering."""
        # Read it back from the entry rather than remembering it: the user may
        # have changed the option while we were backed off, and their new value
        # should win over whatever we were doubling from.
        configured = get_configured_scan_interval(self.config_entry)
        if self.update_interval != configured:
            _LOGGER.debug(
                "%s is answering again, polling every %ss",
                self._address,
                configured.total_seconds(),
            )
            self.update_interval = configured

    def _back_off_poll_interval(self, consecutive: int) -> None:
        """Poll a device that is not answering less often, not just as often.

        Every request costs the device a connection and a login it has to
        refuse. Keeping the configured cadence against a device that is already
        refusing is what turns a device that ran out of connections into one
        that stays out of them until it is power cycled.
        """
        interval = failure_backoff(
            get_configured_scan_interval(self.config_entry), consecutive
        )
        if self.update_interval != interval:
            _LOGGER.debug(
                "%s has failed %s times, backing off to %ss",
                self._address,
                consecutive,
                interval.total_seconds(),
            )
            self.update_interval = interval

    def _reads_ptz_position(self) -> bool:
        """Whether this device reports its position and a select shows it."""
        return self._supports_ptz_position and self._wanted_by(SELECT)

    @callback
    def _cancel_ptz_position_timer(self) -> None:
        if self._ptz_position_timer is not None:
            self._ptz_position_timer()
            self._ptz_position_timer = None

    async def async_read_ptz_position(self) -> None:
        """Ask which preset the camera is at, and nothing else (#1326).

        A movement command changes one thing the poll holds. A full refresh
        after it was a poll of everything, and an expensive one, because a CGI
        write also forgets every shared read of the device: 8 seconds on the
        reporter's cameras, which the press waited for and every later press
        queued behind.

        Never raises. The camera has already moved, so a refused read must not
        report the command as failed; the next poll asks again.
        """
        self._cancel_ptz_position_timer()
        if self.retired or not self._reads_ptz_position():
            return
        try:
            position = await self.client.async_get_ptz_position(fresh=True)
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug("Could not get preset position", exc_info=exception)
            return
        self._ptz_position_reads += 1
        # An answer with no preset in it reads as "0", as it does in the poll.
        self.data = {**(self.data or {}), "status.PresetID": "0", **position}
        self._preset_position = self.data["status.PresetID"] or "0"
        self.async_update_listeners()

    @callback
    def async_read_ptz_position_soon(self) -> None:
        """Read the position once the movement commands have stopped.

        Each command puts the read off again, so holding a direction down on a
        dashboard costs one request at the end of it.
        """
        self._cancel_ptz_position_timer()
        if self.retired or not self._reads_ptz_position():
            return

        async def _read(_now) -> None:
            self._ptz_position_timer = None
            await self.async_read_ptz_position()

        self._ptz_position_timer = async_call_later(
            self.hass,
            PTZ_POSITION_DELAY_SECONDS,
            HassJob(_read, "dahua ptz position", cancel_on_shutdown=True),
        )

    def _wanted_by(self, *platforms: str) -> bool:
        """Whether anything that reads this answer is actually loaded.

        The poll used to fetch purely on what the device reported supporting,
        so an entry with `select` switched off still paid for a PTZ position
        read on every cycle to feed an entity that was never created. Each of
        those costs the device a connection and a login it has to refuse.

        Read from the entry options rather than `coordinator.platforms`: the
        first refresh runs before the platforms are forwarded, so that list is
        still empty then and everything would be skipped on the first poll.
        """
        return any(
            self.config_entry.options.get(platform, True) for platform in platforms
        )

    def _note_probe_refusal(self, name: str, exception) -> None:
        """Remember what the device said when a capability probe failed.

        An HTTP status is the device answering, and a 400 for a config table
        is it saying it does not serve that table. That is a fact about the
        model and it generalises. A timeout or a dropped connection is the
        device not answering, which is a fact about that moment and
        generalises to nothing.

        Both used to end at `self._supports_x = False`, which records that
        the feature is off and throws away which of the two it was. Every
        capability is remembered and every refusal is discarded, and the
        refusal is the half that says what a model will not do. Not having
        that, per model, is what the model-name matching in #570, #676 and
        #690 exists to work around.
        """
        status = getattr(exception, "status", None)
        if status is None:
            # An RPC2 refusal carries a code rather than an HTTP status, and a
            # code is still the device answering -- see Rpc2MethodRefused.
            status = getattr(exception, "code", None)
        # ⚠ And a third shape, which has neither: the call SUCCEEDED and the
        # table was not in the reply. That is the device answering "I have no
        # such table", and judging it by the absence of a status filed it as
        # silence -- #1114, where it kept the leftover-rows card off every one
        # of seventeen entries. `Rpc2TableAbsent` says so explicitly rather
        # than being inferred from an exception type, so any future reader of
        # a table can do the same without this method learning its name.
        answered = status is not None or bool(getattr(exception, "answered", False))
        # Self-initialising, because a probe must never be the thing that
        # raises. Coordinators are built with object.__new__ in a dozen
        # tests, which skips __init__, and a capability probe is exactly
        # the wrong place to start depending on that having run.
        refusals = getattr(self, "_probe_refusals", None)
        if refusals is None:
            refusals = self._probe_refusals = {}
        refusals[name] = {
            "answered": answered,
            "status": status,
            "error": type(exception).__name__,
        }

    def _note_probe_answered(self, name: str) -> None:
        """Forget that a probe once went unanswered, because it just did.

        Only silence is forgotten. A refusal carrying a status stays on the
        record: that is the device saying what it does not do, and it is the
        half `_note_probe_refusal` exists to keep.
        """
        refusals = getattr(self, "_probe_refusals", None) or {}
        if not refusals.get(name, {}).get("answered", True):
            refusals.pop(name, None)

    def probes_that_may_still_answer(self) -> set:
        """Unanswered questions whose entity could still turn up.

        ⭐ The distinction `probes_that_did_not_answer` cannot make, and what
        a caller deciding whether to WAIT actually needs. A probe is worth
        waiting on only while something will ask again:

        - it must be in `RETRYABLE_CAPABILITIES`, because nothing else is
          ever re-asked, and
        - it must have retries left, because `_async_retry_capabilities`
          skips a name once `spent >= MAX_CAPABILITY_RETRIES`,
        - unless the request is in the air right now, which counts however
          much of the budget it has already taken.

        ⚠ That last clause is @rroller on #1125, and without it the fix had a
        hole exactly where it mattered. `_async_retry_unanswered_capabilities`
        charges the attempt BEFORE awaiting the probe, so on the final attempt
        this method stopped reporting the name while the request was still
        running and could still build an entity. He paused that probe, called
        `async_offer_leftover_rows` against the real registry, and it offered
        a row that had been withheld a moment earlier. The repair flow
        confirms removal through the same gate, so it would have accepted
        deleting a row whose entity was on its way.

        Raised by @kmich on #1114: *"Decide whether a probe that has spent its
        retry budget should still hold the gate shut. As written, one silent
        probe blocks the card for good."* He is right, and the gate's own
        comment is what gives it away -- it says the entity "is still to come:
        the retry builds it when the device finally replies", which stops
        being true the moment the last retry is spent. After that the row is
        not pending, it is absent, and waiting for it is waiting for nothing.

        Derived from the two pieces of state that already exist rather than
        tracked beside them, so it cannot come to disagree with the loop that
        does the retrying.
        """
        attempts = getattr(self, "_capability_retries", None) or {}
        in_flight = getattr(self, "_capability_probes_in_flight", None) or set()
        unanswered = self.probes_that_did_not_answer()
        return {
            name
            for name in unanswered
            if name in in_flight
            or (
                name in RETRYABLE_CAPABILITIES
                and attempts.get(name, 0) < MAX_CAPABILITY_RETRIES
            )
        }

    def probes_that_did_not_answer(self) -> set:
        """Capability questions this device has not answered either way.

        Derived from the refusals already recorded rather than tracked beside
        them, so the two cannot come to disagree about what happened.
        """
        refusals = getattr(self, "_probe_refusals", None) or {}
        return {
            name for name, refusal in refusals.items() if not refusal.get("answered")
        }

    async def _async_retry_lighting(self) -> bool:
        """Whether an infrared light turned up that was missed at setup."""
        if await self.async_detect_lighting_support() and not self._supports_lighting:
            self._supports_lighting = True
            return True
        return False

    async def _async_probe_encode_audio(self) -> bool:
        """Ask which audio fields this channel's encoder has, and remember them.

        One judgment for setup and for the later retry. The capability is the
        keys this channel's row carries, not that the read worked: a device
        with no audio answers the table and simply has no `AudioEnable` or
        `Audio.AudioSource` in it, and that is a settled no.

        The read is the strict one. `async_get_config` turns an HTTP 400, 403
        or 500 into `{}`, which looks exactly like that settled no, so a
        refused encoder left the audio switch and the audio source select
        uncreated with nothing recorded anywhere -- not even in the dump,
        since no refusal was noted either. A refusal with a status is an
        answer and is not retried; only silence is.

        Gated here rather than at the call site because the retry has to apply
        the same gate, and two call sites of one gate is how the two come to
        disagree (@rroller on #1201).

        The poll reads this table only where these keys were found, so without
        the retry nothing ever asked again: setup's empty answer closed the
        loop for the life of the entry.
        """
        if not self._wanted_by(SWITCH, SELECT):
            return False
        try:
            encode = await self.client.async_probe_encode()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("encode", probe_error)
            return False
        self._note_probe_answered("encode")
        prefix = f"table.Encode[{self._channel}]."
        self._encode_audio_keys = tuple(
            key
            for key in encode
            if key.startswith(prefix)
            and (key.endswith(".AudioEnable") or key.endswith(".Audio.AudioSource"))
        )
        self._encode_audio_last_values = {
            key: encode[key] for key in self._encode_audio_keys
        }
        _LOGGER.debug(
            "Channel %s reports encoder audio fields %s",
            self._channel,
            sorted(self._encode_audio_keys) or "none",
        )
        return bool(self._encode_audio_keys)

    async def _async_retry_encode(self) -> bool:
        """Whether an encoder's audio fields turned up after setup missed them.

        What the gate said is read first, because the probe is the thing that
        writes it: asking afterwards would compare the answer with itself.
        """
        already = bool(self._encode_audio_keys)
        return await self._async_probe_encode_audio() and not already

    async def _async_retry_lighting_v2(self) -> bool:
        """Whether an illuminator turned up that was missed at setup."""
        try:
            table = await self.client.async_get_lighting_v2()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("lighting_v2", probe_error)
            return False
        self._note_probe_answered("lighting_v2")
        if isinstance(table, dict):
            self._note_lighting_v2_table(table)
            if isinstance(getattr(self, "data", None), dict):
                self.data.update(table)
        if not self._supports_lighting_v2:
            self._supports_lighting_v2 = True
            await self._async_discover_illuminator_route()
            return True
        return False

    async def _async_discover_illuminator_route(self) -> None:
        """Ask which white-light contract this channel's illuminator needs.

        A recorder channel -- a VSIPP on an NVR -- drives its lamp through the
        channel-scoped two-table shape, and the whole-table write that #959
        measured does not reach it. So this is not an optional extra once
        Lighting_V2 is there: an illuminator on the wrong route is an entity
        that answers and a lamp that stays dark.

        ⚠ The retry is why this has a name rather than living inline at its
        setup call site. `_supports_lighting_v2` is set in two places and only
        setup asked this, so a table that turned up late arrived with its
        routing question unasked (@rroller on #1201). Two call sites of one
        gate is how that happened, so there is now one.

        Mutually exclusive with the Color4M whole-table path, which setup
        settles first and which this must not override. getattr, not a bare
        read: both flags are set in __init__, but the suite builds
        coordinators with object.__new__ and sets only some attributes, and
        uses_lighting_scheme_illuminator already reads this one the same way.
        """
        if not getattr(self, "_supports_lighting_v2", False) or getattr(
            self, "_supports_lighting_scheme_illuminator", False
        ):
            return
        # The probe is read-only and self-guards, but keep the call itself from
        # ever failing setup: a capability question must not be the thing that
        # stops a device initialising.
        try:
            self._supports_channel_scoped_illuminator = (
                await self.client.async_channel_scoped_white_light_supported(
                    self._channel
                )
            )
        except Exception:  # pylint: disable=broad-except
            self._supports_channel_scoped_illuminator = False
        _LOGGER.debug(
            "Device supports channel-scoped illuminator=%s",
            self._supports_channel_scoped_illuminator,
        )

    async def _async_probe_day_night_color(self) -> bool:
        """Ask this channel whether it has a Day/Night mode, and remember it.

        One judgment, used by setup and by the later retry, because the rule it
        applies is easy to get subtly different in two places: the answer is
        whether *this channel's row* came back, not whether the request raised.
        A device can answer 200 with an empty body for a table it does not
        have, which is the device answering, and `_note_probe_answered` is what
        stops it being asked again.

        The read is the strict one (`async_probe_video_in_options`), not
        `async_get_config`: the lenient form turns an HTTP 403 into `{}`, which
        would record a restricted account as a model without the table and
        leave the diagnostics dump with an empty capability list and no
        refusal beside it. A refusal with a status is an answer, so it is not
        retried; only silence is.

        Only silence leaves the question open. Setting the flag False with it
        is what setup always did, and is safe to keep here: the flag starts
        False and a retry only runs for a probe that has never answered, so
        there is no earlier yes for this to overwrite.
        """
        try:
            options = await self.client.async_probe_video_in_options()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("day_night_color", probe_error)
            self._supports_day_night_color = False
            self._image_option_fields = frozenset()
            return False
        self._note_probe_answered("day_night_color")
        self._supports_day_night_color = (
            day_night_color_name(options, self._channel) is not None
        )
        # The same read carries WDR. Cached whole table, so this costs nothing
        # beside the Day/Night answer it was already making.
        self._image_option_fields = image_option_fields(options, self._channel)
        _LOGGER.debug(
            "Channel %s reports image options %s",
            self._channel,
            sorted(self._image_option_fields) or "none",
        )
        return self._supports_day_night_color

    async def _async_retry_day_night_color(self) -> bool:
        """Whether either family this probe gates turned up late.

        Setup and the retry share the one probe, which now fills two answers:
        `_supports_day_night_color` and `_image_option_fields` (WDR). Both
        entity families are gated on the retry's result, so the comparison is
        per family rather than an OR of "was anything there before".

        The poll decides each cycle whether to read the table, so the controls
        work from the next poll rather than reading unknown until a reload.

        A capability arriving here arrives with its question about which table
        to read still unasked, so this is where that question is put. It costs
        one extra read, once, on the poll the capability turns up on, and only
        where the select platform is loaded.
        """
        already = (
            self._supports_day_night_color,
            frozenset(self._image_option_fields),
        )
        await self._async_probe_day_night_color()
        if self._supports_day_night_color and not already[0]:
            await self._async_discover_day_night_source()
        return (
            self._supports_day_night_color,
            frozenset(self._image_option_fields),
        ) != already

    async def _async_probe_smart_motion_detect(self) -> bool:
        """Ask for the SmartMotionDetect table, and remember what came back.

        One judgment for setup and for the later retry, because the rule is
        easy to get subtly different in two places. The table is host wide and
        sparse: only the channels that can do it get a row, so this channel's
        row is the capability, and `supports_smart_motion_detection` reads that
        row straight out of `data`.

        Which is why the answer goes into `data` rather than beside it. The
        retry runs at the top of a poll and the platform rebuild it asks for is
        a task, so that rebuild can run before this poll's own read of the
        table has landed. A switch and a select that found no row then would
        never be created, and nothing would ask a second time.

        Three answers, and the read is the strict one so they can be told
        apart (`async_get_config` would hand all of them back as {}):

        - **The device said no.** A 403 is the account's rights and a 400 is a
          table it does not serve; a 200 carrying no rows, or rows only for
          other channels, is the same. Recorded as answered and not asked
          again, and the poll does not read the table.
        - **The device failed to answer.** A timeout, or a 5xx: see
          `probe_failure_is_temporary`. The question stays open, and
          `_async_retry_unanswered_capabilities` asks again on later polls, up
          to `MAX_CAPABILITY_RETRIES`. Until one of those is answered the poll
          does not read the table either.
        - **Rows.** Supported, and the poll reads it.

        The middle one is rroller's review of #1243: a 500 at setup followed by
        a good table left neither the poll nor the retry able to ask for it,
        because the 500 had been filed with the refusals.
        """
        try:
            table = await self.client.async_probe_smart_motion_detection()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("smart_motion_detect", probe_error)
            if probe_failure_is_temporary(probe_error):
                # A status makes `_note_probe_refusal` call it an answer. This
                # one is not, so it stays among the questions still open.
                self._probe_refusals["smart_motion_detect"]["answered"] = False
            self._supports_smart_motion_detection = False
            return False
        self._note_probe_answered("smart_motion_detect")
        # Only a table with rows in it. Taking an empty answer as support
        # meant the poll asked for a table it had been refused, every poll,
        # for days (#1235). A row for any channel still counts, as before:
        # which channel's row is this one's is decided per channel by
        # `supports_smart_motion_detection`.
        self._supports_smart_motion_detection = bool(smart_motion_row_indices(table))
        if getattr(self, "data", None) is None:
            self.data = {}
        self.data.update(table)
        return self.supports_smart_motion_detection()

    async def _async_retry_smart_motion_detect(self) -> bool:
        """Whether a smart motion row turned up that was missed at setup.

        The smart motion switch and the Sensitivity select are the entities
        this gates, and the poll decides each cycle whether to read the table,
        so both work from the next poll rather than reading unknown until a
        reload.

        What the gate said is read first, because the probe is the thing that
        writes what the gate reads: asking afterwards would compare the answer
        with itself.
        """
        already = self.supports_smart_motion_detection()
        return await self._async_probe_smart_motion_detect() and not already

    async def _async_probe_alarm_output(self) -> bool:
        """Ask how many alarm outputs this device has, and remember the answer.

        One judgment for setup and for the later retry. The capability is not
        "the read worked", it is "the device reports at least one output".

        It used to insist on exactly one, because the multi-output
        `getOutState` encoding was unverified. It is a bitmask: forcing
        `AlarmOut[5].Mode = 1` on a six-relay DHI-NVR5464-16P-EI makes the
        answer 32 and returning it to 0 makes it 0 again. So a recorder's
        relays are readable now rather than withheld.

        A body that does not parse as a number is the device answering with
        something this cannot use, which is a settled fact about the firmware
        rather than a question still open. Only silence stays open.
        """
        try:
            answer = await self.client.async_get_alarm_output_slots()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("alarm_output", probe_error)
            self._alarm_output_slots = 0
            _LOGGER.debug("Device alarm output slots=%s", self._alarm_output_slots)
            return False
        self._note_probe_answered("alarm_output")
        try:
            self._alarm_output_slots = max(0, int(answer.get("result", "0")))
        except (ValueError, TypeError):
            self._alarm_output_slots = 0
        _LOGGER.debug("Device alarm output slots=%s", self._alarm_output_slots)
        if self._alarm_output_slots:
            # Only for the names, and only when there is something to name.
            # Entirely optional: a relay with no name still gets a switch,
            # numbered the way the device numbers it.
            try:
                self._alarm_output_names = (
                    await self.client.async_get_alarm_output_names()
                )
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug(
                    "No alarm output names on %s", self._address, exc_info=True
                )
        return self.supports_alarm_output()

    async def _async_retry_alarm_output(self) -> bool:
        """Whether an alarm output turned up that was missed at setup.

        The alarm output switch is the entity this gates, and the poll decides
        each cycle whether to read its state, so a switch created from a late
        answer reads a real value from the next poll.

        What the gate said is read first, because the probe is the thing that
        writes what the gate reads: asking afterwards would compare the answer
        with itself.
        """
        already = self.supports_alarm_output()
        return await self._async_probe_alarm_output() and not already

    async def _async_probe_cloud_connection(self) -> bool:
        """Ask for the cloud table, and judge on the key the switch reads.

        On the key and not on the read having worked: a 200 can carry a table
        without it. Measured on a VTO2311R-WP, which answers with the table,
        `table.VSP_PaaS.Enable` included.

        A 400 or a table without the key settles it. A timeout or a 5xx does
        not: see `probe_failure_is_temporary`. A VTO2000A answers HTTP 500 for
        VSP_PaaS every time, while four other tables answer 200 on the same
        request with the same credentials. Nothing in one 500 tells that from a
        device still starting, so it is asked `MAX_CAPABILITY_RETRIES` more
        times and then left alone, still without a switch.
        """
        try:
            table = await self.client.async_get_cloud_connection()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("cloud_connection", probe_error)
            if probe_failure_is_temporary(probe_error):
                # A status makes `_note_probe_refusal` call it an answer. This
                # one is not, so a later poll asks again.
                self._probe_refusals["cloud_connection"]["answered"] = False
            self._supports_cloud_connection = False
            return False
        self._note_probe_answered("cloud_connection")
        self._supports_cloud_connection = CLOUD_CONNECTION_ENABLE in table
        _LOGGER.debug(
            "Device supports a cloud connection switch=%s",
            self._supports_cloud_connection,
        )
        return self._supports_cloud_connection

    async def _async_retry_cloud_connection(self) -> bool:
        """Whether a cloud table turned up that was missed at setup."""
        already = self._supports_cloud_connection
        return await self._async_probe_cloud_connection() and not already

    async def _async_probe_h265_auto_switch(self) -> bool:
        """Ask a recorder for its H.265 Auto Switch, and judge on the key.

        Only a recorder adds cameras, so nothing else is asked. The gate is in
        here rather than at the call so that the retry applies the same one.

        A 400 or a table without the key settles it. A timeout or a 5xx does
        not: see `probe_failure_is_temporary`.
        """
        if not self.is_recorder_host():
            return False
        try:
            table = await self.client.async_get_sync_locality()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("h265_auto_switch", probe_error)
            if probe_failure_is_temporary(probe_error):
                # A status makes `_note_probe_refusal` call it an answer. A 503
                # is not one, so a later poll asks again (rroller on #1321).
                self._probe_refusals["h265_auto_switch"]["answered"] = False
            self._supports_h265_auto_switch = False
            return False
        self._note_probe_answered("h265_auto_switch")
        self._supports_h265_auto_switch = H265_AUTO_SWITCH_ENABLE in table
        _LOGGER.debug(
            "Device supports H.265 Auto Switch=%s", self._supports_h265_auto_switch
        )
        return self._supports_h265_auto_switch

    async def _async_retry_h265_auto_switch(self) -> bool:
        """Whether the H.265 Auto Switch turned up that was missed at setup."""
        already = self._supports_h265_auto_switch
        return await self._async_probe_h265_auto_switch() and not already

    async def _async_probe_doorbell_chime(self) -> bool:
        """Ask a doorbell for its chime table, and judge on the key (#1258).

        Only a doorbell is asked. Nothing else has a chime to silence, and
        the table is absent from the two other devices measured, a
        DHI-NVR5464 (403 `Authority:check failure`) and a VTO2000A (500
        `Error`), so asking every camera and every recorder channel would buy
        a refusal each. `async_get_config` turns either into {}, which is why
        the judgment is on the key the select reads rather than on whether
        the read raised. Measured with the key on an AD410 by @prashker.
        """
        if not self.is_doorbell():
            self._supports_doorbell_chime = False
            return False
        try:
            table = await self.client.async_get_external_doorbell()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("doorbell_chime", probe_error)
            self._supports_doorbell_chime = False
            return False
        self._note_probe_answered("doorbell_chime")
        self._supports_doorbell_chime = DOORBELL_CHIME_TYPE in table
        _LOGGER.debug(
            "Device supports a doorbell chime select=%s",
            self._supports_doorbell_chime,
        )
        return self._supports_doorbell_chime

    async def _async_retry_doorbell_chime(self) -> bool:
        """Whether a chime table turned up that was missed at setup."""
        already = self._supports_doorbell_chime
        return await self._async_probe_doorbell_chime() and not already

    def _talk_follows_the_audio_output(self) -> bool:
        """Whether this device is one whose own answer decides the talk button.

        A camera Home Assistant talks to directly, and nothing else:

        * a doorbell is offered talking already, without being asked.
        * a recorder answers the question for its own audio output, which
          says nothing about the camera behind a channel. Whether talking
          reaches a channel's camera through a recorder has not been measured.
        * an indoor monitor has not been measured either.
        """
        return not (
            self.is_doorbell()
            or self.uses_recorder_deterrence()
            or self.is_indoor_monitor()
        )

    async def _async_probe_audio_output(self) -> bool:
        """Ask a directly connected camera whether it has an audio output (#177).

        Home Assistant's talk button sends audio on the RTSP backchannel, and
        was offered on doorbells only. Measured by @kmich on two cameras: the
        one that answers `result=1` here (a DH-IPC-HDW3549H-AS-PV, which has a
        speaker) describes a `sendonly` audio track when asked for the
        backchannel, and the one that answers `result=0` (an
        IPC-HDW2549TM-S-IL, microphone only) answers 404 to the same request.
        So the answer agrees with the transport on both.

        Judged on the number, not on whether the read raised. Only a device
        `_talk_follows_the_audio_output` names is asked, so nothing else pays
        a request for it.
        """
        if not self._talk_follows_the_audio_output():
            self._supports_audio_output = False
            return False
        try:
            count = await self.client.async_get_audio_output_count()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("audio_output", probe_error)
            if probe_failure_is_temporary(probe_error):
                # A status makes `_note_probe_refusal` call it an answer. A
                # 503 is the camera failing, not the camera saying it has no
                # output, so the question stays open and a later poll asks
                # again. Filed as an answer, the button stayed away until a
                # reload (rroller's review of #1250).
                self._probe_refusals["audio_output"]["answered"] = False
            self._supports_audio_output = False
            return False
        self._note_probe_answered("audio_output")
        self._supports_audio_output = bool(count) and count > 0
        _LOGGER.debug(
            "Device says it has %s audio outputs, so talking is offered=%s",
            count,
            self._supports_audio_output,
        )
        return self._supports_audio_output

    async def _async_retry_audio_output(self) -> bool:
        """Whether an audio output turned up that was missed at setup.

        Builds no entity. The camera reads `supports_talking` again after
        every poll, so the button appears on the stream that already exists.
        """
        already = self._supports_audio_output
        return await self._async_probe_audio_output() and not already

    async def _async_probe_intelli_tour(self) -> bool:
        """Ask for the tour table, and judge on this channel's own row.

        The read is the whole table, because the device serves it that way and
        the shared cache then costs one request for every channel. What is
        judged is one key: `table.IntelliTour[<this channel>].Enable`.

        Three ways this would be wrong if it judged anything else:

        * on whether the read raised. `async_get_config` turns a refusal into
          {}, so every device would be said to have a tour.
        * on the table being non-empty. A dual sensor camera serves one table
          with a row per channel, so the panorama channel would get a switch
          that writes to a row it does not have.
        * on the row existing. Row [0] of the measured camera is `null`, which
          is a row without the key rather than no row.
        """
        try:
            table = await self.client.async_get_intelli_tour()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("intelli_tour", probe_error)
            self._supports_intelli_tour = False
            return False
        self._note_probe_answered("intelli_tour")
        self._supports_intelli_tour = INTELLI_TOUR_ENABLE.format(self._channel) in table
        _LOGGER.debug(
            "Channel %s supports an AI tour switch=%s",
            self._channel,
            self._supports_intelli_tour,
        )
        return self._supports_intelli_tour

    async def _async_retry_intelli_tour(self) -> bool:
        """Whether a tour row turned up that was missed at setup."""
        already = self._supports_intelli_tour
        return await self._async_probe_intelli_tour() and not already

    async def _async_probe_disarming_linkage(self) -> bool:
        """Ask for the DisableLinkage table, and remember what came back.

        One judgment for setup and for the later retry, and judged on the key
        the switch will read rather than on whether the read raised. This read
        goes through `async_get_config`, which turns any HTTP refusal into {},
        so a device without the table raised nothing and was recorded as
        having it.

        Measured on a VTO2000A door station: `getConfig&name=DisableLinkage`
        answers HTTP 500 with the body `Error`, and so does DisableEventNotify,
        while `MotionDetect` on the same device answers 200. So the device is
        reachable, the credentials are right and the path is served; those two
        tables are simply not there. It was given both switches anyway, and
        both have read off since the day they were created, because the key
        they read never arrives. A write would address the same absent table.

        That is the rule AGENTS.md states, applied here: an entity that can
        only ever read unknown is worse than no entity. A device that does
        report the key is unaffected, measured on a DHI-NVR5464-16P-EI, which
        answers 200 with `table.DisableLinkage.Enable=false` for every channel.
        """
        try:
            table = await self.client.async_get_disarming_linkage()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("disarming_linkage", probe_error)
            self._supports_disarming_linkage = False
            _LOGGER.debug(
                "Device supports disarming linkage=%s", self._supports_disarming_linkage
            )
            return False
        self._note_probe_answered("disarming_linkage")
        self._supports_disarming_linkage = DISARMING_LINKAGE_ENABLE in table
        _LOGGER.debug(
            "Device supports disarming linkage=%s", self._supports_disarming_linkage
        )
        return self._supports_disarming_linkage

    async def _async_retry_disarming_linkage(self) -> bool:
        """Whether a disarming linkage turned up that was missed at setup.

        Two switches are gated on this, the linkage itself and the event
        notifications beside it, and the poll decides each cycle whether to
        read the table, so both work from the next poll rather than reading
        nothing until a reload.
        """
        already = self._supports_disarming_linkage
        return await self._async_probe_disarming_linkage() and not already

    async def _async_probe_event_notifications(self) -> bool:
        """Ask for the DisableEventNotify table, and remember what came back.

        The same shape and the same judgment as
        `_async_probe_disarming_linkage`, one table along, and refused by the
        same door station in the same way.
        """
        try:
            table = await self.client.async_get_event_notifications()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("event_notifications", probe_error)
            self._supports_event_notifications = False
            _LOGGER.debug(
                "Device supports event notifications=%s",
                self._supports_event_notifications,
            )
            return False
        self._note_probe_answered("event_notifications")
        self._supports_event_notifications = EVENT_NOTIFY_ENABLE in table
        _LOGGER.debug(
            "Device supports event notifications=%s",
            self._supports_event_notifications,
        )
        return self._supports_event_notifications

    async def _async_retry_event_notifications(self) -> bool:
        """Whether event notifications turned up that were missed at setup.

        No entity is gated on this one. The switch beside the disarming
        linkage is created with it, and this flag decides whether the poll
        reads the value that switch shows, so a channel whose probe went
        silent had a switch that could only ever read off.
        """
        already = self._supports_event_notifications
        return await self._async_probe_event_notifications() and not already

    async def _async_probe_coaxial_control(self) -> bool:
        """Ask for the coaxial control status, and remember what came back.

        One judgment for setup and for the later retry. The handler stays
        narrower than the others on purpose: `PROBE_REFUSED` is an HTTP
        response or a timeout, so a connection failure here still fails setup
        rather than being read as a camera without the feature. #854 is what
        the HTTP half is for, three AD410s that never finished setup because
        an RPC2 refusal of this status was treated as fatal.

        No entity is gated on this. `supports_siren` and
        `supports_security_light` decide that from the model and from the RPC2
        deterrence probe, and this flag decides whether the poll reads the
        status those entities show. A channel that lost it has a siren switch
        and a security light that can only ever read off, and on a flood light
        it is the `WhiteLight` field of this same status that says whether the
        lamp is lit.
        """
        try:
            await self.client.async_get_coaxial_control_io_status(
                self.get_coaxial_status_channel()
            )
        except PROBE_REFUSED as probe_error:
            self._note_probe_refusal("coaxial_control", probe_error)
            self._supports_coaxial_control = False
            return False
        self._note_probe_answered("coaxial_control")
        self._supports_coaxial_control = True
        return True

    async def _async_retry_coaxial_control(self) -> bool:
        """Whether the coaxial status turned up after going unanswered.

        Not asked again where setup never asked: a channel with no entity that
        reads the status, or one that drives deterrence over RPC2, records no
        refusal, and only a recorded refusal is retried.

        What the gate said is read first, because the probe is the thing that
        writes it: asking afterwards would compare the answer with itself.
        """
        already = self._supports_coaxial_control
        return await self._async_probe_coaxial_control() and not already

    async def _async_probe_video_color(self) -> bool:
        """Ask which picture adjustments this channel reports, and remember.

        One judgment for setup and for the later retry. Judged on this
        channel's own fields rather than on the request succeeding: see
        `video_color_fields`. A device that names none gets no sliders, which
        is the rule the profile sensor established (#641).

        #1006 is why there is a probe at all: a camera account in the device's
        `user` group answers 403 to this table, and the read sat in the poll's
        gather with no capability check and no handler, so one refusal failed
        the whole refresh.

        Costs a recorder one request rather than one per channel. The URL
        carries no channel, so the shared read cache answers it once for every
        channel setting up.
        """
        try:
            table = await self.client.async_get_video_color()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("video_color", probe_error)
            self._video_color_fields = frozenset()
            return False
        self._note_probe_answered("video_color")
        fields = set(video_color_fields(table, self._channel))
        if video_color_style_supported(table, self._channel):
            fields.add("Style")
        self._video_color_fields = frozenset(fields)
        _LOGGER.debug(
            "Channel %s reports picture adjustments %s",
            self._channel,
            sorted(self._video_color_fields) or "none",
        )
        return bool(self._video_color_fields)

    def _observe_profile_management(self, mode_data: dict) -> bool:
        """Learn Profile Management from a VideoInMode read already in hand.

        Exposure setup already reads this host-wide table. Reusing that answer
        keeps Profile Management from adding a fourth identical setup request.
        """
        already = self.supports_profile_management()
        option = resolve_profile_management_mode(mode_data, self._channel)
        self._profile_management_mode = option
        self._supports_profile_management = option is not None
        return self.supports_profile_management() and not already

    def _observe_profile_schedule(self, mode_data: dict) -> bool:
        """Learn Schedule times from a VideoInMode read already in hand."""
        already = self.supports_profile_schedule()
        self._profile_schedule_times = resolve_profile_schedule_times(
            mode_data, self._channel
        )
        return self.supports_profile_schedule() and not already

    async def _async_probe_profile_schedule(self) -> bool:
        """Read Schedule when no enabled exposure platform supplies the table."""
        try:
            mode_data = await self.client.async_get_video_in_mode()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("profile_schedule", probe_error)
            return False
        self._note_probe_answered("profile_schedule")
        self._observe_profile_management(mode_data)
        self._observe_profile_schedule(mode_data)
        return self.supports_profile_schedule()

    async def _async_retry_profile_schedule(self) -> bool:
        already = self.supports_profile_schedule()
        return await self._async_probe_profile_schedule() and not already

    async def _async_probe_exposure_anti_flicker(self) -> bool:
        """Check this channel's current profile and its AntiFlicker property."""
        try:
            mode_data = await self.client.async_get_video_in_mode()
            self._observe_profile_management(mode_data)
            self._observe_profile_schedule(mode_data)
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("exposure_anti_flicker", probe_error)
            self._supports_exposure_anti_flicker = False
            return False

        profile_index = active_profile_index(mode_data, self._channel)
        if profile_index is None:
            self._note_probe_answered("exposure_anti_flicker")
            self._supports_exposure_anti_flicker = False
            return False

        try:
            exposure_data = await self.client.async_get_exposure_anti_flicker_config()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("exposure_anti_flicker", probe_error)
            self._supports_exposure_anti_flicker = False
            return False

        self._note_probe_answered("exposure_anti_flicker")
        self._supports_exposure_anti_flicker = (
            exposure_anti_flicker_option(exposure_data, self._channel, profile_index)
            is not None
        )
        return self._supports_exposure_anti_flicker

    async def _async_retry_exposure_anti_flicker(self) -> bool:
        already = self.supports_exposure_anti_flicker()
        had_management = self.supports_profile_management()
        had_schedule = self.supports_profile_schedule()
        answered = await self._async_probe_exposure_anti_flicker()
        return (
            (answered and not already)
            or (self.supports_profile_management() and not had_management)
            or (self.supports_profile_schedule() and not had_schedule)
        )

    async def _async_probe_exposure_mode(self) -> bool:
        """Check this channel's active Profile for a supported Mode value."""
        try:
            mode_data = await self.client.async_get_video_in_mode()
            self._observe_profile_management(mode_data)
            self._observe_profile_schedule(mode_data)
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("exposure_mode", probe_error)
            self._supports_exposure_mode = False
            return False

        profile_index = active_profile_index(mode_data, self._channel)
        if profile_index is None:
            self._note_probe_answered("exposure_mode")
            self._supports_exposure_mode = False
            return False

        try:
            exposure_data = await self.client.async_get_exposure_anti_flicker_config()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("exposure_mode", probe_error)
            self._supports_exposure_mode = False
            return False

        self._note_probe_answered("exposure_mode")
        self._supports_exposure_mode = (
            exposure_mode_option(exposure_data, self._channel, profile_index)
            is not None
        )
        return self._supports_exposure_mode

    async def _async_retry_exposure_mode(self) -> bool:
        already = bool(getattr(self, "_supports_exposure_mode", False))
        had_management = self.supports_profile_management()
        had_schedule = self.supports_profile_schedule()
        answered = await self._async_probe_exposure_mode()
        return (
            (answered and not already)
            or (self.supports_profile_management() and not had_management)
            or (self.supports_profile_schedule() and not had_schedule)
        )

    async def _async_probe_exposure_compensation(self) -> bool:
        """Check this channel's current profile and its Compensation property."""
        try:
            mode_data = await self.client.async_get_video_in_mode()
            self._observe_profile_management(mode_data)
            self._observe_profile_schedule(mode_data)
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("exposure_compensation", probe_error)
            self._supports_exposure_compensation = False
            return False

        profile_index = active_profile_index(mode_data, self._channel)
        if profile_index is None:
            self._note_probe_answered("exposure_compensation")
            self._supports_exposure_compensation = False
            return False

        try:
            exposure_data = await self.client.async_get_exposure_anti_flicker_config()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("exposure_compensation", probe_error)
            self._supports_exposure_compensation = False
            return False

        self._note_probe_answered("exposure_compensation")
        self._supports_exposure_compensation = (
            exposure_compensation_value(exposure_data, self._channel, profile_index)
            is not None
        )
        return self._supports_exposure_compensation

    async def _async_retry_exposure_compensation(self) -> bool:
        already = self.supports_exposure_compensation()
        had_management = self.supports_profile_management()
        had_schedule = self.supports_profile_schedule()
        answered = await self._async_probe_exposure_compensation()
        return (
            (answered and not already)
            or (self.supports_profile_management() and not had_management)
            or (self.supports_profile_schedule() and not had_schedule)
        )

    async def _async_probe_audio_control(self, config_name: str) -> bool:
        """Find this channel's exact row for one audio control."""
        spec = AUDIO_CONTROLS[config_name]
        capability = spec[3]
        # AUDIO_CONTROLS supplies these retryable names dynamically; keep the
        # literals visible to the source-level probe-name guard:
        # _note_probe_refusal("audio_input_volume")
        # _note_probe_refusal("audio_output_volume")
        # _note_probe_refusal("audio_in_denoise")
        owners = getattr(self, "_audio_control_owners", None)
        if owners is None or "_audio_control_owners" not in self.__dict__:
            owners = self._audio_control_owners = {}
        try:
            table = await self.client.async_get_audio_config(config_name)
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal(capability, probe_error)
            owners[config_name] = None
            return False

        self._note_probe_answered(capability)
        owner = audio_row_owner(
            table,
            config_name,
            self._channel,
            recorder=self.is_recorder_host(),
        )
        owners[config_name] = owner
        _LOGGER.debug(
            "Channel %s audio control %s owner: %s",
            self._channel,
            config_name,
            owner,
        )
        return owner is not None

    async def _async_retry_audio_input_volume(self) -> bool:
        already = self.supports_audio_input_volume()
        return (
            await self._async_probe_audio_control("microphone_volume")
        ) and not already

    async def _async_retry_audio_output_volume(self) -> bool:
        already = self.supports_audio_output_volume()
        return (await self._async_probe_audio_control("speaker_volume")) and not already

    async def _async_retry_audio_in_denoise(self) -> bool:
        already = self.supports_audio_in_denoise()
        return (await self._async_probe_audio_control("noise_filter")) and not already

    async def _async_retry_video_color(self) -> bool:
        """Whether picture adjustments turned up that were missed at setup.

        VideoColor entities are gated on this, one per field, and the poll decides
        each cycle whether to read the table, so they work from the next poll
        rather than reading unknown until a reload.

        What the gate said is read first, because the probe is the thing that
        writes it: asking afterwards would compare the answer with itself.
        """
        already = bool(self._video_color_fields)
        return await self._async_probe_video_color() and not already

    async def _async_probe_video_image_control(self) -> bool:
        """Ask which image controls this channel reports, and from which table.

        `VideoImageControl` is asked first and, when it reports a field, is the
        only table read, so nothing changes for a camera. A doorbell answers it
        empty and keeps the same fields in `VideoInOptions`, which is asked
        second. An empty answer is what a device sends for a table it does not
        have, so the next table is tried on an empty answer as well as on a
        refusal.
        """
        answered = False
        refusal = None
        for table_name in VIDEO_IMAGE_CONTROL_TABLES:
            try:
                table = await self.client.async_get_video_image_control(table_name)
            except PROBE_FAILED as probe_error:
                refusal = probe_error
                continue
            answered = True
            fields = frozenset(
                field
                for field in VIDEO_IMAGE_CONTROL_FIELDS
                if table.get(f"table.{table_name}[{self.get_channel()}].{field}")
                is not None
            )
            if fields:
                self._note_probe_answered("video_image_control")
                self._video_image_control_table = table_name
                self._video_image_control_fields = fields
                return True
        self._video_image_control_table = VIDEO_IMAGE_CONTROL_TABLE
        self._video_image_control_fields = frozenset()
        if answered:
            self._note_probe_answered("video_image_control")
        else:
            self._note_probe_refusal("video_image_control", refusal)
        return False

    async def _async_retry_video_image_control(self) -> bool:
        """Whether image controls turned up after an unanswered probe."""
        already = bool(self._video_image_control_fields)
        return await self._async_probe_video_image_control() and not already

    async def _async_probe_video_in_day_night(self) -> bool:
        """Ask whether this channel keeps its Day/Night mode in VideoInDayNight.

        Judged on the row the write targets carrying a word this mapping
        understands, not on the request succeeding. Plenty of devices do not
        have the table at all -- a DHI-NVR5464-16P-EI answers 400, a VTO answers
        "Unknown error" and the DHI-VTO2311R-WP on #687 answers 400 -- and
        `async_get_config` turns every one of those into `{}`, which reads as no.
        Those devices keep the VideoInOptions behaviour unchanged.

        Only asked where the select exists at all, which is still gated on
        VideoInOptions.DayNightColor, so no entity appears or disappears here.

        **A transport failure must not cost the entry.** This is an optional
        table read, and `async_get_config` only swallows a `ClientResponseError`:
        a timeout or a dropped connection would come out of here and abort
        initialization, so a device that set up perfectly well yesterday would
        stop because a new optional read was slow (@rroller on #1201). It is
        contained, recorded, and asked again later by the retry table, and the
        channel keeps the VideoInOptions route until the question is answered.
        """
        try:
            table = await self.client.async_probe_video_in_day_night()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("video_in_day_night", probe_error)
            # Unchanged, not False: the existing read route is the one that
            # works today, and an unanswered probe is not evidence against it.
            return False
        self._note_probe_answered("video_in_day_night")
        self._reads_video_in_day_night = (
            day_night_mode_name(table, self._channel) is not None
        )
        _LOGGER.debug(
            "Channel %s reads its Day/Night mode from %s",
            self._channel,
            VIDEO_IN_DAY_NIGHT if self._reads_video_in_day_night else VIDEO_IN_OPTIONS,
        )
        return self._reads_video_in_day_night

    async def _async_fetch_video_in_day_night(self) -> dict | None:
        """Poll the Day/Night table, keeping the last answer on a refusal.

        The fan-out has no `return_exceptions`, so an unguarded read failing
        here would take the whole refresh with it and, on the first one,
        `setup_retry` with it.

        **The strict reader, deliberately.** `async_get_config` turns an HTTP
        400, 403 or 500 into `{}`, which never reaches the handler below, so
        this returned an empty table and the next data replacement dropped the
        row and left the select reading unknown on one bad poll (@rroller on
        #1201). `async_probe_video_in_day_night` lets the refusal raise, which
        is what makes carrying the previous answer possible, while a device
        that genuinely answers an empty table is still distinguishable from one
        that refused.
        """
        try:
            return await self.client.async_probe_video_in_day_night()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the Day/Night table for channel %s",
                self._channel,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith("table.VideoInDayNight[")
            }
            return carried or None

    async def _async_retry_video_in_day_night(self) -> bool:
        """Whether the Day/Night table turned up after an unanswered probe.

        A timeout at setup leaves the channel on VideoInOptions, which is the
        behaviour it had before this existed. Asking again once the device is
        idle is what stops a slow first read costing the correct source for
        the rest of the session.
        """
        already = self._reads_video_in_day_night
        return await self._async_probe_video_in_day_night() and not already

    async def _async_discover_day_night_source(self) -> None:
        """Ask which table the Day/Night select reads, where that select exists.

        One home for the gate, called by setup and by the Day/Night capability's
        own retry. The question is only meaningful where the select exists,
        which is gated on VideoInOptions.DayNightColor, and only the select
        platform reads the answer, so a device without either pays nothing.

        ⚠ The retry is why this has a name rather than living inline at its
        setup call site. The capability itself can arrive late: a VideoInOptions
        probe that times out leaves `_supports_day_night_color` False, this
        question is skipped, and when the retry turns the capability on it
        creates the select without ever asking which table to read. Nothing
        asked again either, because a question never asked is never recorded as
        unanswered, so the select reported Auto for the life of the entry
        (@rroller on #1201). Two call sites of one gate is how that happened,
        so there is now one.
        """
        if self._supports_day_night_color and self._wanted_by(SELECT):
            await self._async_probe_video_in_day_night()

    async def _async_probe_video_widget(self) -> bool:
        """Ask which overlay visibility switches this channel reports.

        Judged on this channel's own keys rather than on the request succeeding,
        the rule `video_widget_fields` applies: VideoWidget is host-wide and
        indexed by channel, so a 200 for the table says nothing about whether
        this channel is in it. An empty answer is the device saying it has none,
        which `_note_probe_answered` keeps from being asked again.

        Both the overlay visibility switches and the custom-title text field
        read this table, so setup asks this when either platform is enabled.
        """
        try:
            table = await self.client.async_get_video_widget()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("video_widget", probe_error)
            self._video_widget_fields = frozenset()
            return False
        self._note_probe_answered("video_widget")
        self._video_widget_fields = video_widget_fields(table, self._channel)
        _LOGGER.debug(
            "Channel %s reports VideoWidget fields %s",
            self._channel,
            sorted(self._video_widget_fields) or "none",
        )
        return bool(self._video_widget_fields)

    async def _async_retry_video_widget(self) -> bool:
        """Whether an overlay switch or a custom title turned up late.

        The poll decides each cycle whether to read the table, so the entities
        work from the next poll rather than reading unknown until a reload.
        """
        already = bool(self._video_widget_fields)
        return await self._async_probe_video_widget() and not already

    async def _async_probe_channel_title(self) -> bool:
        """Ask whether this channel has a ChannelTitle row, and remember it.

        The table is host-wide and indexed by channel, so this channel's own
        key is the capability. The read is strict for the same reason
        `_async_probe_video_in_options` is: `async_get_config` turns a 403 into
        `{}`, which would record a restricted account as a model without the
        table and leave the diagnostics dump with no refusal beside an empty
        title field.
        """
        try:
            table = await self.client.async_get_channel_title()
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("channel_title", probe_error)
            self._supports_channel_title = False
            return False
        self._note_probe_answered("channel_title")
        self._supports_channel_title = CHANNEL_TITLE_KEY.format(self._channel) in table
        _LOGGER.debug(
            "Channel %s supports a channel title=%s",
            self._channel,
            self._supports_channel_title,
        )
        return self._supports_channel_title

    async def _async_retry_channel_title(self) -> bool:
        """Whether a channel title turned up that was missed at setup.

        Only the text entity is gated on this, and the poll decides each cycle
        whether to read the table, so the field works from the next poll rather
        than reading unknown until a reload.
        """
        already = self._supports_channel_title
        return await self._async_probe_channel_title() and not already

    async def _async_probe_profile_mode(self) -> bool:
        """Ask whether this channel has selectable day/night/general profiles.

        One judgment for setup and for the later retry, and judged on the
        answer's content: `async_get_config_lighting` turns a 400 into {}, and
        a device without profiles answers

            Error: Error -1 getting param in name=Lighting[0][1]

        so more than one line back is the capability. Profile 2 is the one
        asked for because every device that has profiles has that one.

        This channel's row, not channel 0's. The name was hardcoded to
        `Lighting[0][2]`, so on a merged recorder every channel's answer came
        from camera 1's table. The consequence is the one `infrared_profile`
        and `read_profile_mode` each have a paragraph about: with this False
        the poll never reads VideoInMode, so `_profile_mode` stays "0", and a
        camera running Night has its lighting read from and written to the Day
        row, where the device accepts the write and renders from somewhere
        else.
        """
        try:
            conf = await self.client.async_get_config_lighting(self._channel, 2)
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("profile_mode", probe_error)
            _LOGGER.debug("Cam does not support profile mode. Will use mode 0")
            self._supports_profile_mode = False
            return False
        self._note_probe_answered("profile_mode")
        self._supports_profile_mode = len(conf) > 1
        _LOGGER.debug("Device supports profile mode=%s", self._supports_profile_mode)
        return self._supports_profile_mode

    async def _async_retry_profile_mode(self) -> bool:
        """Whether a profile mode turned up that was missed at setup.

        The profile sensor is the entity this gates, and the flag also decides
        whether the poll reads VideoInMode at all, so a channel that lost this
        probe was reading and writing its lighting against the wrong profile
        row as well as missing a sensor.
        """
        already = self._supports_profile_mode
        return await self._async_probe_profile_mode() and not already

    async def _async_retry_cloud_upgrade(self) -> bool:
        """Whether a cloud OTA record turned up that was missed at setup.

        The update entity is what this gates. The record is a local config
        table, so the retry costs one config read and asks no Dahua server.

        `_async_probe_cloud_upgrade` catches `Exception` rather than
        PROBE_FAILED, because the read can arrive over RPC2, so silence and a
        refusal both reach `_note_probe_refusal` and are told apart there by
        whether a status came with it.
        """
        already = self._supports_cloud_upgrade
        return await self._async_probe_cloud_upgrade() and not already

    async def _async_retry_unanswered_capabilities(self) -> None:
        """Ask again for a capability the device never answered.

        Not at setup. Each of these costs a full timeout when it fails, and the
        install that reported it was already waiting four minutes to start
        (#1043). By a later poll the setup storm is over and the same reads are
        fast: 0.06s measured on an idle recorder, against 20s of timeout.

        A capability that turns up here creates its entities straight away,
        through the signal at the end. Before that the answer was simply lost:
        the entity set was decided at setup and nothing ever asked again.

        Only the probes in RETRYABLE_CAPABILITIES. Every capability deserves
        this eventually, and wiring them one at a time with a test each is how
        it stays reviewable.
        """
        pending = self.probes_that_did_not_answer() & set(RETRYABLE_CAPABILITIES)
        if not pending:
            return

        attempts = getattr(self, "_capability_retries", None)
        if attempts is None:
            attempts = self._capability_retries = {}
        in_flight = getattr(self, "_capability_probes_in_flight", None)
        if in_flight is None:
            in_flight = self._capability_probes_in_flight = set()

        # Whether anything was worth waiting for when this pass began, read
        # before the first attempt is charged. The comparison with the same
        # question afterwards is what tells the leftover-rows card that the
        # waiting is over; see the notify at the end.
        was_waiting = bool(self.probes_that_may_still_answer())

        discovered = False
        # Named here rather than counted afterwards, so the line below reports
        # the questions this poll gave up on and not every question that was
        # ever given up on.
        given_up = []
        for name in sorted(pending):
            spent = attempts.get(name, 0)
            if spent >= MAX_CAPABILITY_RETRIES:
                continue
            spent = attempts[name] = spent + 1
            # ⚠ The attempt is charged before the await, so on the last one
            # the budget reads as spent while the request is still in the air.
            # `probes_that_may_still_answer` consults this set so that the
            # name keeps holding the gate until the reply lands (@rroller on
            # #1125). `finally`, not the success path: a probe raising
            # something outside PROBE_FAILED must not leave its name pending
            # for the life of the entry, which is the very fault this change
            # exists to remove.
            in_flight.add(name)
            try:
                answered = await RETRYABLE_CAPABILITIES[name](self)
            except PROBE_FAILED:
                # Still silent. The attempt is spent and the refusal it
                # recorded stands; nothing here may fail the poll.
                answered = False
            finally:
                in_flight.discard(name)

            _LOGGER.debug(
                "Channel %s asked %s again about %s (attempt %s of %s): %s",
                self._channel,
                self._address,
                name,
                spent,
                MAX_CAPABILITY_RETRIES,
                "answered" if answered else "still nothing",
            )

            if answered:
                discovered = True
            elif (
                spent >= MAX_CAPABILITY_RETRIES
                and name in self.probes_that_did_not_answer()
            ):
                # The budget is spent and the device still has not said
                # anything either way. Distinct from a probe that answered no,
                # which leaves `pending` and is not a loss.
                given_up.append(name)

        if given_up:
            # The one line a user who is not running debug gets. Without it
            # the mechanism is silent in exactly the case it was built for:
            # the entities never appear, nothing is logged, and there is no
            # way to tell "asked and got nothing" from "never asked" (#1057).
            _LOGGER.info(
                "Channel %s of %s did not answer about %s in %s attempts, so the "
                "entities those gate are not being created. Reloading the entry "
                "asks again",
                self._channel,
                self._address,
                ", ".join(given_up),
                MAX_CAPABILITY_RETRIES,
            )

        if discovered:
            _LOGGER.info(
                "%s answered a capability question it had not answered before, so "
                "the entities it gates are being created now",
                self._address,
            )
            async_notify_capability_discovered(
                self.hass, self.config_entry.entry_id, self.get_serial_number()
            )

        if was_waiting and not self.probes_that_may_still_answer():
            # ⭐ @rroller on #1125: nothing was watching for this. The
            # leftover-rows card is offered once, in `async_setup_entry`,
            # when a retryable probe still has its whole budget and so
            # rightly suppresses it. By the time the budget is spent there is
            # no second call and no listener, so the card stays absent for
            # ever -- which is #1114 again, reached by a different road.
            #
            # Fired on the transition only, not every poll: a registry scan
            # per channel per poll is not free on a nineteen channel recorder.
            # If a probe ANSWERED just now, the entities it gates are being
            # built by a task this signal does not wait for, so the offer that
            # follows finds the rebuild outstanding and declines; `late.py`
            # fires the same signal again when the rebuild is done.
            self._notify_late_work_settled()

    def _notify_late_work_settled(self) -> None:
        """Say the waiting is over, unless there is nobody to say it to.

        ⚠ Tolerated rather than demanded, which is the rule every new
        requirement on a coordinator has had to learn here. A dozen tests
        build one with `object.__new__` and give it only the attributes the
        behaviour under test reads, and several drive the whole retry loop
        with `hass` left as None. A hint for a tidy-up card must not be the
        thing that turns those into errors.
        """
        hass = getattr(self, "hass", None)
        entry = getattr(self, "config_entry", None)
        if hass is None or entry is None:
            return
        try:
            async_notify_late_work_settled(hass, entry.entry_id)
        except Exception:  # pylint: disable=broad-except
            # Same reasoning as the wrapped offer in `async_setup_entry`, and
            # the same words: a tidy-up card must never be what stops a camera
            # working. This runs inside the poll, where a raise is an
            # UpdateFailed and every entity on the channel goes unavailable,
            # to deliver a hint that the leftover-rows scan might find
            # something. Debug, not exception: the real path is covered by a
            # test against a real `hass` and a real issue registry, so what
            # reaches here is a stand-in that cannot take a dispatcher send.
            _LOGGER.debug(
                "Channel %s of %s could not announce that its capability "
                "questions had settled",
                self._channel,
                self._address,
                exc_info=True,
            )

    def _auth_refused(self, exception) -> Exception:
        """What to raise when the device refuses these credentials.

        Below the budget this is an ordinary failed poll, because one 401 is
        not proof of a wrong password (#714).

        At the budget it is ConfigEntryAuthFailed, rather than calling
        async_start_reauth by hand and raising UpdateFailed. Home Assistant
        does two things for that exception and only the first was happening:
        it opens the reauth flow, and it stops scheduling refreshes --

            if not auth_failed and self._listeners and not self.hass.is_stopping:
                self._schedule_refresh()

        Stopping the polls is the part that matters. A Dahua box locks the
        source IP for thirty minutes after repeated failed logins, so an entry
        that keeps polling keeps renewing the lock, and the correct password
        typed into the reauth dialog is refused along with everything else.
        That is the loop in #729: reauth asked for, reauth impossible.
        """
        # Per entry, so a recorder's channels refusing in the same instant count
        # once rather than once each.
        refusals = async_record_host_auth_refusal(
            self._address, self.config_entry.entry_id
        )
        if refusals < MAX_AUTH_REFUSALS:
            _LOGGER.debug(
                "Authentication refused by %s (%d of %d). Not treating it as a wrong password yet",
                self._address,
                refusals,
                MAX_AUTH_REFUSALS,
            )
            self._back_off_poll_interval(
                async_record_host_failure(
                    self.hass, self._address, self.config_entry.entry_id
                )
            )
            return UpdateFailed("Authentication refused by " + self._address)
        _LOGGER.warning(
            "%s has refused these credentials %d times, so Home Assistant will stop trying them and ask for new ones. Repeated failed logins can lock a Dahua device out for around thirty minutes, so polling stops until the credentials are re-entered",
            self._address,
            refusals,
        )
        return ConfigEntryAuthFailed("Authentication failed for " + self._address)

    async def _async_update_data(self):
        """Reload the camera information"""
        data = {}

        # Whether the one-time block is about to run, read before it does. The
        # device class retry below needs it: that block and the poll are one
        # call, so a probe that has just timed out would otherwise be asked
        # again a few milliseconds later, in the same refresh.
        first_refresh = not self.initialized

        # Do the one time initialization (do this when Home Assistant starts)
        if not self.initialized:
            try:
                # Find the max number of streams. 1 main stream + n number of sub-streams
                self._max_streams = await self.client.get_max_extra_streams() + 1
                _LOGGER.debug("Using max streams %s", self._max_streams)

                machine_name = await self.client.async_get_machine_name()
                sys_info = await self.client.async_get_system_info()
                version = await self.client.get_software_version()
                data.update(machine_name)
                data.update(sys_info)
                data.update(version)

                device_type = data.get("deviceType", None)
                # Kept so the chain below can fall back to it: it is generic,
                # but it beats the None a failed lookup would otherwise leave.
                reported_type = device_type
                # Lorex NVRs return deviceType=31, but the model is in the updateSerial
                # /cgi-bin/magicBox.cgi?action=getSystemInfo"
                # deviceType=31
                # processor=ST7108
                # serialNumber=ND0219110NNNNN
                # updateSerial=DHI-NVR4108HS-8P-4KS2
                if device_type in ["IP Camera", "31"] or device_type is None:
                    # Some firmwares put the device type in the "updateSerial" field. Weird.
                    device_type = data.get("updateSerial", None)
                    if device_type is None:
                        # If it's still none, then call the device type API
                        dt = await self.client.get_device_type()
                        device_type = dt.get("type")
                device_type = model_name(device_type, reported_type)
                data["model"] = device_type
                self.model = device_type
                self.machine_name = data.get("table.General.MachineName")
                self._serial_number = data.get("serialNumber")
                self._firmware_version = data.get("version") or ""

                # Ask the device what it is, before anything asks the model name.
                # Cached here rather than read from is_doorbell(), which is called
                # on every poll and from ten other places.
                try:
                    self._device_class = await self.client.async_get_device_class()
                    self._device_class_unanswered = False
                except PROBE_FAILED as probe_error:
                    self._note_probe_refusal("device_class", probe_error)
                    self._device_class = ""
                    # A status is the device answering: it does not serve
                    # getDeviceClass, which is a fact about the firmware and
                    # settled. No status is a device that did not answer, which
                    # says nothing about what it is -- and this block runs once,
                    # so a single timeout at startup used to decide the question
                    # for the life of the entry.
                    #
                    # It is not a small question. is_recorder_host() reads this,
                    # and through it a recorder whose model string does not say
                    # NVR -- a Lorex N843A8, most OEM rebrands -- reverts to
                    # being treated as a camera: IVS read from VideoAnalyseRule
                    # instead of RemoteVideoAnalyseRule, deterrence routed down
                    # the camera path, and uses_recorder_deterrence() flipped.
                    # The same #724 shape as the channel-numbering probe, where
                    # a timeout read as a definite no renumbered a working
                    # channel.
                    self._device_class_unanswered = (
                        getattr(probe_error, "status", None) is None
                    )
                _LOGGER.debug(
                    "Device reports class=%s", self._device_class or "<no answer>"
                )

                # A recorder has disks worth a health sensor; nothing else does.
                # Read them once here so the disk sensors can be enumerated, then
                # refresh slowly in the poll below (#745). Called unconditionally
                # because the recorder gate is inside it now, so the retry below
                # applies the same one.
                await self._async_refresh_storage()
                if self.is_recorder_host():
                    await self._async_refresh_remote_devices()

                # Outside that block, because the probe applies the same gate
                # itself and the retry has to apply it too. @rroller's third
                # finding on #1201: a gate the retry does not share is a
                # capability the retry cannot find.
                await self._async_probe_alarm_inputs()

                # The processor and memory describe the box, not the
                # channel. Every channel probes and polls for them, and the
                # client shares the answer per device for a few seconds, so a
                # twelve channel recorder still makes one request. Only one
                # channel gets the sensors -- sensor.py decides which.
                await self._async_probe_system_load()

                # Which codec each stream carries, and whether it has audio.
                # Read once: it only changes when somebody changes it on the
                # device, and the camera entities and the repair card below
                # both want it.
                await self._async_read_stream_codecs()

                # Some Dahua firmwares index channels from 0, others from 1. The
                # default is to auto-detect: if a snapshot at index 0 succeeds,
                # treat this camera as 0-indexed and reset channel_number
                # accordingly. Users on cameras where this heuristic gets it
                # wrong (HTTP snapshot at 0 succeeds but RTSP only streams on
                # channel=1) can disable it via the integration options.
                #
                # Only asked when the option is on, because the option is its
                # only reader. The still is numbered by
                # CONF_SNAPSHOT_CHANNEL_FROM_ZERO instead and deliberately not
                # by this answer: a snapshot succeeding on channel 0 cannot tell
                # genuine zero-based numbering from channel 0 aliasing channel 1
                # (#1151, and see get_snapshot_channel).
                auto_detect = self.channel_option(CONF_AUTO_DETECT_CHANNEL, True)
                zero_indexed = None
                if auto_detect:
                    # Asked once for the device and shared, and a device that does
                    # not answer leaves this alone rather than renumbering the
                    # channel behind the user's back (#724).
                    zero_indexed = await async_device_is_zero_indexed(
                        self.client, self.client.device_key
                    )
                    # A doorbell is excluded because channel 0 does not exist on a VTO.
                    if zero_indexed and not self.is_doorbell():
                        self._channel_number = self._channel
                # Both numbers, because they can differ and "the thumbnail is
                # a different camera from the live view" is unreadable with
                # only one of them in the log (#1151).
                _LOGGER.debug(
                    "Using channel number %s for the stream and %s for the still"
                    " (auto_detect=%s, device numbers from zero=%s)",
                    self._channel_number,
                    self.get_snapshot_channel(),
                    auto_detect,
                    zero_indexed,
                )

                await self._async_probe_direct_deterrence()
                # The same probe a later poll re-asks when this one goes
                # unanswered, so setup and the retry cannot come to disagree
                # about what the device said (#1057). Gated on the rule the poll
                # uses, because the poll is the only reader of the answer: a
                # recorder without the deterrence opt-in has nothing that reads
                # it, and one that never answers costs a full timeout per setup.
                if self.reads_coaxial_status() and not self.uses_rpc2_deterrence():
                    await self._async_probe_coaxial_control()
                _LOGGER.debug(
                    "Device supports Coaxial Control=%s",
                    (
                        "not asked"
                        if self._supports_coaxial_control is None
                        else self._supports_coaxial_control
                    ),
                )

                # The three the switch platform waits on. Each is the same probe
                # a later poll re-asks when this one goes unanswered, so setup
                # and the retry cannot come to disagree about what the device
                # said (#1057).
                await self._async_probe_alarm_output()
                # Only the camera platform reads it, and only a directly
                # connected camera is asked; see the probe.
                if self._wanted_by(CAMERA):
                    await self._async_probe_audio_output()
                await self._async_probe_disarming_linkage()
                await self._async_probe_event_notifications()
                # Host wide rather than per channel, and only the switch
                # platform reads it, so a device whose switches are turned
                # off is never asked.
                if self._wanted_by(SWITCH):
                    await self._async_probe_cloud_connection()
                    await self._async_probe_h265_auto_switch()
                    # Per channel, unlike the lines above: the tour belongs to
                    # the channel whose row carries Enable.
                    await self._async_probe_intelli_tour()

                if self._wanted_by(UPDATE):
                    await self._async_probe_cloud_upgrade()
                    _LOGGER.debug(
                        "Device supports cloud upgrade=%s",
                        self._supports_cloud_upgrade,
                    )

                # PTZ position readback. The SDT4E425 PTZ sensor is controllable,
                # but firmware V3.200.0000027.6.R returns HTTP 400 for CGI getStatus.
                # Do not conflate PTZ/preset control with CGI position readback.
                if is_sdt4e425(self.model):
                    self._supports_ptz_position = False
                else:
                    try:
                        await self.client.async_get_ptz_position()
                        self._supports_ptz_position = True
                    except PROBE_FAILED as probe_error:
                        self._note_probe_refusal("ptz_position", probe_error)
                        self._supports_ptz_position = False
                _LOGGER.debug(
                    "Device supports PTZ position=%s", self._supports_ptz_position
                )

                # Smart motion detection is enabled/disabled/fetched differently on Dahua devices compared to Amcrest
                # The following lines are for Dahua devices
                smart_motion_rows = None
                await self._async_probe_smart_motion_detect()
                if self._supports_smart_motion_detection:
                    smart_motion_rows = smart_motion_row_indices(self.data)
                _LOGGER.debug(
                    "Device supports smart motion detection=%s",
                    self._supports_smart_motion_detection,
                )

                try:
                    remote_ivs = self.is_nvr_channel()
                    ivs_table = (
                        await self.client.async_get_remote_ivs_rules(self._channel)
                        if remote_ivs
                        else await self.client.async_get_ivs_rules()
                    )
                    name = (
                        "RemoteVideoAnalyseRule" if remote_ivs else "VideoAnalyseRule"
                    )
                    self._ivs_rules = ivs_rules_for_channel(
                        ivs_table, self._channel, name
                    )
                    self._ivs_discovery_diagnostics = ivs_discovery_diagnostics(
                        ivs_table, self._channel, name
                    )
                    _LOGGER.debug("IVS discovery: %s", self._ivs_discovery_diagnostics)
                    if remote_ivs:
                        for rule in self._ivs_rules:
                            rule["remote"] = True
                    data.update(ivs_table)
                except PROBE_FAILED + (ConnectionError, ValueError) as err:
                    self._ivs_rules = []
                    self._ivs_discovery_diagnostics = {
                        "channel": self._channel,
                        "source": (
                            "RemoteVideoAnalyseRule"
                            if remote_ivs
                            else "VideoAnalyseRule"
                        ),
                        "discovered_count": 0,
                        "read_error": type(err).__name__,
                    }
                _LOGGER.debug("Device IVS rules=%s", self._ivs_rules)

                # Day/Night mode. The same probe a later poll re-asks when this
                # one goes unanswered, so setup and the retry cannot come to
                # disagree about how the answer is read (#1057).
                await self._async_probe_day_night_color()
                _LOGGER.debug(
                    "Device supports day/night mode=%s", self._supports_day_night_color
                )

                # The picture controls, probed rather than read blind on
                # every poll. #1006 is a camera account in the device's `user`
                # group, which answers 403 to this table: the read sat in the
                # poll's gather with no capability check and no handler, so one
                # refusal failed the whole refresh, and on the first one that is
                # ConfigEntryNotReady -- every entity of a working camera
                # unavailable for controls it was never going to serve.
                #
                # Judged on this channel's own row, not on the request
                # succeeding; see video_color_fields. A device that names none
                # gets no VideoColor entities, which is the rule the profile sensor
                # established (#641): an entity that can only read unknown is
                # worse than no entity.
                #
                # Costs a recorder one request rather than one per channel. The
                # URL carries no channel, so the shared read cache answers it
                # once for every channel setting up and holds it for
                # CONFIG_CACHE_TTL_SECONDS.
                # Inside the gate: a device whose number and select platforms
                # are switched off is never asked. The probe itself is shared
                # with the retry a later poll makes (#1057).
                if self._wanted_by(NUMBER, SELECT):
                    await self._async_probe_video_color()

                if self._wanted_by(SWITCH, SELECT):
                    await self._async_probe_video_image_control()

                if self._wanted_by(SELECT):
                    await self._async_probe_exposure_anti_flicker()
                    await self._async_probe_exposure_mode()
                if self._wanted_by(NUMBER):
                    await self._async_probe_exposure_compensation()
                if self._wanted_by(TIME) and not self._wanted_by(SELECT, NUMBER):
                    await self._async_probe_profile_schedule()

                # Each setting has its own table, owner, retry, and platform
                # gate. An answer for one never implies another is available.
                if self._wanted_by(NUMBER):
                    await self._async_probe_audio_control("microphone_volume")
                    await self._async_probe_audio_control("speaker_volume")
                if self._wanted_by(SWITCH):
                    await self._async_probe_audio_control("noise_filter")
                # Which table the Day/Night select should read back.
                await self._async_discover_day_night_source()

                # The overlay visibility switches and the custom-title text
                # field. Both read VideoWidget, so one probe serves them; a
                # device with neither platform on is never asked. The probe is
                # shared with the retry a later poll makes when this one goes
                # unanswered (#1057).
                if self._wanted_by(SWITCH, TEXT):
                    await self._async_probe_video_widget()

                # The channel-title text field. Only the text platform reads
                # ChannelTitle, so a device with text off is never asked.
                if self._wanted_by(TEXT):
                    await self._async_probe_channel_title()

                # Which camera is actually on this channel. Every channel of a
                # recorder reports the recorder's model, so a doorbell behind an
                # NVR is invisible as one and every model-string capability
                # check sees the wrong device. Read once at setup: RemoteDevice
                # is large and never changes between reboots, and the shared read
                # cache answers it once for all of a recorder's channels.
                try:
                    remote = await self.client.async_get_config("RemoteDevice")
                    self._channel_model = remote_device_model(remote, self._channel)
                    self._channel_protocol = remote_device_protocol(
                        remote, self._channel
                    )
                    if is_onvif_channel(remote, self._channel):
                        # Say it once, plainly, instead of leaving a camera
                        # entity that answers 400 for the life of the entry.
                        _LOGGER.warning(
                            "Channel %s of %s is attached to the recorder over ONVIF, "
                            "not Dahua's own protocol. A recorder does not serve such a "
                            "channel on its Dahua paths -- measured on a "
                            "DHI-NVR5464-16P-EI, snapshot.cgi answers 400 for the ONVIF "
                            "channel while every Dahua-protocol channel on the same "
                            "recorder returns an image -- so video for this camera will "
                            "not work here whatever channel number is used. Home "
                            "Assistant's own ONVIF integration, pointed at the recorder "
                            "rather than at the camera, does serve it (#646).",
                            self._channel,
                            self._address,
                        )
                except PROBE_FAILED as probe_error:
                    self._note_probe_refusal("channel_model", probe_error)
                    self._channel_model = None
                if self._channel_model:
                    _LOGGER.debug(
                        "Channel %s carries a %s; the device itself reports %s",
                        self._channel,
                        self._channel_model,
                        self.model,
                    )
                if self._supports_smart_motion_detection:
                    # Which rows the device reports is the whole capability
                    # decision for this channel (#635), and nothing logged it.
                    # #669 spent two rounds of guessing for want of this line,
                    # because a response body is never logged at debug.
                    _LOGGER.debug(
                        "SmartMotionDetect rows reported: %s; this channel is %s, so its "
                        "switch is %s",
                        smart_motion_rows if smart_motion_rows else "none",
                        self._channel,
                        (
                            "created"
                            if self._channel in (smart_motion_rows or ())
                            else "not created"
                        ),
                    )

                is_doorbell = self.is_doorbell()
                _LOGGER.debug("Device is a doorbell=%s", is_doorbell)

                is_flood_light = self.is_flood_light()
                _LOGGER.debug("Device is a floodlight=%s", is_flood_light)

                self._supports_floodlightmode = self.supports_floodlightmode()

                self._supports_lighting = await self.async_detect_lighting_support()

                # Checking lighting_v2 support
                lighting_v2_probe = None
                try:
                    lighting_v2_probe = await self.client.async_get_lighting_v2()
                    self._supports_lighting_v2 = True
                except PROBE_FAILED as probe_error:
                    self._note_probe_refusal("lighting_v2", probe_error)
                    self._supports_lighting_v2 = False
                if isinstance(lighting_v2_probe, dict):
                    self._note_lighting_v2_table(lighting_v2_probe)
                _LOGGER.debug(
                    "Device supports Lighting_V2=%s", self._supports_lighting_v2
                )
                _LOGGER.debug(
                    "Device supports infrared lighting=%s",
                    self.supports_infrared_light(),
                )

                # IPC-Color4M-TZ accepts ordinary Lighting_V2 writes but its
                # physical white emitter also requires LightingScheme. Probe
                # that second capability before exposing the entity.
                if self.model.upper().startswith("IPC-COLOR4M-TZ"):
                    try:
                        scheme = await self.client.async_get_lighting_scheme()
                        self._supports_lighting_scheme_illuminator = any(
                            key.endswith(".LightingMode") for key in scheme
                        )
                    except (
                        ClientError,
                        TimeoutError,
                        ConnectionError,
                        ValueError,
                        KeyError,
                        TypeError,
                    ):
                        self._supports_lighting_scheme_illuminator = False
                    _LOGGER.debug(
                        "Device supports LightingScheme illuminator=%s",
                        self._supports_lighting_scheme_illuminator,
                    )

                # Cameras whose LightingScheme answers per channel -- a recorder
                # channel such as a VSIPP on an NVR -- need the same two-table
                # white-light contract but in the channel-scoped shape the
                # whole-table path above cannot consume. Probed by capability,
                # not model name (#959), and kept a separate flag so routing
                # never sends these to the whole-table method. Named rather
                # than inline because the retry has to ask it too.
                await self._async_discover_illuminator_route()

                # The selector writes only LightingScheme. Its scenes need not
                # match the Lighting_V2 profile count required by the two-table
                # white-light override (#1204: nine scenes, three profiles).
                if self._wanted_by(SELECT):
                    await self._async_probe_lighting_schemes()
                    # A doorbell's chime (#1258). The probe asks only a
                    # doorbell, so a camera or a recorder costs nothing.
                    await self._async_probe_doorbell_chime()

                # Checking privacy mode (LeLensMask) support. This is RPC2 only and many models lack it.
                # Deliberately broader than PROBE_FAILED: a camera without LeLensMask answers with an
                # RPC2 result=false, which surfaces as ConnectionError, and a malformed table raises
                # ValueError. Neither is a ClientError, so narrowing this would fail the whole entry.
                try:
                    await self.client.async_get_privacy_mode()
                    self._supports_privacy_mode = True
                except Exception as exception:
                    self._supports_privacy_mode = False
                    _LOGGER.debug("Privacy mode not available", exc_info=exception)
                _LOGGER.debug(
                    "Device supports privacy mode=%s", self._supports_privacy_mode
                )

                # An indoor monitor's call settings (#949, #998). Only asked
                # of a device that says it is a monitor, so nothing else pays
                # a request for it, and judged on the keys that came back
                # rather than on whether the read raised: a device without the
                # table answers empty. Both of those gates are inside the
                # probe, because the retry has to apply the same ones.
                await self._async_probe_vth_phone_settings()

                if not is_doorbell:
                    # Start the event listeners for IP cameras
                    await self.async_start_event_listener()

                    await self._async_probe_profile_mode()
                else:
                    # Start the event listeners for doorbells (VTO)
                    await self.async_start_vto_event_listener()

                # Discover the actual audio fields once, before platforms create
                # entities. The same host-wide Encode answer is cached for other
                # recorder channels.
                await self._async_probe_encode_audio()
                data.update(self._encode_audio_last_values)

                self.initialized = True
            except ClientResponseError as exception:
                if exception.status == 401:
                    raise self._auth_refused(exception) from exception
                # Described rather than interpolated. A bare TimeoutError has
                # an empty str(), so this line read "Failed to initialize device
                # at 10.0.0.5:" with nothing after the colon, on the one failure
                # it is most often reporting (#1055). The reporter had to be
                # asked what the exception was, and could not tell us, because
                # the line had already thrown it away.
                _LOGGER.warning(
                    "Failed to initialize device at %s: %s",
                    self._address,
                    _describe_client_error(exception),
                )
                self._back_off_poll_interval(
                    async_record_host_failure(
                        self.hass, self._address, self.config_entry.entry_id
                    )
                )
                raise UpdateFailed(
                    "Dahua device at " + self._address + " isn't fully initialized yet"
                )
            except Exception as exception:
                # Described rather than interpolated. A bare TimeoutError has
                # an empty str(), so this line read "Failed to initialize device
                # at 10.0.0.5:" with nothing after the colon, on the one failure
                # it is most often reporting (#1055). The reporter had to be
                # asked what the exception was, and could not tell us, because
                # the line had already thrown it away.
                _LOGGER.warning(
                    "Failed to initialize device at %s: %s",
                    self._address,
                    _describe_client_error(exception),
                )
                self._back_off_poll_interval(
                    async_record_host_failure(
                        self.hass, self._address, self.config_entry.entry_id
                    )
                )
                raise UpdateFailed(
                    "Dahua device at " + self._address + " isn't fully initialized yet"
                )

        # This is the event loop code that's called every n seconds
        try:
            # Ask again for an identity the device never answered. Only while it
            # has not answered, so a device that serves getDeviceClass and one
            # that refuses it both pay nothing -- and not on the refresh whose
            # own probe just timed out, which would be two calls a moment apart
            # to a device that is evidently busy.
            if self._device_class_unanswered and not first_refresh:
                await self._async_retry_device_class()

            # The same rule as the device class above: never on the refresh
            # that ran the probes, or a question that has just timed out is
            # asked again milliseconds later, inside the storm that lost it.
            if not first_refresh:
                await self._async_retry_unanswered_capabilities()

            # A recorder's disks, refreshed at most hourly because each read is a
            # login the device logs. Gated on disks having been found at setup, so
            # anything that is not a recorder never pays for it (#745).
            if self._storage_disks and time.time() - self._storage_last_refresh >= 3600:
                await self._async_refresh_storage()

            # Whether this device detects motion it never pushes (#728). Rate
            # limited and bounded inside the stream, and in the ordinary case
            # it makes no request at all: one pushed VideoMotion settles the
            # question for the life of the host.
            await self._async_check_video_motion_is_pushed()

            # We need the profile mode (0=day, 1=night, 2=scene)
            if (
                (self._supports_profile_mode and not self.is_doorbell())
                or (
                    self._lighting_v2_has_other_profiles()
                    and not self.is_doorbell()
                    and self._declared_infrared_emitter() is True
                    and self.supports_infrared_light()
                    and self._wanted_by(LIGHT, SELECT)
                )
                or (self.supports_profile_management() and self._wanted_by(SELECT))
                or (self.supports_profile_schedule() and self._wanted_by(TIME))
                or (self.supports_video_color("Style") and self._wanted_by(SELECT))
                or (self.supports_exposure_anti_flicker() and self._wanted_by(SELECT))
                or (self._supports_exposure_mode and self._wanted_by(SELECT))
                or (self.supports_exposure_compensation() and self._wanted_by(NUMBER))
            ):
                try:
                    mode_data = await self.client.async_get_video_in_mode()
                    data.update(mode_data)
                    if not video_in_mode_channel_is_rejected(
                        mode_data,
                        self._channel,
                    ):
                        self._profile_mode = self.read_profile_mode(mode_data)
                        self._profile_switches_by_itself = profile_switches_by_itself(
                            mode_data, self._channel
                        )
                    profile_capability_changed = self._observe_profile_management(
                        mode_data
                    )
                    schedule_capability_changed = self._observe_profile_schedule(
                        mode_data
                    )
                    if profile_capability_changed or schedule_capability_changed:
                        async_notify_capability_discovered(
                            self.hass,
                            self.config_entry.entry_id,
                            self.get_serial_number(),
                        )
                except Exception as exception:
                    # I believe this API is missing on some cameras so we'll just ignore it and move on
                    _LOGGER.debug("Could not get profile mode", exc_info=exception)
                    if (
                        (self.supports_video_color("Style") and self._wanted_by(SELECT))
                        or self.supports_exposure_anti_flicker()
                        or self._supports_exposure_mode
                        or (
                            self.supports_exposure_compensation()
                            and self._wanted_by(NUMBER)
                        )
                    ):
                        previous_mode = getattr(self, "data", None) or {}
                        # Hold the last displayed state for this failed poll.
                        # Writes resolve the profile from a fresh read.
                        for field in ("Config[0]", "ConfigEx"):
                            key = f"table.VideoInMode[{self._channel}].{field}"
                            if key in previous_mode:
                                data[key] = previous_mode[key]

            # The profile mode above has to be read first because the lighting
            # call below needs it. The PTZ position does not, so it joins the
            # fan-out rather than costing an extra round trip ahead of it.
            ptz_position_reads = self._ptz_position_reads

            async def _ptz_position():
                try:
                    return await self.client.async_get_ptz_position()
                except Exception as exception:
                    # I believe this API is missing on some cameras so we'll just ignore it and move on
                    _LOGGER.debug("Could not get preset position", exc_info=exception)
                    # The preset select reads this key. Carrying the last value
                    # stops a refusal from resetting the select to "0".
                    previous = (getattr(self, "data", None) or {}).get(
                        "status.PresetID"
                    )
                    if previous is None:
                        return None
                    return {"status.PresetID": previous}

            # Figure out which APIs we need to call and then fan out and gather the results
            # Motion detection state is read by the camera entity as well as
            # the switch, so it survives either one being enabled.
            coros = []
            if self.supports_lighting_schemes() and self._wanted_by(SELECT):
                coros.append(
                    asyncio.ensure_future(self._async_fetch_channel_lighting_scheme())
                )
            # Only poll Encode where the initialization probe found audio fields.
            if self._encode_audio_keys and self._wanted_by(SWITCH, SELECT):
                coros.append(asyncio.ensure_future(self._async_get_encode_config()))
            # Not asked of a monitor with no camera. This is the one member of
            # the fan-out gated on a platform alone rather than on a capability,
            # and a VTH5221D refuses `MotionDetect` outright, so it was a round
            # trip per poll that could only ever come back empty.
            #
            # Not the crash fix. What made a refusal here fatal was that it
            # arrived as `Rpc2MethodRefused` rather than as the 404 an absent
            # CGI table gives, so it escaped the gather, which has no
            # `return_exceptions`; that is fixed in `_request_over_dhip` where
            # every caller benefits. This is only about not asking a device
            # with no camera whether its motion detection is on.
            # `is_indoor_monitor_without_video` is the same answer #958 used to
            # take the camera entities away from such a device.
            if self._wanted_by(CAMERA, SWITCH, NUMBER) and not (
                self.is_indoor_monitor_without_video()
            ):
                coros.append(
                    asyncio.ensure_future(
                        self.client.async_get_config_motion_detection()
                    )
                )
            # Read each cycle only while a select is present. It is a getConfig,
            # so the shared config cache serves most cycles without a request;
            # the wrapper keeps a refusal from failing the whole refresh, the
            # same reason its two siblings below are wrapped.
            if (
                self.supports_day_night_color() or self.supports_image_options()
            ) and self._wanted_by(SELECT):
                coros.append(
                    asyncio.ensure_future(self._async_fetch_video_in_options())
                )
            if self._reads_ptz_position():
                coros.append(asyncio.ensure_future(_ptz_position()))
            if (
                self.supports_infrared_light() and self._wanted_by(LIGHT)
            ) or self._infrared_mode_select_reads_lighting():
                coros.append(
                    asyncio.ensure_future(
                        self.client.async_get_config_lighting(
                            self._channel, self._profile_mode
                        )
                    )
                )
            if self._supports_disarming_linkage and self._wanted_by(SWITCH):
                coros.append(
                    asyncio.ensure_future(self.client.async_get_disarming_linkage())
                )
            if self._supports_event_notifications and self._wanted_by(SWITCH):
                coros.append(
                    asyncio.ensure_future(self.client.async_get_event_notifications())
                )
            if self._supports_cloud_connection and self._wanted_by(SWITCH):
                coros.append(
                    asyncio.ensure_future(self._async_fetch_cloud_connection())
                )
            if self._supports_h265_auto_switch and self._wanted_by(SWITCH):
                coros.append(
                    asyncio.ensure_future(self._async_fetch_h265_auto_switch())
                )
            if self._supports_doorbell_chime and self._wanted_by(SELECT):
                coros.append(asyncio.ensure_future(self._async_fetch_doorbell_chime()))
            if self._supports_intelli_tour and self._wanted_by(SWITCH):
                coros.append(asyncio.ensure_future(self._async_fetch_intelli_tour()))
            if self.supports_alarm_output() and self._wanted_by(SWITCH):
                coros.append(
                    asyncio.ensure_future(
                        self.client.async_get_alarm_output_state(
                            self._alarm_output_slots
                        )
                    )
                )
            # The siren switch and the security light both read this one, over
            # RPC2 on a direct camera and over CGI otherwise. Both go through
            # _async_coaxial_status, because a device that refuses this must not
            # take the whole entry offline, and the RPC2 branch used to call the
            # client directly and did exactly that (#848).
            #
            # The two conditions stay as they were: reads_coaxial_status explains
            # why the RPC2 branch keeps its own.
            if self.uses_rpc2_deterrence() and self._wanted_by(LIGHT, SWITCH):
                coros.append(
                    asyncio.ensure_future(
                        self._async_coaxial_status(
                            self.get_rpc2_coaxial_status_channel()
                        )
                    )
                )
            elif self._supports_coaxial_control and self.reads_coaxial_status():
                coaxial_channel = self.get_coaxial_status_channel()
                coros.append(
                    asyncio.ensure_future(self._async_coaxial_status(coaxial_channel))
                )
            if getattr(self, "_ivs_rules", []) and self._wanted_by(SWITCH):
                coros.append(asyncio.ensure_future(self._async_fetch_ivs_rules()))
            if self._supports_smart_motion_detection and self._wanted_by(
                SWITCH, SELECT
            ):
                coros.append(
                    asyncio.ensure_future(
                        self.client.async_get_smart_motion_detection()
                    )
                )
            if self.supports_smart_motion_detection_amcrest() and self._wanted_by(
                SWITCH
            ):
                coros.append(
                    asyncio.ensure_future(
                        self.client.async_get_video_analyse_rules_for_amcrest()
                    )
                )
            if self.is_amcrest_doorbell() and self._wanted_by(LIGHT):
                coros.append(
                    asyncio.ensure_future(self.client.async_get_light_global_enabled())
                )
            # The device's own processor and memory. Every channel asks, and the
            # client shares the answer per device, so a twelve channel recorder
            # still makes one request. Gated on the probe, and wrapped, for the
            # reason every read here is.
            if self._supports_system_load and self._wanted_by(SENSOR):
                coros.append(asyncio.ensure_future(self._async_fetch_system_load()))
            # Picture controls for the number and select platforms: one read per
            # poll, and only where the device actually reported them at setup.
            # Gated on the probe rather than on the platform alone, so a device
            # that refuses the table is never asked again, and wrapped, so a
            # permissions change made after setup cannot take the entry down
            # the way #1006 did.
            if self._video_color_fields and self._wanted_by(NUMBER, SELECT):
                coros.append(asyncio.ensure_future(self._async_fetch_video_color()))
            if self._video_image_control_fields and self._wanted_by(SWITCH, SELECT):
                coros.append(
                    asyncio.ensure_future(self._async_fetch_video_image_control())
                )
            if (
                (self.supports_exposure_anti_flicker() and self._wanted_by(SELECT))
                or (
                    self.get_exposure_mode_transport() is ExposureModeTransport.PROFILE
                    and self._wanted_by(SELECT)
                )
                or (self.supports_exposure_compensation() and self._wanted_by(NUMBER))
            ):
                coros.append(
                    asyncio.ensure_future(self._async_fetch_exposure_compensation())
                )
            for config_name, spec in AUDIO_CONTROLS.items():
                platform = NUMBER if spec[2] == "percentage" else SWITCH
                if self.supports_audio_control(config_name) and self._wanted_by(
                    platform
                ):
                    coros.append(
                        asyncio.ensure_future(
                            self._async_fetch_audio_control(config_name)
                        )
                    )
            # Overlay visibility for the switches and the custom-title text
            # field. Each family has its own reader, so a device with text on
            # and only an overlay field present does not fetch a table for an
            # entity that will never exist. Wrapped for the reason the two
            # above are.
            if (self._wanted_by(SWITCH) and self.reads_video_widget_overlay()) or (
                self._wanted_by(TEXT) and self.reads_custom_title()
            ):
                coros.append(asyncio.ensure_future(self._async_fetch_video_widget()))
            if self.supports_channel_title() and self._wanted_by(TEXT):
                coros.append(asyncio.ensure_future(self._async_fetch_channel_title()))
            if self.reads_video_in_day_night() and self._wanted_by(SELECT):
                coros.append(
                    asyncio.ensure_future(self._async_fetch_video_in_day_night())
                )
            # Lighting_V2 is the light platform's table, plus two selects that
            # read from it: the Amcrest doorbell's "Security Light" select
            # (`table.Lighting_V2[0][0][1].Mode/.State`) and the Infrared Mode
            # select (`table.Lighting_V2[c][p][i].Mode` and emitter gating).
            if self._supports_lighting_v2 and (
                self._wanted_by(LIGHT)
                or (
                    self.is_amcrest_doorbell()
                    and self.supports_security_light()
                    and self._wanted_by(SELECT)
                )
                or self._infrared_mode_select_reads_lighting()
            ):
                coros.append(asyncio.ensure_future(self._async_fetch_lighting_v2()))
            if getattr(
                self, "_supports_lighting_scheme_illuminator", False
            ) and self._wanted_by(LIGHT):
                coros.append(
                    asyncio.ensure_future(self.client.async_get_lighting_scheme())
                )
            # Only the privacy mode switch reads this one.
            if self._supports_privacy_mode and self._wanted_by(SWITCH):
                coros.append(asyncio.ensure_future(self._async_fetch_privacy_mode()))
            # The do-not-disturb switch and the volume numbers of a monitor.
            # Gated on the probe as well as the platforms, so a monitor that
            # does not serve the table is never asked for it again.
            if getattr(self, "_vth_phone_fields", frozenset()) and self._wanted_by(
                SWITCH, NUMBER
            ):
                coros.append(
                    asyncio.ensure_future(self._async_fetch_vth_phone_settings())
                )
            # Only an indoor monitor's own controls read this one.
            if self.reads_vth_camera_links():
                coros.append(
                    asyncio.ensure_future(self._async_fetch_vth_camera_links())
                )

            # Gather results and update the data map
            results = await asyncio.gather(*coros)
            for result in results:
                if result is not None:
                    data.update(result)

            # The cloud OTA record is a local config read, but it is only of
            # use to the informational update entity, so it is not read at all
            # when that platform is switched off -- the same rule the coaxial
            # status followed in #817. It is not read every poll either: the
            # device rewrites the record only after its own OTA check, so the
            # answer is reused for hours. A refusal here is not fatal; the last
            # known answer stands.
            if (
                getattr(self, "_supports_cloud_upgrade", False)
                and self._wanted_by(UPDATE)
                and self._cloud_upgrade_read_is_due()
            ):
                try:
                    info = await self.client.async_get_cloud_upgrade_info()
                    version = cloud_upgrade_version(info)
                    if version is not None:
                        self._cloud_firmware_version = version
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.debug(
                        "Could not read the cloud upgrade record", exc_info=True
                    )
                finally:
                    # Stamped whether or not the read worked: a device that
                    # starts refusing stays on the last known answer for the
                    # refresh interval instead of being retried every poll.
                    self._cloud_upgrade_checked_at = time.monotonic()

            if getattr(
                self, "_supports_lighting_scheme_illuminator", False
            ) and self._wanted_by(LIGHT):
                try:
                    await self.client.async_reconcile_lighting_scheme_restore_modes()
                except Exception:  # pylint: disable=broad-except
                    # A stale recovery record is harmless and the next poll
                    # retries it. Do not take the camera offline because HA
                    # could not clean up its own local storage.
                    _LOGGER.warning(
                        "Could not reconcile stale illuminator recovery state"
                    )
                    _LOGGER.debug(
                        "Could not reconcile stale illuminator recovery state",
                        exc_info=True,
                    )

            if self._supports_ptz_position:
                if self._ptz_position_reads != ptz_position_reads:
                    # A press was answered while this poll was running, and its
                    # read is the newer of the two.
                    data["status.PresetID"] = self._preset_position
                self._preset_position = data.get("status.PresetID", "0") or "0"

            # Only if it was not already fetched above: on a camera that both
            # supports the v2 API and reports a security light, this was being
            # requested twice on every poll.
            if (
                (
                    (
                        self.supports_security_light()
                        and not self.uses_rpc2_deterrence(1)
                    )
                    or self.is_flood_light()
                )
                and not self._supports_lighting_v2
                and self._wanted_by(LIGHT)
            ):
                # Wrapped, like the fan-out's own read. This line is reached
                # only when the setup probe failed, so the device that needs it
                # most is the one whose table is refused outright -- and an
                # unwrapped read there failed every poll for ever. See
                # _async_fetch_lighting_v2.
                light_v2 = await self._async_fetch_lighting_v2()
                if light_v2 is not None:
                    data.update(light_v2)

            # Uptime is host-wide, so the shared helper collapses simultaneous
            # NVR channel coordinator polls into one actual uptime request.
            # Only use RPC2 when the user has explicitly enabled it.
            if (
                self._supports_lighting_v2
                and self._wanted_by(LIGHT)
                and self.client.use_rpc2
            ):
                self._camera_reboot_generation = (
                    await _async_get_host_uptime_generation(self)
                )

            async_record_host_success(self.hass, self._address)
            self._restore_poll_interval()
            return data
        except Exception as exception:
            # A 401 out here never started a reauth at all: the entry just went
            # unavailable and kept polling, which is the other half of #729.
            if isinstance(exception, ClientResponseError) and exception.status == 401:
                raise self._auth_refused(exception) from exception
            detail = describe_update_failure(exception)
            _LOGGER.warning(
                "Failed to sync device state for %s: %s. See README to enable debug logs to get full exception",
                self._address,
                detail,
            )
            _LOGGER.debug(
                "Failed to sync device state for %s", self._address, exc_info=exception
            )
            consecutive = async_record_host_failure(
                self.hass, self._address, self.config_entry.entry_id
            )
            self._back_off_poll_interval(consecutive)
            # Carried into UpdateFailed so the coordinator's own "Error fetching
            # dahua data" line names the fault too. Raised bare, it prints that
            # sentence and then nothing, which is what sends people to the
            # debug-logging instructions for what is often a one-word answer.
            raise UpdateFailed(detail) from exception

    def _handle_face_recognition(self, event: dict) -> None:
        """Turn a FaceRecognition Start into a bus event and the last-face sensor.

        Every face the device starts seeing goes on the bus as
        `dahua_face_recognition`, with `recognized` saying whether it matched
        someone, so an automation can act on a stranger as well as on a name.
        Only a recognised face updates what the sensor shows: "the last
        person recognised" is the question it answers, and an unrecognised
        face in between would replace a name with nothing.

        ⚠ The name is not logged above debug, and not at all here. A person's
        name in Home Assistant's log ends up pasted into public issues.

        Wrapped, because this runs on the event stream for every event, and a
        payload shaped differently from the captures must cost this feature
        and not the stream.
        """
        try:
            face = dahua_utils.extract_face_data(event)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read a FaceRecognition payload from %s",
                self._address,
                exc_info=True,
            )
            return
        if face is None:
            return
        # After the parse, so only a face event pays for this. A recorder's
        # shared stream subscribes to what every channel selected together and
        # hands each event to the channel its index names, so a channel that
        # selected only VideoMotion still receives FaceRecognition when a
        # sibling selected it. That channel has no face sensor, and a face
        # it was never asked about must not reach the bus or the last face
        # either (rroller on #1224). The DHIP path calls this too.
        if not self.selects_face_recognition():
            return
        _LOGGER.debug(
            "FaceRecognition on %s channel %s: recognized=%s stranger=%s",
            self._address,
            self._channel,
            face["recognized"],
            face["stranger"],
        )
        stamped = {**face, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        self.hass.bus.fire(
            EVENT_DAHUA_FACE_RECOGNITION,
            {
                **stamped,
                "device_name": self.get_device_name(),
                "channel": self._channel,
            },
        )
        if not face["recognized"]:
            return
        self._last_face_data = stamped
        for listener in self._face_listeners:
            try:
                listener()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.warning("Error calling a face listener", exc_info=True)

    def selects_face_recognition(self) -> bool:
        """Whether this channel's own event selection includes faces."""
        return bool({"FaceRecognition", "All"} & set(self.get_event_list() or ()))

    def get_last_face_data(self) -> dict:
        """The last recognised face, or {} before the first."""
        return dict(self._last_face_data)

    def add_face_listener(self, listener) -> CALLBACK_TYPE:
        """Listen for a recognised face, and return how to stop.

        Returns its remover for the reason add_plate_listener does: an entity
        that cannot let go of its callback leaves a dead one behind on every
        reload.
        """
        self._face_listeners = (*self._face_listeners, listener)

        def remove() -> None:
            self._face_listeners = tuple(
                held for held in self._face_listeners if held is not listener
            )

        return remove

    def _handle_anpr_plate(self, event: dict):
        """Extract license plate data from event, fire ANPR events, and notify plate listeners."""
        plate_info = dahua_utils.extract_plate_data(event)
        if plate_info and plate_info.get("plate"):
            plate_info["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            self._last_plate_data = plate_info
            self._last_plate_timestamp = int(time.time())
            event["PlateNumber"] = plate_info["plate"]
            event["PlateData"] = plate_info
            _LOGGER.info(
                "Dahua ANPR Plate detected on %s: %s (event %s)",
                self.get_device_name(),
                plate_info["plate"],
                event.get("Code"),
            )
            # Dedicated event on Home Assistant event bus
            anpr_event_data = {
                "device_name": self.get_device_name(),
                "channel": self._channel,
                "plate": plate_info["plate"],
                "raw_plate": plate_info.get("raw_plate"),
                "confidence": plate_info.get("confidence"),
                "vehicle_type": plate_info.get("vehicle_type"),
                "vehicle_color": plate_info.get("vehicle_color"),
                "vehicle_brand": plate_info.get("vehicle_brand"),
                "vehicle_series": plate_info.get("vehicle_series"),
                "direction": plate_info.get("direction"),
                "is_authorized": self.is_plate_authorized(plate_info["plate"]),
                "raw_event_code": event.get("Code"),
                "timestamp": self._last_plate_timestamp,
            }
            self.hass.bus.fire(EVENT_DAHUA_ANPR_RECOGNIZED, anpr_event_data)

            for listener in self._plate_listeners:
                try:
                    listener()
                except Exception as ex:
                    _LOGGER.warning("Error calling plate listener: %s", ex)

    def on_receive_vto_event(self, event: dict):
        # First, like the camera path's. _remember_event stores what the device
        # sent rather than what we enriched it with, and the next line adds the
        # device name, so the order is the contract.
        #
        # This call was missing, so diagnostics' recent-events buffer was empty
        # for every doorbell -- the one device class whose BackKeyLight state
        # numbers the buffer exists to capture. #573 and #872 are both "which
        # number did it send", and the answer was a dump field that always read
        # as the device having sent nothing.
        self._remember_event(event)
        event["DeviceName"] = self.get_device_name()
        self._tag_event_with_device_id(event)
        _LOGGER.debug(f"VTO Data received: {event}")
        self._handle_anpr_plate(event)
        # DHIP sends `Action` and `Data`; the parser reads both casings.
        self._handle_face_recognition(event)
        self.hass.bus.fire("dahua_event_received", event)

        # Example events:
        # {
        #   "Code":"VideoMotion",
        #   "Action":"Start",
        #   "Data":{
        #     "LocaleTime":"2021-06-19 15:36:58",
        #     "UTC":1624088218.0
        # }
        #
        # {
        #   "Code":"DoorStatus",
        #   "Action":"Pulse",
        #   "Data":{
        #      "LocaleTime":"2021-04-11 21:34:52",
        #      "Status":"Close",
        #      "UTC":1618148092
        #    },
        #    "Index":0
        # }
        #
        # {
        #    "Code":"BackKeyLight",
        #    "Action":"Pulse",
        #    "Data":{
        #       "LocaleTime":"2021-06-20 13:52:20",
        #       "State":1,
        #       "UTC":1624168340.0
        #    },
        #    "Index":-1
        # }

        # DHIP capitalises it; the CGI stream does not.
        self._dispatch_event(event, event.get("Action", ""))

    def on_receive(self, data_bytes: bytes, channel: int):
        """
        Takes in bytes from the Dahua event stream, converts to a string, parses to a dict and fires an event with the data on the HA event bus
        Example input:

        b'Code=VideoMotion;action=Start;index=0;data={\n'
        b'   "Id" : [ 0 ],\n'
        b'   "RegionName" : [ "Region1" ]\n'
        b'}\n'
        b'\r\n'


        Example events that are fired on the HA event bus:
        {'name': 'Cam13', 'Code': 'VideoMotion', 'action': 'Start', 'index': '0', 'data': {'Id': [0], 'RegionName': ['Region1'], 'SmartMotionEnable': False}}
        {'name': 'Cam13', 'Code': 'VideoMotion', 'action': 'Stop', 'index': '0', 'data': {'Id': [0], 'RegionName': ['Region1'], 'SmartMotionEnable': False}}
        {
            'name': 'Cam8', 'Code': 'CrossLineDetection', 'action': 'Start', 'index': '0', 'data': {'Class': 'Normal', 'DetectLine': [[18, 4098], [8155, 5549]], 'Direction':      'RightToLeft', 'EventSeq': 40, 'FrameSequence': 549073, 'GroupID': 40, 'Mark': 0, 'Name': 'Rule1', 'Object': {'Action': 'Appear', 'BoundingBox': [4816, 4552, 5248, 5272], 'Center': [5032, 4912], 'Confidence': 0, 'FrameSequence': 0, 'ObjectID': 542, 'ObjectType': 'Unknown', 'RelativeID': 0, 'Source': 0.0, 'Speed': 0, 'SpeedTypeInternal': 0}, 'PTS': 42986015370.0, 'RuleId': 1, 'Source': 51190936.0, 'Track': None, 'UTC': 1620477656, 'UTCMS': 180}
        }
        """
        for event in parse_event(data_bytes.decode("utf-8", errors="ignore")):
            index = 0
            if "index" in event:
                try:
                    index = int(event["index"])
                except ValueError:
                    index = 0
            if index == self._channel:
                self.handle_event(event)

    def _dispatch_event(self, event: dict, action: str) -> None:
        """Apply one event to this channel's sensors, whichever stream it came from.

        The two streams spell the action differently -- DHIP sends "Action",
        the CGI wire format parses to "action" -- and everything after that is
        the same. It is shared because it did not used to be: the CGI path had
        no Pulse branch and no NFC tag scan, so on that transport every Pulse
        event reached the event bus and then updated nothing, and an
        AccessControl card was never handed to async_scan_tag. Both behaviours
        existed on the doorbell path the whole time.
        """
        details = self._extract_event_details(event)
        codes = self.translate_event_code(event)
        raw_code = event.get("Code")
        data = event_payload(event)

        # One sensor per alarm input terminal, out of the one code they share
        # (#1090). `AlarmLocal`'s index is the terminal, not a video channel --
        # measured on a DHI-NVR5464-16P-EI by making unwired inputs read active
        # -- so host.py hands every one of them to this coordinator and the
        # index chooses which sensor moves here. Only the coordinator that
        # probed the terminals does this; on a camera `_alarm_inputs` is empty
        # and nothing changes.
        if raw_code == "AlarmLocal" and self._alarm_inputs:
            alarm_code = alarm_input_event_code(alarm_input_index(event))
            if alarm_code not in codes:
                codes.append(alarm_code)
        if data.get("Class") == "Normal":
            rule_id = data.get("RuleID")
            if rule_id is None:
                rule_id = data.get("RuleId")
            if rule_id is not None and any(
                rule["id"] == str(rule_id) for rule in self.get_ivs_rules()
            ):
                codes.append(f"IVSRule_{rule_id}")
                if action == "Start" and raw_code:
                    # Remember which rules this code actually lit, so the Stop
                    # below clears exactly those rather than trusting that the
                    # configured Type is spelled like the event Code.
                    active = getattr(self, "_ivs_active_rules", None)
                    if active is None:
                        active = self._ivs_active_rules = {}
                    active.setdefault(raw_code, set()).add(str(rule_id))
            else:
                # Configuration IDs and event IDs are not proven equivalent on
                # every NVR. Record the mismatch; never guess by name or index.
                reason = "missing_rule_id" if rule_id is None else "unknown_rule_id"
                counts = getattr(self, "_ivs_unmatched_counts", None)
                if counts is None:
                    counts = self._ivs_unmatched_counts = {}
                first = reason not in counts
                counts[reason] = counts.get(reason, 0) + 1
                self._ivs_last_unmatched = {
                    "channel": self._channel,
                    "reason": reason,
                    "rule_id": (
                        str(rule_id)[:80] if isinstance(rule_id, (str, int)) else None
                    ),
                    "code": str(raw_code or "")[:80],
                }
                if first:
                    _LOGGER.debug(
                        "Normal IVS event did not match a discovered rule: %s",
                        self._ivs_last_unmatched,
                    )

        # Dahua sends one Start per rule but a single Stop for the whole event
        # code, and that Stop names only one rule (the first Start's EventID):
        #   Start RuleID=9 EventID=10161
        #   Start RuleID=7 EventID=10163
        #   Start RuleID=8 EventID=10165
        #   Stop  RuleID=9 EventID=10161
        # So a Stop means "this code is now inactive", not "this rule ended".
        # Clear every rule that code lit, even when the Stop has no usable data.
        #
        # Those rules are only being cleared. The Stop's data describes the one
        # rule it names, so the others are kept out of the details write below
        # and keep the name, direction and object type of their own last event.
        clear_only = set()
        if action == "Stop" and raw_code:
            active = getattr(self, "_ivs_active_rules", None) or {}
            for rule_id in sorted(active.pop(raw_code, ())):
                rule_code = f"IVSRule_{rule_id}"
                if rule_code not in codes:
                    codes.append(rule_code)
                    clear_only.add(rule_code)
            # Also match by configured Type, and add those to the tracked rules
            # rather than using it only when nothing was tracked: a reload loses
            # the tracking, so a rule lit before it is known only by its Type
            # even when another rule of the same code was lit after it.
            for rule in self.get_ivs_rules():
                if rule.get("type") != raw_code:
                    continue
                rule_code = f"IVSRule_{rule['id']}"
                if rule_code not in codes:
                    codes.append(rule_code)
                    clear_only.add(rule_code)

        for code in codes:
            event_key = self.get_event_key(code)

            if code == "AccessControl":
                card_id = event_payload(event).get("CardNo", "")
                if card_id:
                    card_id_md5 = hashlib.md5(card_id.encode()).hexdigest()
                    self.hass.async_create_task(
                        async_scan_tag(self.hass, card_id_md5, self.get_device_name())
                    )

            listeners = self._dahua_event_listeners.get(event_key)
            if not listeners:
                # The event arrived, was decided to belong to this channel, and
                # updates nothing. Worth counting rather than dropping in silence:
                # the timestamp a binary sensor reads is written below this line, so
                # a sensor that exists while its key is absent here is a sensor that
                # can never move, and from the outside that is indistinguishable
                # from the device having stopped sending. It is the reading #825 has
                # been unable to get: the event reaches the bus either way.
                counts = self._events_without_listener
                if counts is None:
                    counts = self._events_without_listener = {}
                counts[event_key] = counts.get(event_key, 0) + 1
                continue

            # Keep the triggering event's rule name / direction / object type, so
            # the sensor can report which rule tripped (#373). Only when the event
            # carried any -- a plain VideoMotion leaves whatever was last there
            # rather than blanking it, matching how the timestamp persists.
            # A new call replaces the previous call's identity even when this
            # payload has no usable details. A detail-free Stop still keeps
            # the last call available after ringing ends.
            if (
                details
                or (raw_code in CALL_BUTTON_EVENTS and action in {"Start", "Pulse"})
            ) and code not in clear_only:
                self._dahua_event_details[event_key] = details

            if action == "Start":
                self._dahua_event_timestamp[event_key] = int(time.time())
            elif action == "Stop":
                self._dahua_event_timestamp[event_key] = 0
            elif action == "Pulse":
                if code == "DoorStatus":
                    # The door number is in Index, and it was being thrown
                    # away. A VTO with an access control extension module
                    # has a second door whose events carry Index 1 (#488),
                    # and every one of them landed on the single Door Status
                    # sensor -- so door 2 closing reported door 1 as closed
                    # while it stood open. One sensor exists, it is door 1's,
                    # and only door 1 may write to it.
                    if door_index(event) != 0:
                        continue
                    # And the relay is not the door. A VTO2202F-P-S2 reports
                    # both down this one code, and the relay's Close landed on
                    # the contact sensor while the gate was still swinging
                    # (#1166).
                    #
                    # Learned from what the device has actually sent, rather
                    # than filtered outright: a VTO with no contact wired to it
                    # may have nothing but the relay form to report, and
                    # dropping that would leave its sensor unable to move. So
                    # the relay drives the sensor until a contact event proves
                    # there is something better, and never again after.
                    if door_status_is_relay(event):
                        if self._door_contact_seen:
                            _LOGGER.debug(
                                "Ignoring a DoorStatus relay event on %s: the "
                                "door contact reports this sensor",
                                self.get_device_name(),
                            )
                            continue
                    elif door_status_is_contact(event):
                        self._door_contact_seen = True
                    if event_payload(event).get("Status", "") == "Open":
                        self._dahua_event_timestamp[event_key] = int(time.time())
                    else:
                        self._dahua_event_timestamp[event_key] = 0
                elif code not in PULSE_STATE_CODES:
                    # A Pulse that is not a door state and not a call state is a
                    # notification that something happened. There is no Stop
                    # coming, so raise it and let the sensor's hold clear it --
                    # the same mechanism #761 gave the doorbell press.
                    #
                    # Recorded as momentary from what the device actually sent,
                    # rather than from a list of codes here. The list would be a
                    # guess: only InterVideoAccess has ever been seen as a Pulse
                    # in a report (#329), and two more codes were added to the
                    # selectable set in the last week alone.
                    momentary = getattr(self, "_momentary_events", None)
                    if momentary is None:
                        momentary = self._momentary_events = set()
                    momentary.add(event_key)
                    self._dahua_event_timestamp[event_key] = int(time.time())
                else:
                    # DoorUnlocked and DoorUnlockFailed used to be excluded from
                    # the branch above and land here, where the ring check reads
                    # State 8 as "not 1 or 2" and writes the timestamp to 0. So
                    # they could never raise anything, whatever listened for
                    # them. They are moments -- the door unlocked -- rather than
                    # call states, so the momentary branch is theirs, and only
                    # DoorbellPressed, which really does carry a state, belongs
                    # here. PULSE_STATE_CODES is now the whole test.
                    #
                    # BackKeyLight carries the VTO's call state, and more than
                    # one value means ringing. myhomeiot/DahuaVTO documents
                    # 1 and 2 as Call/Ring (4 voice message, 5 answered,
                    # 6 not answered, 8 unlock, 11 rebooted), and its reference
                    # automation treats `State | int in [1, 2]` as the ring.
                    # Only 1 was accepted here, so a device that reports 2
                    # never raised the sensor at all.
                    #
                    # That project also warns the values vary by model, so this
                    # widens what counts as a ring rather than claiming a
                    # complete mapping.
                    payload = event_payload(event)
                    # Absent, not merely unreadable. A `State` that is
                    # present and cannot be read is a state nobody can
                    # judge, and that still must not ring.
                    if (
                        code == "DoorbellPressed"
                        and raw_code not in DOORBELL_STATE_SOURCES
                        and "State" not in payload
                    ):
                        # A press derived from a code that carries no call
                        # state at all. `translate_event_code` has already
                        # decided it is a press -- `_DoTalkAction_` only on
                        # `Action: Invite` -- and there is nothing further
                        # to test.
                        #
                        # Measured by @DrSpaldo on #1121: the subscription
                        # and the translation both worked, the Invite
                        # reached its listeners, and the sensor still never
                        # moved, because a missing State read as 0 and 0 is
                        # not a ring, and 0 is the value for idle so
                        # the unknown-state note returns without logging.
                        #
                        # `BackKeyLight` is excluded above because it does
                        # carry a state, so a missing one there is a device
                        # being unexpected and must still not ring.
                        # `PhoneCallDetect` has no State in the fixture
                        # this repo has always carried for it, so the same
                        # silence would follow for any device that sends it
                        # as a Pulse. Not measured on Amcrest hardware.
                        self._dahua_event_timestamp[event_key] = int(time.time())
                    else:
                        state = payload.get("State", 0)
                        try:
                            numeric_state = int(state)
                        except (TypeError, ValueError):
                            numeric_state = None
                        pressed = numeric_state in DOORBELL_RINGING_STATES
                        if pressed:
                            self._dahua_event_timestamp[event_key] = int(time.time())
                        else:
                            self._dahua_event_timestamp[event_key] = 0
                            self._note_unknown_doorbell_state(
                                numeric_state, state, raw_code, event
                            )
            else:
                continue

            for listener in listeners:
                listener()

    @callback
    def _tag_event_with_device_id(self, event: dict) -> None:
        """Name the sending device on an event about to reach the bus.

        Called on both transports, after `_remember_event`, for the same reason
        `DeviceName` is: the diagnostics buffer is meant to hold what the device
        sent rather than what we added to it, and `_remember_event` takes its own
        `dict(event)` copy, so anything set after this point stays out of it.

        The key is absent rather than None when the device cannot be resolved.
        An automation filtering on `event_data` matches on the keys present, so a
        null would match nothing and read as "sent by no device" instead of "not
        known yet".
        """
        device_id = self.event_device_id()
        if device_id is not None:
            event[ATTR_DEVICE_ID] = device_id

    def _remember_event(self, event: dict) -> None:
        """Keep the last few events, so diagnostics can show what arrived.

        Deliberately does nothing but store. Everything that could go wrong,
        redaction, truncation, serialising, happens when diagnostics is asked
        for, which is a cold path with its own guards. This runs on the event
        stream, where an unguarded exception takes every camera on the host down
        until the stream reconnects (#705, #706), so it is written to be
        incapable of raising rather than wrapped in a handler: a getattr with a
        default, a dict copy, and an append to a bounded deque.

        Stored before the event is enriched with the device name, because what
        matters for diagnosis is what the device sent.
        """
        row = {"seconds_ago_at_capture": int(time.time()), "event": dict(event)}
        buffer = getattr(self, "_recent_events", None)
        if buffer is None:
            buffer = self._recent_events = deque(maxlen=RECENT_EVENT_COUNT)
        buffer.append(row)

        # And the newest of each code, which is what survives a flood. Same
        # row object: it is never mutated after this, and two references cost
        # nothing next to a second copy of an ANPR payload.
        latest = getattr(self, "_latest_event_by_code", None)
        if latest is None:
            latest = self._latest_event_by_code = {}
        code = event.get("Code")
        if isinstance(code, str) and code:
            if code in latest or len(latest) < RECENT_EVENT_CODES:
                latest[code] = row

    def handle_event(self, event: dict):
        """Handle one event the host stream has decided belongs to this channel."""
        self._remember_event(event)
        _LOGGER.debug(
            "Event received from %s on channel %s: %s",
            self.get_address(),
            self._channel,
            event,
        )

        # Check for license plate data in the event
        self._handle_anpr_plate(event)
        self._handle_face_recognition(event)

        # Put the event on the HA event bus
        event["name"] = self.get_device_name()
        event["DeviceName"] = self.get_device_name()
        self._tag_event_with_device_id(event)
        self.hass.bus.fire("dahua_event_received", event)

        # When there's an event start we'll update the a map x to the current timestamp in seconds for the event.
        # We'll reset it to 0 when the event stops.
        # We'll use these timestamps in binary_sensor to know how long to trigger the sensor

        # The wire format is "Code=VideoMotion;action=Start;index=0", so the
        # action arrives lowercased here and capitalised on the DHIP path.
        self._dispatch_event(event, event.get("action", ""))

    def _extract_event_details(self, event: dict) -> dict:
        """The fields of an event an automation wants, or {} if none.

        Which rule tripped (`rule_name`/`rule_id`), which way a line was crossed
        (`direction`), and what was seen (`object_type`). All optional: a plain
        VideoMotion, or a payload that arrived truncated, carries none and yields
        an empty dict, so the sensor exposes nothing extra.

        Read as defensively as translate_event_code, and for the same reason: a
        truncated payload leaves a string rather than a dict here, and a device
        sends `"Object": null`, so a careless `.get` chain would raise out of the
        stream loop and take every channel's events down with it (#475). RuleId is
        read in both casings because this NVR sends `RuleId` on a CrossLine event
        and `RuleID` on a HumanTrait one, measured on a DHI-NVR5464. "Unknown" is
        dropped rather than surfaced, since it is the device saying it did not
        classify the object, not a useful value for an automation.
        """
        data = event_payload(event)
        details = {}
        name = data.get("Name")
        if name:
            details["rule_name"] = name
        rule_id = data.get("RuleId", data.get("RuleID"))
        if rule_id is not None:
            details["rule_id"] = rule_id
        direction = data.get("Direction")
        if direction:
            details["direction"] = direction
        object_type = (data.get("Object") or {}).get("ObjectType")
        if object_type and object_type.lower() != "unknown":
            details["object_type"] = object_type

        # Which call button rang, on a door station that has more than one
        # (#1156). Scoped to the codes whose Index means a button: every
        # event carries an Index, and on all the others it is a channel.
        if event.get("Code") in CALL_BUTTON_EVENTS:
            index = call_button_index(event)
            if index is not None:
                details["call_button_index"] = index
                button = CALL_BUTTON_BY_INDEX.get(index)
                if button is not None:
                    details["call_button"] = button
            # The SIP call slot, kept as the string the device sent. Measured as
            # 7, 2, 5, 6, 4 across five consecutive calls, so it is a slot and
            # not a count, and it is what pairs this event with the `Invite`
            # that follows it two to four milliseconds later.
            call_id = data.get("CallID")
            if call_id is not None:
                details["call_id"] = call_id
        return details

    def translate_event_code(self, event: dict):
        """
        translate_event_code returns a list of event codes to dispatch.
        For CrossLine/CrossRegion events with a recognized ObjectType, returns both the
        original code AND the SmartMotion* code (if listeners exist), so both sensors fire.
        """
        code = event.get("Code", "")

        if code == "CrossLineDetection" or code == "CrossRegionDetection":
            # `event_payload` is where the "not a dict" guard lives now. It
            # matters here: parse_event turns the payload into a dict only when
            # it is valid JSON, a truncated event leaves the raw string, and
            # .get() on a string raises AttributeError -- out of this call, out
            # of handle_event, out of on_receive, and out of the stream loop,
            # which wraps it in try/finally with no handler. One malformed
            # CrossLine event took the event stream for every channel on the
            # host down that way (#475). A payload we could not read is a
            # payload with no ObjectType, not a reason to stop listening.
            data = event_payload(event)
            # `or {}` rather than a default, because the key being present with a
            # null is not the same as the key being absent: `.get("Object", {})`
            # returns None for `"Object": null` and the next `.get` raises. The
            # device does send nulls -- `"Track": None` is in this module's own
            # example payload -- and a CrossLine event that detected no object is
            # exactly when it would. Same reasoning as the dict guard above,
            # which #475 added for the other half of this.
            object_type = (data.get("Object") or {}).get("ObjectType", "")
            object_type = (object_type or "").lower()
            codes = []

            # Always include the original CrossLine/CrossRegion if a listener exists
            if self._dahua_event_listeners.get(self.get_event_key(code)):
                codes.append(code)

            # Also include SmartMotion translation if applicable
            if object_type == "human":
                if self._dahua_event_listeners.get(
                    self.get_event_key("SmartMotionHuman")
                ):
                    codes.append("SmartMotionHuman")
                elif not codes:
                    codes.append("SmartMotionHuman")
            elif object_type == "vehicle":
                if self._dahua_event_listeners.get(
                    self.get_event_key("SmartMotionVehicle")
                ):
                    codes.append("SmartMotionVehicle")
                elif not codes:
                    codes.append("SmartMotionVehicle")

            return codes if codes else [code]

        # A door station that talks SIP reports the whole call on one code,
        # and only the invitation is a button press (#1121). Measured by
        # @DrSpaldo on a DHI-ASI7214S and a DHI-ASI6214S-PW: one press sends
        # four _DoTalkAction_ events, Invite then Answer then two Hangups,
        # sharing a CallID. A sensor built straight from the code would come
        # on again when the call was answered and twice more when it ended.
        #
        # So only Invite is the press, and it joins the translation that is
        # already here rather than becoming a code of its own. Everything
        # else returns the raw code, which nothing subscribes to, so it is
        # dropped where every other unselected code is dropped.
        #
        # RoomNo is deliberately not read: it is the room the station is
        # calling, set per device in its web UI, so it identifies the
        # destination rather than the press, and Answer does not carry it.
        if code == "_DoTalkAction_":
            if event_payload(event).get("Action") == "Invite":
                return ["DoorbellPressed"]
            return [code]

        # Convert doorbell pressed related events to common event name, DoorbellPressed.
        # VTO devices will use the event BackKeyLight and the Amcrest devices seem to use PhoneCallDetect
        if code == "BackKeyLight" or code == "PhoneCallDetect":
            # BackKeyLight is the VTO's call state, and ringing is only part of
            # what it reports. Collapsing every one of them to DoorbellPressed
            # threw the rest away on arrival -- an unlock arrives as State 8
            # and was read only as "not a ring", so it silently cleared the
            # button sensor and nothing could ever see the unlock itself.
            #
            # Measured on a VTO2000A, pressing the integration's own Open Door
            # button: 0.7s later the device sent
            #   Code=BackKeyLight Action=Pulse Data={"State": 8}
            # and no AccessControl event at all, so this is the only signal a
            # door-lock entity could confirm an unlock from.
            extra = DOORBELL_STATE_EVENTS.get(doorbell_state(event))
            if extra:
                return ["DoorbellPressed", extra]
            return ["DoorbellPressed"]

        return [code]

    def _note_unknown_doorbell_state(
        self, numeric_state, raw_state, raw_code=None, event=None
    ) -> None:
        """Say so, once, when a doorbell reports a call state we do not know.

        Only 1 and 2 count as ringing, and the comment beside that set has
        always conceded the values vary by model. Everything else is treated as
        "not ringing" and, until now, silently: a doorbell that reports its ring
        as some other number produced no button press, no error, and nothing in
        the log to say why.

        That is the missing piece in a long row of issues, all of the shape "my
        button press stopped working" with no way to tell whether the device is
        quiet or is speaking a dialect we do not read (#175, #250, #329, #358,
        #417, #556, #564, #593, #690). Every one of them needed this number and
        could only get it by turning on debug logging and reading raw events.

        Logged once per state per device, because a doorbell reports its state
        on every call and a warning per ring would be worse than the bug.
        """
        if (
            numeric_state in DOORBELL_STATE_EVENTS
            or numeric_state in DOORBELL_KNOWN_QUIET_STATES
            or numeric_state == 0
        ):
            # 8 and 9 are the unlock results, handled separately; 0 is idle,
            # which is the normal way a call ends; and the quiet set is the
            # documented states that are not rings, which there is nothing to
            # report about.
            return
        if self._doorbell_state_is_quiet_for_this_model(numeric_state, raw_code, event):
            return
        # getattr, like the other per-coordinator state: plenty of tests build a
        # coordinator with object.__new__ and set only what they are about, and
        # a diagnostic must never be the thing that breaks one.
        seen = getattr(self, "_unknown_doorbell_states", None)
        if seen is None:
            seen = self._unknown_doorbell_states = set()
        if numeric_state in seen:
            return
        seen.add(numeric_state)
        _LOGGER.warning(
            "%s reported doorbell call state %r, which this integration does "
            "not recognise, so no button press was raised. Known states are "
            "1 and 2 for ringing, 8 and 9 for unlock, 0 for idle, and "
            "4, 5, 6, 7 and 11 for call handling that is not a ring. If the "
            "doorbell was ringing when this appeared, please report this state "
            "number at %s so it can be added",
            self.get_device_name(),
            raw_state,
            ISSUE_URL,
        )

    def _doorbell_state_is_quiet_for_this_model(
        self, numeric_state, raw_code, event
    ) -> bool:
        """Whether this model is known to send this state, on this code, as
        something other than a ring (DOORBELL_MODEL_QUIET_STATES).

        The model is taken from both places it can be read: what the device
        reported at setup, and the `deviceType` the doorbell listener puts on
        each event it receives. #1305's event carried `deviceType: AD110`; what
        that device answered at setup was not in the report, so either is
        enough. Compared whole, not as a prefix, so a model nobody has measured
        still warns.
        """
        if raw_code is None:
            return False
        # A tuple, not a set: `deviceType` is whatever the doorbell's type
        # answer held, and a list or dict there is unhashable. Anything that
        # is not text names no model and is passed over (review of #1306).
        models = (
            getattr(self, "model", None),
            event.get("deviceType") if isinstance(event, dict) else None,
        )
        for model in models:
            if not isinstance(model, str):
                continue
            quiet = DOORBELL_MODEL_QUIET_STATES.get((raw_code, model.strip().upper()))
            if quiet and numeric_state in quiet:
                return True
        return False

    def event_is_momentary(self, event_name: str) -> bool:
        """Whether this event has ever arrived as a Pulse on this device.

        Asked by the binary sensor to decide whether it needs to clear itself.
        A Pulse has no closing event, so a sensor raised by one and left alone
        would stay on until Home Assistant restarted.

        Derived from what the device sent rather than from a list of codes,
        because the list would be a guess and would drift: the selectable set
        gained FaceRecognition and HumanTrait in the last week.
        """
        return self.get_event_key(event_name) in getattr(self, "_momentary_events", ())

    def get_event_timestamp(self, event_name: str) -> int:
        """
        Returns the event timestamp. If the event is firing then it will be the time of the firing. Otherwise returns 0.
        event_name: the event name, example: CrossLineDetection
        """
        event_key = self.get_event_key(event_name)
        return self._dahua_event_timestamp.get(event_key, 0)

    def latched_events(self) -> list:
        """(code, channel) for every event showing as on with no Stop in sight.

        A latching event's sensor is on for exactly as long as its timestamp is
        non-zero, and only a Stop zeroes it. So if the event stream drops
        between a Start and its Stop, the Stop is never seen and the sensor
        stays on until a later complete pair or a restart of Home Assistant.
        Our own diagnostics has reported the symptom for a while -- an event age
        of 21600 seconds is a sensor that has been on for six hours -- without
        anything acting on it.

        Momentary codes are excluded because they already clear themselves:
        `event_is_momentary` is how the sensor knows to expire one, and a Pulse
        has no Stop coming by design.
        """
        return [(code, self._channel) for code in self.latched_event_starts()]

    def latched_event_starts(self) -> dict:
        """The same events as `latched_events`, each with the time its Start
        arrived, so the host can tell one latch from the next (#1235). A new
        Start for the same code is a new latch even if no Stop came between.
        """
        suffix = "-{0}".format(self._channel)
        latched = {}
        for key, started in self._dahua_event_timestamp.items():
            if not started or not key.endswith(suffix):
                continue
            code = key[: -len(suffix)]
            if not code or self.event_is_momentary(code):
                continue
            latched[code] = started
        return latched

    def get_event_details(self, event_name: str) -> dict:
        """The rule name, direction and object type of the most recent event for
        this code, for the sensor to expose as attributes (#373). Empty until an
        event that carried any has arrived.
        """
        event_key = self.get_event_key(event_name)
        return self._dahua_event_details.get(event_key, {})

    def add_dahua_event_listener(
        self, event_name: str, listener: CALLBACK_TYPE
    ) -> CALLBACK_TYPE:
        """Listen for one event on this channel, and return how to stop.

        The return value is what `Entity.async_on_remove` wants, and it used to
        return nothing, so an entity that was removed left its callback here for
        the life of the coordinator. That is not only untidy. Whether a key has
        any listeners is read in two places that decide behaviour:
        `_dispatch_event` skips a code nothing is listening for, and
        `translate_event_code` decides whether to report the original
        CrossLineDetection alongside the SmartMotion translation. A listener
        belonging to an entity that no longer exists answers yes to both.

        The key goes when its last listener does, because both of those checks
        read the key rather than the list, and an empty list is still a key.
        """
        event_key = self.get_event_key(event_name)
        self._dahua_event_listeners.setdefault(event_key, []).append(listener)

        def remove() -> None:
            listeners = self._dahua_event_listeners.get(event_key)
            if not listeners:
                return
            if listener in listeners:
                listeners.remove(listener)
            if not listeners:
                del self._dahua_event_listeners[event_key]

        return remove

    def supports_disarming_linkage(self) -> bool:
        """Whether this device reports the key the disarming switch reads."""
        return self._supports_disarming_linkage

    def supports_event_notifications(self) -> bool:
        """Whether this device reports the key the notifications switch reads.

        Separate from the linkage above because the two are separate tables
        and a device may serve one without the other. They were one question
        while both switches were created from one flag.
        """
        return self._supports_event_notifications

    def supports_alarm_output(self) -> bool:
        """Whether this device reports any relay output we can read back.

        This used to insist on exactly one, because `getOutState`'s encoding
        for several was unverified and a switch built on a guess would report
        a relay as open while it is closed. It is a bitmask, measured on a
        DHI-NVR5464-16P-EI by forcing one relay of six and watching the answer
        go to 32 and back, so the restriction is lifted.
        """
        return self._alarm_output_slots >= 1

    def get_alarm_output_slots(self) -> int:
        """How many relay outputs the device reported."""
        return self._alarm_output_slots

    def get_alarm_output_name(self, output: int = 0) -> str:
        """What to call one relay: the device's name, or a number.

        **The device's name is used only when it distinguishes this relay
        from the others.** Every one of the six on the recorder measured is
        called `"Beep"` out of the factory -- the default for all of them
        rather than a description of any one -- and six entities all named
        "Beep" is worse than six numbered ones.

        So a name shared with another relay is discarded and the relay is
        numbered, counting from one the way the device's own interface does.
        An owner who renames one to "Gate" gets "Gate", and its five
        still-default neighbours stay numbered.
        """
        names = self._alarm_output_names or {}
        name = names.get(output)
        if name and sum(1 for other in names.values() if other == name) == 1:
            return name
        return "Alarm output %d" % (output + 1)

    def is_alarm_output_on(self, output: int = 0) -> bool | None:
        """Return the physical state reported by getOutState."""
        value = self.data.get("status.AlarmOut[%d]" % output)
        return {"0": False, "1": True}.get(value)

    def supports_profile_mode(self) -> bool:
        """Whether this device has selectable day/night/general profiles.

        Only set for non-doorbell devices that answered the Lighting profile
        probe; for doorbells and unsupported cameras this stays False, so the
        profile sensor exists only where the profile is ever updated.
        """
        return self._supports_profile_mode

    def supports_cloud_upgrade(self) -> bool:
        """Whether the device serves a cloud OTA record to read.

        Set once at setup from the ``_DHCloudUpgrade_`` config table; a
        firmware without it gets no firmware-update entity, the same gate the
        profile sensor uses.
        """
        return self._supports_cloud_upgrade

    def get_cloud_firmware_version(self) -> str | None:
        """The newest firmware the device's own cloud check found, or None.

        None means "nothing known", not "up to date". A created entity does not
        normally see it: setup only offers the entity where the record named a
        version, so a device whose record is still empty gets no entity rather
        than one that can only read unknown.
        """
        return self._cloud_firmware_version

    async def _async_probe_cloud_upgrade(self) -> bool:
        """Read the device's cached cloud OTA record, once, at setup.

        The record is a local config table, so this costs the device one config
        read and nothing else: no Dahua server is asked and no separate cloud
        poll is added. The entity is only offered where the record actually
        names a version; a table that exists but has not been filled in yet
        could only ever read unknown, which is the empty entity the profile
        sensor's gate exists to avoid.
        """
        try:
            info = await self.client.async_get_cloud_upgrade_info()
        except Exception as probe_error:  # pylint: disable=broad-except
            self._note_probe_refusal("cloud_upgrade", probe_error)
            self._supports_cloud_upgrade = False
            self._cloud_firmware_version = None
            return False
        self._note_probe_answered("cloud_upgrade")
        version = cloud_upgrade_version(info)
        self._supports_cloud_upgrade = version is not None
        self._cloud_firmware_version = version
        self._cloud_upgrade_checked_at = time.monotonic()
        return self._supports_cloud_upgrade

    def _cloud_upgrade_read_is_due(self) -> bool:
        """Whether the reused cloud upgrade record is old enough to re-read."""
        checked_at = getattr(self, "_cloud_upgrade_checked_at", None)
        if checked_at is None:
            return True
        return time.monotonic() - checked_at >= FIRMWARE_UPGRADE_REFRESH_SECONDS

    async def _async_probe_direct_deterrence(self) -> None:
        """Cache independent positive ProductDefinition and getCaps evidence."""
        self._supports_rpc2_siren = False
        self._supports_rpc2_security_light = False
        self._siren_detection_sources = []
        self._security_light_detection_sources = []
        self._siren_detection_failures = []
        self._security_light_detection_failures = []
        if self.uses_recorder_deterrence():
            reason = "Direct-camera probes skipped: recorder classification or legacy fallback"
            self._siren_detection_failures.append(reason)
            self._security_light_detection_failures.append(reason)
            return
        definitions = {}
        try:
            full_definition = await self.client.async_get_product_definition_rpc2()
            if isinstance(full_definition, dict):
                definitions = full_definition
        except Exception:
            _LOGGER.debug(
                "Full ProductDefinition probe failed; trying named blocks",
                exc_info=True,
            )

        for names, attribute, parser in (
            (
                ("LightingControl", "LightingControlMulti"),
                "_supports_rpc2_security_light",
                product_definition_supports_security_light,
            ),
            (
                ("AudioFileManager",),
                "_supports_rpc2_siren",
                product_definition_supports_siren,
            ),
        ):
            failures = (
                self._siren_detection_failures
                if attribute == "_supports_rpc2_siren"
                else self._security_light_detection_failures
            )
            for name in names:
                path = (
                    f"LightingControlMulti[{self.get_channel()}]"
                    if name == "LightingControlMulti"
                    else name
                )
                definition = definitions.get(name)
                if not isinstance(definition, (dict, list)):
                    try:
                        definition = (
                            await self.client.async_get_product_definition_rpc2(name)
                        )
                    except Exception as error:
                        failures.append(
                            f"ProductDefinition: {path} query failed ({type(error).__name__})"
                        )
                        _LOGGER.debug(
                            "ProductDefinition %s probe failed", name, exc_info=True
                        )
                        continue
                if name == "LightingControlMulti":
                    channel = self.get_channel()
                    if isinstance(definition, list) and not (
                        0 <= channel < len(definition)
                    ):
                        failures.append(
                            f"ProductDefinition: {path} channel index out of range (entries={len(definition)})"
                        )
                    definition = (
                        definition[channel]
                        if isinstance(definition, list)
                        and 0 <= channel < len(definition)
                        else None
                    )
                if parser(definition):
                    setattr(self, attribute, True)
                    if attribute == "_supports_rpc2_siren":
                        siren = definition.get("SirenFileManager")
                        if isinstance(siren, dict) and siren.get("Support") is True:
                            reason = (
                                "ProductDefinition: "
                                "AudioFileManager.SirenFileManager.Support=true"
                            )
                        else:
                            reason = (
                                "ProductDefinition: AudioFileManager, "
                                "SupportEventLinkList non-empty and "
                                "PlayFormat/PlayFormet contains wav/pcm/aac/mp3"
                            )
                        self._siren_detection_sources.append(reason)
                    else:
                        path = (
                            f"LightingControlMulti[{self.get_channel()}]"
                            if name == "LightingControlMulti"
                            else "LightingControl"
                        )
                        for key in ("FilckerLighting", "FlickerLighting"):
                            flicker = definition["LinkingDetail"].get(key)
                            if (
                                isinstance(flicker, dict)
                                and flicker.get("Support") is True
                                and isinstance(flicker.get("LightType"), list)
                                and bool(flicker["LightType"])
                            ):
                                self._security_light_detection_sources.append(
                                    f"ProductDefinition: {path}.LinkingDetail.{key}, "
                                    "Support=true and LightType non-empty"
                                )
                    break
                explain = (
                    siren_definition_failure_reason
                    if attribute == "_supports_rpc2_siren"
                    else security_light_definition_failure_reason
                )
                failures.append(f"ProductDefinition: {path}, {explain(definition)}")

        try:
            caps = await self.client.async_get_coaxial_control_io_caps_rpc2()
            if caps.get("SupportControlSpeaker") is True:
                self._supports_rpc2_siren = True
                self._siren_detection_sources.append(
                    "getCaps: SupportControlSpeaker=true"
                )
            else:
                self._siren_detection_failures.append(
                    "getCaps: SupportControlSpeaker is missing or not true"
                )
            if caps.get("SupportControlLight") is True:
                self._supports_rpc2_security_light = True
                self._security_light_detection_sources.append(
                    "getCaps: SupportControlLight=true"
                )
            else:
                self._security_light_detection_failures.append(
                    "getCaps: SupportControlLight is missing or not true"
                )
        except Exception as error:
            # The code, where there is one, is the whole discriminator for
            # #942. `Rpc2MethodRefused` carries 268894210 when the device has
            # no such method at all, which is a different fault from a
            # timeout and from an answer that simply omits the flag.
            # `getattr`, because only `method` is a class default and a
            # TimeoutError or ValueError carries neither. The device's own
            # message string is deliberately left out.
            code = getattr(error, "code", None)
            reason = "getCaps: query failed ({0}{1})".format(
                type(error).__name__,
                "" if code is None else f", code {code}",
            )
            self._siren_detection_failures.append(reason)
            self._security_light_detection_failures.append(reason)
            _LOGGER.debug(
                "Direct-camera getCaps probe failed; keeping other evidence",
                exc_info=True,
            )

    def uses_rpc2_deterrence(self, dahua_type: int | None = None) -> bool:
        """Select RPC2 for detected or manually enabled direct-camera outputs."""
        speaker = getattr(self, "_supports_rpc2_siren", False)
        light = getattr(self, "_supports_rpc2_security_light", False)
        manual_siren = getattr(self, "_manual_siren", False)
        manual_light = getattr(self, "_manual_security_light", False)
        if not (speaker or light or manual_siren or manual_light):
            return False
        if self.uses_recorder_deterrence():
            return False
        if (manual_siren or manual_light) and not self.is_doorbell():
            speaker = speaker or manual_siren
            light = light or manual_light
        return {1: light, 2: speaker}.get(dahua_type, speaker or light)

    def is_recorder_host(self) -> bool:
        """Return whether the device class explicitly identifies a recorder."""
        device_class = getattr(self, "_device_class", "")
        return isinstance(device_class, str) and device_class.strip().upper() in {
            "NVR",
            "DVR",
            "XVR",
            "HCVR",
        }

    async def _async_retry_storage(self) -> bool:
        """Whether a recorder's disks turned up that were missed at setup.

        Returns True only on the refresh that first finds them, which is what
        tells the platform to build the sensors. A recorder that already has
        them is the hourly refresh's business, not this one's, and asking here
        would be a second read in the same poll.

        No carrier rule, unlike the alarm terminals next door: a disk sensor's
        unique id is the box's serial and the disk's name, so two channels
        finding the same four disks build the same four ids and the watcher
        drops the second set. What the disks are read from is shared per device
        for a few seconds as well, so sixteen channels retrying together make
        one request between them.
        """
        if self._storage_disks:
            return False
        await self._async_refresh_storage()
        return bool(self._storage_disks)

    async def _async_refresh_storage(self) -> None:
        """Read the recorder's disks, slowly.

        Each read is a login the device writes to its own log, which users
        already complain about, so this is called once at setup and then at most
        hourly rather than on every poll (#745). A failure leaves the last known
        disks in place rather than blanking the sensors.

        The recorder gate is in here rather than at the setup call site, which
        is @rroller's third finding on #1201: setup and the retry then apply
        one judgment instead of two that can come to disagree.
        """
        if not self.is_recorder_host():
            # Nothing recorded, deliberately, and that includes a box whose
            # class answer has not arrived. `is_recorder_host` is also false
            # for every camera, and filing a pending question here would chase
            # each of them for three polls over disks it does not have. The
            # class arriving late is the device-class retry's scope, and what
            # it cannot rebuild is in its own log line.
            return

        # Recorded only while the capability is still undecided. This method is
        # the hourly refresh as well as the probe, and an hourly timeout on a
        # recorder whose disks are already on screen is not an unanswered
        # question: filing it as one would spend the retry budget, report the
        # probe as unanswered in the dump, and hold the leftover-rows gate shut
        # (#1114, #1125) over a read whose answer is already an entity.
        probing = not self._storage_disks
        try:
            raw = await self.client.async_get_storage_device_info()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Storage device probe failed on %s", self._address, exc_info=True
            )
            if probing:
                self._note_probe_refusal("storage", exception)
            return
        if probing:
            # It came back, so the question is settled whatever it said. A
            # recorder with no disk in it answers exactly this, and that is an
            # answer rather than something to keep asking for.
            self._note_probe_answered("storage")
        self._storage_disks = parse_storage_disks(raw)
        # Stamped here, against the read that the hour is counted for, and not
        # at the end of the method. What follows is optional and raises on a
        # device with RPC2 switched off, which is the default, so a `return`
        # below this line used to leave the stamp at 0.0 for ever: the gate in
        # the poll is `now - stamp >= 3600`, which is then true on every
        # refresh, and the one read an hour #745 asked for became one read a
        # poll. Whether the hardware detail arrived says nothing about when
        # the disks were last read.
        self._storage_last_refresh = time.time()

        # What those disks are, which only RPC2 answers. Entirely optional: a
        # recorder with RPC2 off keeps the state and capacity it already had.
        # Wrapped broadly on purpose -- a diagnostic attribute is never worth
        # losing the disk sensors over, and this is the read that a device
        # without the service refuses.
        try:
            details = await self.client.async_get_storage_device_details()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("No disk hardware detail on %s", self._address, exc_info=True)
            return
        for disk in self._storage_disks:
            detail = details.get(disk.get("name"))
            if detail:
                disk.update(detail)

    async def _async_check_video_motion_is_pushed(self) -> None:
        """Hand the question to the host stream, which owns the evidence.

        Wrapped, because the poll's fan-out has no `return_exceptions` and
        this is the least important thing in it: a suggestion about a setting
        must never be what takes an entry down.
        """
        try:
            await _host_stream(
                self.hass, self._address
            ).async_check_video_motion_is_pushed()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "The motion push check failed on %s", self._address, exc_info=True
            )

    def get_storage_disks(self) -> list:
        """The recorder's disks, for the diagnostic disk sensors to read (#745)."""
        return list(self._storage_disks)

    async def _async_probe_alarm_inputs(self, only_if_unclaimed: bool = False) -> bool:
        """Ask once whether this box has alarm input terminals of its own (#1090).

        Host level, like the disks: `Alarm` and `alarm.cgi` take no channel, so
        every channel asks, the client shares the answer per device, and
        binary_sensor.py gives the entities to the lowest channel that found
        terminals. `host.py` routes `AlarmLocal` by the same rule, and the two
        have to agree.

        Judged on what came back, not on whether it raised: `async_get_config`
        swallows a `ClientResponseError` and returns `{}`, and a device answers
        200 with an empty body for a table it does not have. A box with no
        terminals is left with an empty list and gets no entities.

        The current state is read here too. Without it a restart while a door
        is held open shows the sensor off until the next edge, and an edge may
        be hours away.

        Returns whether terminals are held, for the retry below. The two
        refusals it records are the reason the retry can find them at all: a
        probe that caught everything into a debug line was neither re-asked
        nor visible in the dump, which is the last of the three I listed on
        #1213.

        `only_if_unclaimed` is for that retry, and it is checked here rather
        than by the caller because here is the one place with no await between
        the check and the adoption. Every channel adopting at setup is
        deliberate and harmless, since both the platform and `host.py` then
        take the lowest of them and agree; adopting after the entities exist is
        not, because the lowest can change and the entities cannot follow.
        """
        if not self.is_recorder_host():
            # Nothing recorded, deliberately, and that includes a box whose
            # class answer has not arrived. Recording the question as open
            # there would have every camera whose class probe timed out chased
            # for a table it does not have, and would take away the
            # per-channel AlarmLocal sensor it keeps today, because the
            # platform reads a pending answer as terminals still to come.
            #
            # So a recorder whose class answers late still never asks this.
            # That is the device-class retry's scope rather than this one's:
            # the disks, the remote devices and the host device are all
            # decided in the same block from the same flag and all wait for a
            # reload (`uses_separate_host_device`).
            return False
        try:
            slots = await self.client.async_get_alarm_input_slots()
            raw = await self.client.async_get_alarm_input_config()
        except Exception as exception:  # pylint: disable=broad-except
            self._note_probe_refusal("alarm_inputs", exception)
            _LOGGER.debug(
                "Alarm input probe failed on %s", self._address, exc_info=True
            )
            return False

        # The box answered. Whether it listed terminals or not, the question is
        # settled and nothing should keep asking it.
        self._note_probe_answered("alarm_inputs")
        inputs = parse_alarm_inputs(raw)
        if not inputs:
            return False
        if only_if_unclaimed:
            carrier = async_alarm_input_carrier(self._address)
            if carrier is not None and carrier is not self:
                # Another channel got there while this read was in the air.
                # Two retries really can be in flight at once, so a check made
                # before the read is a check both of them pass.
                return False

        # `getInSlots` and the table disagreeing is not fatal: the table is the
        # thing entities are built from, so it decides, and the slot count only
        # bounds the state bitmask.
        self._alarm_input_slots = slots or (max(entry["index"] for entry in inputs) + 1)
        self._alarm_inputs = inputs
        await self._async_refresh_alarm_input_state()
        return True

    async def _async_retry_alarm_inputs(self) -> bool:
        """Whether this box's alarm terminals turned up that setup never got.

        **Only if nobody on the host carries them yet**, which is the one rule
        that keeps the entities and the events on the same coordinator. The
        carrier is the lowest channel that found terminals, `host.py` picks it
        per event, and binary_sensor.py gave the entities to the same one at
        setup. Let a lower channel adopt them afterwards and the carrier moves
        while the entities stay where they were created, under a unique id
        taken from the box's serial: `AlarmLocal` then arrives at a
        coordinator with no sensors on it and the terminals go quiet for good.

        Recorded as answered in that case rather than left pending. The
        question this name stands for is whether the box's terminals have been
        found, and they have; both readers of the unanswered set want that
        answer, the retry so it stops asking and the leftover-rows card so it
        stops waiting for an entity that already exists.

        Asked through the host, because that is what routes the event. The
        platform applies the same rule over the entry's coordinators instead,
        which is the same set for one entry per device and not for two entries
        on one address; that gap is older than this and is not closed here.
        """
        carrier = async_alarm_input_carrier(self._address)
        if carrier is not None and carrier is not self:
            self._note_probe_answered("alarm_inputs")
            return False
        # Again inside the probe, at the adoption itself. This one saves the
        # read on the other eleven channels of a recorder; that one is the one
        # that holds when two of them are reading at the same moment.
        already = bool(self._alarm_inputs)
        adopted = await self._async_probe_alarm_inputs(only_if_unclaimed=True)
        if already:
            return False
        if not adopted:
            # ⚠ A late "no" changes the entity set too (@rroller on #1218).
            # While this channel's question was open, its own `AlarmLocal`
            # sensor was held back so the host terminals could not arrive
            # beside it. Now the box has said it has none, or refused the
            # table with a status, the question is closed and nobody carries
            # terminals, so that sensor is due -- and only an announcement
            # makes the platform build it. Returning False here left it absent
            # until a reload. Still silent, or another channel carrying them,
            # is not this.
            return (
                "alarm_inputs" not in self.probes_that_did_not_answer()
                and async_alarm_input_carrier(self._address) is None
            )
        # The subscription is host level too: `_union` adds `AlarmLocal` only
        # where a carrier exists, so a host where no channel selected it was
        # not subscribed to the code these sensors are built for. Re-attaching
        # picks it up, and the re-attach re-reads the terminal state on its
        # own. A no-op when the set has not changed, and when this host has no
        # stream at all: a channel with no events selected never registers.
        async_refresh_host_subscription(self._address)
        return True

    async def _async_refresh_alarm_input_state(self) -> None:
        """Seed the alarm input sensors from the device's current state.

        One request for every terminal on the box. Called at setup and again
        whenever the event stream reattaches, because a Stop that arrived while
        the stream was down would otherwise leave a sensor on for ever. Never
        on the poll: nothing changes between edges, and the edges are pushed.
        """
        if not self._alarm_inputs:
            return
        try:
            active = await self.client.async_get_alarm_input_state(
                self._alarm_input_slots
            )
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Alarm input state read failed on %s", self._address, exc_info=True
            )
            return
        now = int(time.time())
        for entry in self._alarm_inputs:
            key = self.get_event_key(alarm_input_event_code(entry["index"]))
            was = self._dahua_event_timestamp.get(key, 0)
            if entry["index"] in active:
                # Keep the original start time if it is already on, so a
                # reattach does not restate an alarm that never stopped.
                self._dahua_event_timestamp[key] = was or now
            else:
                self._dahua_event_timestamp[key] = 0

    def supports_alarm_inputs(self) -> bool:
        """Whether this coordinator carries the host's alarm input terminals."""
        return bool(self._alarm_inputs)

    def get_alarm_inputs(self) -> list:
        """The host's alarm input terminals, for binary_sensor.py to enumerate."""
        return list(self._alarm_inputs)

    async def _async_probe_system_load(self) -> None:
        """Ask once whether this device reports its processor and memory.

        Judged on what came back rather than on whether it raised, the rule the
        other capability probes here follow. Both calls are RPC2 only, so a
        device with RPC2 switched off simply has no answer and gets no sensors.

        Measured on a DHI-NVR5464-16P-EI: `magicBox.getCPUUsage` answers
        `{"usage": 28}` and `magicBox.getMemoryInfo` answers free and total in
        bytes. Note that `magicBox.getUpTime` is **refused** on that same
        recorder, so answering one of these says nothing about the others.
        """
        try:
            load = await self.client.async_get_system_load()
        except PROBE_FAILED as exception:
            self._note_probe_refusal("system load", exception)
            return
        except Exception as exception:  # pylint: disable=broad-except
            # Rpc2MethodRefused is a ConnectionError, and a device with RPC2
            # disabled raises RuntimeError. Neither is a reason to fail setup.
            _LOGGER.debug(
                "No processor or memory reading on %s",
                self._address,
                exc_info=exception,
            )
            return
        self._note_probe_answered("system load")
        self._supports_system_load = load.get("usage") is not None

    async def _async_retry_system_load(self) -> bool:
        """Whether the processor and memory turned up after setup missed them.

        The last of the #1057 conversions that gates entities. It differs from
        the others in where those entities live: the processor and the memory
        are the box's, not a channel's, so one channel carries them and
        sensor.py decides which. A late answer therefore has to rebuild
        through the same choice rather than hanging two more sensors off
        whichever channel happened to answer second.

        Both reads are RPC2 only, so a device with RPC2 switched off refuses
        in a way that is not a `PROBE_FAILED` at all and is never recorded as
        unanswered. That device is not retried, which is right: it has said
        what it does.
        """
        already = self._supports_system_load
        await self._async_probe_system_load()
        return self._supports_system_load and not already

    async def _async_read_stream_codecs(self) -> None:
        """Read the Encode table once, for the codec and audio of each stream.

        One getConfig, shared per device, so a twelve channel recorder makes one
        request for all of them. Never raises: a device that will not serve
        Encode simply has nothing to say about its codecs, and that is not a
        reason for it to fail setup.
        """
        try:
            encode = await self.client.async_get_config("Encode")
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read Encode on %s", self._address, exc_info=exception
            )
            return
        self._stream_codecs = dahua_utils.parse_stream_codecs(encode, self._channel)

        # Guarded separately from the read, and for a different reason: the
        # codecs are already stored and feed the camera attributes, so a card
        # that cannot be raised must cost the card and nothing else. Raising one
        # is the last thing setup does with this and the least important.
        try:
            self._async_report_unplayable_stream()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not report the unplayable stream on %s",
                self._address,
                exc_info=exception,
            )

    @callback
    def _async_report_unplayable_stream(self) -> None:
        """Raise a card when this channel's main stream cannot be played.

        H.265 **and** no audio track, which is the pair that fails rather than
        the codec alone -- see webrtc_cannot_play for why both are required and
        what was measured. The card names the fix, which is on the device: that
        channel's encoding.

        Deleted rather than left standing when the condition clears, so somebody
        who changes the codec and reloads sees it go.
        """
        # ⚠ Per DEVICE, not per address, @rroller on #1127. Two Dahua boxes can
        # sit behind one IP on different ports, and this is encoder state, which
        # AGENTS.md puts squarely in the per-device scope. Keyed by address, the
        # two shared one card and one affected-channel set, so one recorder's
        # channel 0 stood in for the other's: he configured an H.265 channel 0
        # on port 80 and an H.264 channel 0 on port 8080 and had the repair
        # write to the wrong box and clear the warning of the right one.
        #
        # The address-keyed card from #1048 is deleted alongside, or an install
        # that already carries one keeps it for ever: nothing raises that id
        # again, so nothing ever deletes it either.
        device = self._unplayable_key()
        issue_id = ISSUE_WEBRTC_CANNOT_PLAY.format(device)
        legacy_issue_id = ISSUE_WEBRTC_CANNOT_PLAY.format(self._address)
        if legacy_issue_id != issue_id:
            ir.async_delete_issue(self.hass, DOMAIN, legacy_issue_id)
        affected = _HOST_UNPLAYABLE.setdefault(device, set())

        if dahua_utils.webrtc_cannot_play(self._stream_codecs):
            affected.add(self._channel)
        else:
            affected.discard(self._channel)

        if not affected:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return

        # Asked and answered. The card describes a conditional failure, and
        # somebody who has looked at live view and found H.265 plays in the
        # browsers they use has answered the condition for their install
        # (#1138). Raising it again every refresh is then nagging about a
        # problem they do not have, and a fixable issue offers its flow rather
        # than an Ignore, so there was no way to put it down.
        #
        # Deleted as well as not raised, so the decision clears a card that is
        # already standing instead of waiting for the condition to change.
        #
        # `getattr`, because this is a new reader of `config_entry` on a path
        # the test doubles reach with `object.__new__` and only the attributes
        # each case needs. Demanding it here took nine of them down with an
        # AttributeError, and a card shown to somebody who never chose is the
        # right way to be wrong anyway.
        from . import h265_was_accepted

        if h265_was_accepted(getattr(self, "config_entry", None)):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return

        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="webrtc_cannot_play",
            # The device, so the flow reaches exactly the box this is about.
            # The address as well, because that is what the text shows and a
            # port is noise to a reader with one recorder.
            data={"address": self._address, "device": device},
            translation_placeholders={
                "address": self._address,
                "channels": ", ".join(str(channel) for channel in sorted(affected)),
                "count": str(len(affected)),
            },
        )

    async def async_recheck_stream_codecs(self) -> bool:
        """Read `Encode` again and re-judge the card. True if it really said.

        The codecs are read once, in the one-time init block, because nothing
        changes them while Home Assistant runs. Something now does: the repair
        flow writes a codec and the card has to answer for the new state rather
        than the state at setup. A reload would also do it and costs the user
        every entity on the device, so this is the narrow version.

        ⚠ Deliberately NOT `_async_read_stream_codecs`, @rroller on #1127.
        That one assigns whatever came back and re-judges from it, and
        `async_get_config` answers {} for a refusal, so a read-back that
        failed erased the known H.265 state and then deleted the warning
        having learned nothing at all. He reproduced exactly that: a write
        followed by {}, reported as `write_refused` by the flow and leaving no
        issue in the registry.

        So an answer with nothing about this channel changes nothing and
        returns False. The caller treats that as "not confirmed" rather than
        as success, and the card it was about stays up.

        True means the answer stated this channel's MAIN stream codec, which
        is the only thing the repair writes and the only thing the card
        judges. An answer that moved the audio flag, or spoke only about a
        sub stream, is applied where it was specific and still returns False.
        """
        try:
            encode = await self.client.async_get_config("Encode")
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not re-read Encode on %s", self._address, exc_info=exception
            )
            return False

        codecs = dahua_utils.parse_stream_codecs(encode, self._channel)
        if not codecs:
            _LOGGER.debug(
                "Re-read of Encode on %s said nothing about channel %s; keeping "
                "what is held",
                self._address,
                self._channel,
            )
            return False

        # ⚠ Merged per FIELD, and "nonempty" was one question short of this,
        # @rroller on #1127. `parse_stream_codecs` seeds every field it did not
        # see with None, so a reply carrying only this channel's `AudioEnable`,
        # or only an `ExtraFormat` row, produces a nonempty map whose main
        # stream has codec None. Assigning that erased the H.265 this channel
        # really has and then let the card be re-judged on the erasure, so the
        # warning went while the flow was reporting the write refused.
        #
        # None already means "the answer did not say" in the parser, so the
        # rule falls out of a convention it already keeps: a field the answer
        # stated wins, a field it did not keeps what is held, and a stream it
        # did not mention is untouched.
        merged = {
            index: dict(held) for index, held in (self._stream_codecs or {}).items()
        }
        for index, stream in codecs.items():
            into = merged.setdefault(index, {"codec": None, "audio": None})
            into.update(
                {field: value for field, value in stream.items() if value is not None}
            )
        self._stream_codecs = merged

        # ⚠ And confirmation is about the MAIN stream's codec specifically,
        # which is the only thing the repair wrote and the only thing the card
        # judges. An answer that moved the audio flag, or another stream, has
        # told us nothing about whether the write landed.
        said_main_codec = (codecs.get(0) or {}).get("codec") is not None

        try:
            self._async_report_unplayable_stream()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not re-report the unplayable stream on %s",
                self._address,
                exc_info=exception,
            )
        return said_main_codec

    @callback
    def _unplayable_key(self) -> str:
        """The device this card is about, falling back to the address.

        Tolerated rather than demanded: a great many tests here build a
        coordinator with `object.__new__` and set only the attributes their
        own subject touches, so insisting on a client would break doubles that
        have nothing to do with codecs (the pattern that cost a day in #1006).
        A real coordinator always has one, so the fallback is not a path any
        device takes.
        """
        client = getattr(self, "client", None)
        return getattr(client, "device_key", None) or self._address

    @callback
    def channels_that_cannot_be_played(self) -> set:
        """Which channels on this device are behind the card, by index.

        Per device rather than per channel, because the card is: one box
        raises one issue naming every channel in the pair, and the repair that
        fixes it needs the same list. Read from the shared table rather than
        recomputed, so the flow and the card cannot disagree about who is
        affected.
        """
        return set(_HOST_UNPLAYABLE.get(self._unplayable_key()) or ())

    def get_stream_codec(self, stream_index: int):
        """The codec one stream carries, or None if the device did not say."""
        return (self._stream_codecs.get(stream_index) or {}).get("codec")

    def get_stream_has_audio(self, stream_index: int):
        """Whether one stream carries audio, or None if the device did not say."""
        return (self._stream_codecs.get(stream_index) or {}).get("audio")

    def get_stream_audio_codec(self, stream_index: int):
        """The audio codec one stream is set to, or None if the device did not say.

        Kept current from the same Encode answer the codecs are, at setup and
        on any poll that reads Encode, so a door station that puts its codec
        back after a reboot (#1162) shows it without a reload where the poll
        reads that table.
        """
        return (self._stream_codecs.get(stream_index) or {}).get("audio_codec")

    def get_stream_audio_rate(self, stream_index: int):
        """The audio sample rate in Hz, or None if the device did not say."""
        return (self._stream_codecs.get(stream_index) or {}).get("audio_rate")

    def supports_system_load(self) -> bool:
        """Whether the processor and memory sensors should exist."""
        return self._supports_system_load

    async def _async_fetch_cloud_connection(self) -> dict | None:
        """Poll the cloud flag, and keep nothing else from that table.

        Two reasons for the trim rather than returning what came back. The
        table carries the device's own cloud credentials -- `SN`, `Key`,
        `AbHash`, `Username` -- and every answer in this fan-out is merged into
        `data`, which the diagnostics download dumps. And a value no entity
        reads has no business being polled into state at all.

        Wrapped for the reason every read here is: the gather has no
        `return_exceptions`, so one refused read would fail the whole refresh
        and take every entity on the channel with it (#1006, #1024). A read
        that says nothing carries the previous answer, so a momentary refusal
        does not report the cloud as switched off.
        """
        try:
            table = await self.client.async_get_cloud_connection()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the cloud connection on %s",
                self._address,
                exc_info=exception,
            )
            table = {}
        value = table.get(CLOUD_CONNECTION_ENABLE)
        if value is None:
            value = (getattr(self, "data", None) or {}).get(CLOUD_CONNECTION_ENABLE)
        return None if value is None else {CLOUD_CONNECTION_ENABLE: value}

    async def _async_fetch_h265_auto_switch(self) -> dict | None:
        """Poll the H.265 Auto Switch, keeping the one key the switch reads.

        Wrapped for the reason every read here is: the gather has no
        `return_exceptions`, so one refused read would fail the whole refresh
        (#1006, #1024). A read that says nothing carries the previous answer,
        so a momentary refusal does not report the setting as off.
        """
        try:
            table = await self.client.async_get_sync_locality()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read H.265 Auto Switch on %s",
                self._address,
                exc_info=exception,
            )
            table = {}
        value = table.get(H265_AUTO_SWITCH_ENABLE)
        if value is None:
            value = (getattr(self, "data", None) or {}).get(H265_AUTO_SWITCH_ENABLE)
        return None if value is None else {H265_AUTO_SWITCH_ENABLE: value}

    async def _async_fetch_doorbell_chime(self) -> dict | None:
        """Poll the doorbell's chime, keeping the two keys the select reads.

        Wrapped for the reason every read here is: the gather has no
        `return_exceptions`, so one refused read would fail the whole refresh
        (#1006, #1024). A read that says nothing carries the previous answer,
        so a momentary refusal does not show the chime as unknown.
        """
        try:
            table = await self.client.async_get_external_doorbell()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the doorbell chime on %s",
                self._address,
                exc_info=exception,
            )
            table = {}
        source = (
            table
            if DOORBELL_CHIME_TYPE in table
            else (getattr(self, "data", None) or {})
        )
        kept = {
            key: source[key]
            for key in (DOORBELL_CHIME_TYPE, DOORBELL_CHIME_TIME)
            if key in source
        }
        return kept or None

    async def _async_fetch_intelli_tour(self) -> dict | None:
        """Poll this channel's tour flag, and keep nothing else from the table.

        Trimmed to the one key for the same two reasons the cloud fetch is.
        The rest of the row is the tour itself -- `TourPlan`, `TourPriMode`,
        `SceneSwitchingTime`, `IdleWaitingTime` -- which no entity reads, and
        every answer in this fan-out is merged into `data` and dumped by
        diagnostics. On a recorder the table also carries every other
        channel's row, so returning it whole would put sixteen channels'
        state into each of sixteen coordinators.

        Wrapped because the gather has no `return_exceptions`: one refused
        read would fail the whole refresh and take every entity on the channel
        with it (#1006, #1024). A read that says nothing carries the previous
        answer, so a momentary refusal does not report the tour as stopped.
        """
        try:
            table = await self.client.async_get_intelli_tour()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the AI tour on %s",
                self._address,
                exc_info=exception,
            )
            table = {}
        key = INTELLI_TOUR_ENABLE.format(self._channel)
        value = table.get(key)
        if value is None:
            value = (getattr(self, "data", None) or {}).get(key)
        return None if value is None else {key: value}

    async def _async_fetch_system_load(self) -> dict | None:
        """Poll the processor and memory, keeping the last answer on a refusal.

        Wrapped for the reason every read in the fan-out is: that gather has no
        `return_exceptions`, so one refused read would fail the whole refresh
        and take every entity on the channel with it (#1006, #1024).
        """
        try:
            load = await self.client.async_get_system_load()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the processor or memory for %s",
                self._address,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith("system.")
            }
            return carried or None
        total = load.get("total") or 0
        used = total - (load.get("free") or 0)
        return {
            "system.cpu_usage": load.get("usage"),
            "system.memory_total": total,
            "system.memory_free": load.get("free"),
            # Worked out here rather than read: the device offers free and total
            # and no percentage.
            "system.memory_used_percent": (
                round(used / total * 100, 1) if total else None
            ),
        }

    async def _async_refresh_remote_devices(self) -> None:
        """Read which channels the recorder has a camera configured on, once.

        The same once-at-setup discipline as the disks: a getConfig is a login
        the device logs, and the camera slots do not change often enough to
        poll. A failure leaves the table empty, so the sensor simply does not
        appear.
        """
        try:
            raw = await self.client.async_get_remote_devices()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "RemoteDevice probe failed on %s", self._address, exc_info=True
            )
            return
        self._remote_devices = dahua_utils.parse_remote_devices(raw)

    def _slot(self) -> dict:
        """What the recorder said about the camera in this channel's slot."""
        return self._remote_devices.get(self._channel) or {}

    def get_channel_serial_number(self):
        """The camera's own serial, or None if the recorder did not say.

        Not get_device_serial_number(), which is the recorder's and is the same
        for every channel on it.
        """
        return self._slot().get("serial") or None

    def get_channel_mac(self):
        """The camera's MAC, or None. Only a recorder can answer this for a
        camera on its own PoE network.

        None also for a slot whose MAC is a placeholder rather than an
        address: a recorder that cannot name the camera reports
        `ff:ff:ff:ff:ff:ff`, and claiming that as a connection told Home
        Assistant every such channel was the same hardware (#1078). See
        `dahua_utils.usable_mac`.

        **And None for a real address that more than one slot reports (#1104).**
        A coax channel has no camera with a MAC of its own, so an XVR fills the
        slot in with the recorder's, which is a perfectly valid address and so
        passed the check above. `connections` is how Home Assistant decides two
        devices are the same hardware, and it allows one device per MAC inside a
        config entry, so every channel after the first was refused:

            Invalid device info ... connections: {('mac', '...')} ...
            are already registered for device ... of the same config entry

        Reported by benloy-debug on a recorder with several coax channels plus
        IP channels: the coax ones shared one MAC and were refused, the IP
        channel had its own and was fine. About 130 errors per startup, and the
        channel devices simply missing.

        Both sides of a collision are dropped, not just the second. Which slot
        was asked first is not evidence about whose camera the address belongs
        to, and a wrong MAC in `connections` is worse than none: it is the field
        that merges devices together. The identifiers are already unique per
        channel, so the device page loses nothing but the MAC row.

        Compared as digits, because the device's own spelling is kept in what
        `usable_mac` returns while Home Assistant normalises before storing, so
        two spellings of one address collide there and not here.
        """
        mac = dahua_utils.usable_mac(self._slot().get("mac"))
        if mac is None:
            return None
        digits = dahua_utils.mac_digits(mac)
        shared = sum(
            1
            for slot in self._remote_devices.values()
            if dahua_utils.mac_digits(dahua_utils.usable_mac((slot or {}).get("mac")))
            == digits
        )
        if shared > 1:
            return None
        return mac

    def get_channel_firmware_version(self):
        """The camera's firmware, or None if the recorder did not say.

        The recorder reports it with the build date appended --
        "3.140.101B000.0.R,2024-11-28" -- and the version alone is what is
        comparable with what every other Dahua device here reports, so the date
        is dropped rather than shown on half the devices and not the others.
        """
        firmware = self._slot().get("firmware") or ""
        version = firmware.split(",")[0].strip()
        return version or None

    def get_channel_protocol(self):
        """How the recorder reaches the camera on this channel, or None.

        Lowercased, as remote_device_protocol returns it: "private" for the
        recorder's own protocol, "onvif" or "general" for a camera attached over
        something else. None where the table did not say, which is a standalone
        camera, a recorder that would not serve the table, or a read that failed.

        Read once at setup beside _channel_model, and settled before the
        platforms are forwarded, so a platform can ask this while building its
        entities.
        """
        return self._channel_protocol

    def get_configured_channel_count(self):
        """How many channels the recorder reports a camera configured on, or None.

        None when nothing was read -- not a recorder, or the read failed -- so
        the sensor is created only where there is a real answer. Counts enabled
        slots: a slot the recorder lists but has switched off is not a camera.
        """
        if not self._remote_devices:
            return None
        return sum(1 for slot in self._remote_devices.values() if slot.get("enabled"))

    def supports_video_color(self, field: str) -> bool:
        """Whether this channel reported this picture adjustment at setup.

        What the number platform creates its entities from. One source of truth,
        because the poll reads the same answer to decide whether to fetch the
        table at all: two copies of this rule drifting apart would either spend
        a request per poll on nothing or leave a slider reading a value nobody
        fetched.
        """
        return field in getattr(self, "_video_color_fields", frozenset())

    def supports_profile_management(self) -> bool:
        """Whether this channel reported a supported Profile Management shape."""
        return bool(getattr(self, "_supports_profile_management", False))

    def supports_profile_schedule(self) -> bool:
        """Whether this channel reported one unambiguous Schedule interval."""
        return getattr(self, "_profile_schedule_times", None) is not None

    def get_profile_schedule_times(self) -> ProfileScheduleTimes | None:
        """Return the last camera-reported Profile Schedule times."""
        return getattr(self, "_profile_schedule_times", None)

    def get_profile_management_mode(self) -> str | None:
        """Return Normal, Full Time Day/Night or Schedule as reported."""
        return getattr(self, "_profile_management_mode", None)

    async def async_set_profile_management_mode(self, option: str) -> None:
        """Set and read back Profile Management for this exact channel."""
        if not self.supports_profile_management():
            raise ConnectionError("Profile Management is not supported on this channel")
        if option not in PROFILE_MANAGEMENT_VALUES_BY_OPTION:
            raise ValueError(f"Unknown profile management option: {option}")
        got = await self.client.async_set_profile_management(self._channel, option)
        if got != option:
            raise ConnectionError(
                f"Profile Management requested {option!r} but read back {got!r}"
            )
        self._profile_management_mode = got

    async def async_set_profile_schedule_times(
        self,
        day_start: datetime_time | None = None,
        night_start: datetime_time | None = None,
    ) -> None:
        """Set and remember both Profile Schedule endpoints atomically."""
        self._profile_schedule_times = (
            await self.client.async_set_profile_schedule_times(
                self._channel, day_start, night_start
            )
        )

    def supports_exposure_anti_flicker(self) -> bool:
        return bool(getattr(self, "_supports_exposure_anti_flicker", False))

    def supports_exposure_mode(self) -> bool:
        return self.get_exposure_mode_transport() is not None

    def get_exposure_mode_transport(self) -> ExposureModeTransport | None:
        """Return the established owner, preferring Profile-aware Mode."""
        if bool(getattr(self, "_supports_exposure_mode", False)):
            return ExposureModeTransport.PROFILE
        if self.supports_image_option("ExposureMode"):
            return ExposureModeTransport.LEGACY
        return None

    def supports_exposure_compensation(self) -> bool:
        return bool(getattr(self, "_supports_exposure_compensation", False))

    def get_active_profile_index(self) -> int | None:
        return active_profile_index(getattr(self, "data", None) or {}, self._channel)

    def get_exposure_anti_flicker(self) -> str | None:
        profile_index = self.get_active_profile_index()
        if profile_index is None:
            return None
        return exposure_anti_flicker_option(
            getattr(self, "data", None) or {}, self._channel, profile_index
        )

    def get_exposure_mode_option(self) -> str | None:
        transport = self.get_exposure_mode_transport()
        data = getattr(self, "data", None) or {}
        if transport is ExposureModeTransport.LEGACY:
            return legacy_exposure_mode_option(data, self._channel)
        if transport is not ExposureModeTransport.PROFILE:
            return None
        profile_index = self.get_active_profile_index()
        if profile_index is None:
            return None
        return exposure_mode_option(data, self._channel, profile_index)

    def get_exposure_mode_options(self) -> tuple[str, ...]:
        transport = self.get_exposure_mode_transport()
        if transport is ExposureModeTransport.LEGACY:
            return LEGACY_EXPOSURE_MODE_OPTIONS
        if transport is not ExposureModeTransport.PROFILE:
            return ()
        profile_index = self.get_active_profile_index()
        if profile_index is None:
            return ()
        return exposure_mode_options(
            getattr(self, "data", None) or {},
            self._channel,
            profile_index,
            anti_flicker_supported=self.supports_exposure_anti_flicker(),
        )

    def get_exposure_compensation(self) -> int | None:
        profile_index = self.get_active_profile_index()
        if profile_index is None:
            return None
        data = getattr(self, "data", None) or {}
        if not exposure_compensation_is_applicable(
            data,
            self._channel,
            profile_index,
        ):
            return None
        return exposure_compensation_value(data, self._channel, profile_index)

    def exposure_compensation_available(self) -> bool:
        """Whether the compensation control is usable for this channel/profile.

        Compensation remains stored while Manual is selected, but is not
        presented as applicable in that mode.
        """
        if not self.supports_exposure_compensation():
            return False
        profile_index = self.get_active_profile_index()
        if profile_index is None:
            return False
        data = getattr(self, "data", None) or {}
        return exposure_compensation_value(
            data, self._channel, profile_index
        ) is not None and exposure_compensation_is_applicable(
            data, self._channel, profile_index
        )

    async def async_set_exposure_anti_flicker(self, option: str) -> None:
        value = EXPOSURE_ANTI_FLICKER_VALUE_BY_OPTION.get(option)
        if value is None:
            return

        mode_data = await self.client.async_get_video_in_mode(fresh=True)
        profile_index = active_profile_index(mode_data, self._channel)
        if profile_index is None:
            raise ConnectionError(
                "The current VideoInMode profile could not be established"
            )
        exposure_data = await self.client.async_get_exposure_anti_flicker_config(
            fresh=True
        )
        if (
            exposure_anti_flicker_option(exposure_data, self._channel, profile_index)
            is None
        ):
            raise ConnectionError(
                "The current VideoInExposure AntiFlicker value could not be established"
            )
        await self.client.async_set_exposure_anti_flicker(
            self._channel, profile_index, value
        )

    async def async_set_exposure_mode(self, option: str) -> None:
        transport = self.get_exposure_mode_transport()
        if transport is ExposureModeTransport.LEGACY:
            value = LEGACY_EXPOSURE_MODE_VALUE_BY_OPTION.get(option)
            if value is None:
                raise ValueError("Unsupported legacy Exposure Mode option")
            options = await self.client.async_get_video_in_options(fresh=True)
            key = f"table.VideoInOptions[{self._channel}].ExposureMode"
            if (
                LEGACY_EXPOSURE_MODE_OPTION_BY_VALUE.get(
                    _exposure_integer(options.get(key))
                )
                is None
            ):
                raise ConnectionError(
                    "The current VideoInOptions ExposureMode could not be established"
                )
            await self.client.async_set_legacy_exposure_mode(self._channel, value)
            return
        if transport is not ExposureModeTransport.PROFILE:
            raise ValueError("Exposure Mode is not supported")

        value = EXPOSURE_MODE_VALUE_BY_OPTION.get(option)
        if value is None:
            raise ValueError("Unsupported Exposure Mode option")

        mode_data = await self.client.async_get_video_in_mode(fresh=True)
        profile_index = active_profile_index(mode_data, self._channel)
        if profile_index is None:
            raise ConnectionError(
                "The current VideoInMode profile could not be established"
            )
        exposure_data = await self.client.async_get_exposure_anti_flicker_config(
            fresh=True
        )
        if exposure_mode_option(exposure_data, self._channel, profile_index) is None:
            raise ConnectionError(
                "The current VideoInExposure Mode value could not be established"
            )

        valid_options = exposure_mode_options(
            exposure_data,
            self._channel,
            profile_index,
            anti_flicker_supported=self.supports_exposure_anti_flicker(),
        )
        if option not in valid_options:
            raise ValueError(
                "Exposure Mode is not valid for the current Anti-Flicker setting"
            )
        await self.client.async_set_exposure_mode(self._channel, profile_index, value)

    async def async_set_exposure_compensation(self, value: int) -> None:
        """Set Compensation exactly on the channel's active profile."""
        if type(value) is not int:
            raise ValueError("Exposure Compensation must be an integer")
        if value < EXPOSURE_COMPENSATION_MIN or value > EXPOSURE_COMPENSATION_MAX:
            raise ValueError("Exposure Compensation value out of range")

        mode_data = await self.client.async_get_video_in_mode(fresh=True)
        profile_index = active_profile_index(mode_data, self._channel)
        if profile_index is None:
            raise ConnectionError(
                "The current VideoInMode profile could not be established"
            )

        exposure_data = await self.client.async_get_exposure_anti_flicker_config(
            fresh=True
        )
        current = exposure_compensation_value(
            exposure_data, self._channel, profile_index
        )
        if current is None:
            raise ConnectionError(
                "The current VideoInExposure Compensation value could not be established"
            )
        current_mode = exposure_mode_value(exposure_data, self._channel, profile_index)
        mode_key = f"table.VideoInExposure[{self._channel}][{profile_index}].Mode"
        if current_mode is None and (
            bool(getattr(self, "_supports_exposure_mode", False))
            or mode_key in exposure_data
        ):
            raise ConnectionError(
                "The current VideoInExposure Mode could not be established"
            )
        if not exposure_compensation_is_applicable(
            exposure_data, self._channel, profile_index
        ):
            raise ValueError(
                "Exposure Compensation is unavailable for the current Exposure Mode"
            )
        await self.client.async_set_exposure_compensation(
            self._channel, profile_index, value
        )

    def supports_audio_control(self, config_name: str) -> bool:
        """Whether the device reported a verified owner for this control."""
        return self.audio_control_owner(config_name) is not None

    def audio_control_owner(self, config_name: str) -> int | None:
        """Return the exact row established by this control's capability probe."""
        return (getattr(self, "_audio_control_owners", None) or {}).get(config_name)

    def supports_audio_input_volume(self) -> bool:
        return self.supports_audio_control("microphone_volume")

    def supports_audio_output_volume(self) -> bool:
        return self.supports_audio_control("speaker_volume")

    def supports_audio_in_denoise(self) -> bool:
        return self.supports_audio_control("noise_filter")

    def supports_video_image_control(self, field: str) -> bool:
        """Whether this channel reported the requested image-control field."""
        return field in getattr(self, "_video_image_control_fields", frozenset())

    def video_image_control_table(self) -> str:
        """Which table this channel reported its image controls in.

        A plain attribute read, so the class default is the only thing holding
        the answer for a coordinator built without `__init__` -- which is how
        much of the suite and every `object.__new__` path builds one. A
        `getattr` fallback here would answer correctly with the class default
        deleted, which is a second copy of the same decision and hides the loss
        of the first.
        """
        return self._video_image_control_table

    async def async_set_video_image_control(self, field: str, value: bool):
        """Write one image control back to the table it was read from."""
        return await self.client.async_set_video_image_control(
            self.get_channel(),
            field,
            value,
            self.video_image_control_table(),
        )

    def supports_image_options(self) -> bool:
        """Whether this channel reported any VideoInOptions control.

        Not on an indoor monitor without a camera, for the same reason
        `supports_day_night_color` excludes it: the monitor answers the table
        for an image it does not have.
        """
        return bool(self._image_option_fields) and not (
            self.is_indoor_monitor_without_video()
        )

    def supports_image_option(self, field: str) -> bool:
        """Whether this channel reported this VideoInOptions control."""
        return field in getattr(self, "_image_option_fields", frozenset()) and not (
            self.is_indoor_monitor_without_video()
        )

    def reads_video_widget(self) -> bool:
        """Whether the poll should read VideoWidget for this channel.

        Either family that reads it may be the reason: the overlay visibility
        switches or the custom-title text field. The precise gates below are
        what the poll uses, so a device with text on and only an overlay field
        present does not fetch a table for a field no entity reads.
        """
        return self.reads_video_widget_overlay() or self.reads_custom_title()

    def reads_video_widget_overlay(self) -> bool:
        """Whether a supported overlay visibility switch has a reader."""
        return bool(
            self._video_widget_fields.intersection(VIDEO_WIDGET_OVERLAY_FIELDS)
        ) and not (self.is_indoor_monitor_without_video())

    def reads_custom_title(self) -> bool:
        """Whether the custom-title text field has a reader."""
        return CUSTOM_TITLE_TEXT_FIELD in self._video_widget_fields and not (
            self.is_indoor_monitor_without_video()
        )

    def get_image_option(self, field: str):
        """One VideoInOptions field for this channel, as the device spells it."""
        return (getattr(self, "data", None) or {}).get(
            "table.VideoInOptions[{0}].{1}".format(self.get_channel(), field)
        )

    def get_wide_dynamic_range_option(self) -> str | None:
        """The WDR select's current word, or None if the device said something
        this mapping does not cover."""
        raw = self.get_image_option("WideDynamicRangeMode")
        if raw is None:
            return None
        return WIDE_DYNAMIC_RANGE_OPTIONS.get(str(raw).strip())

    def get_wide_dynamic_range_level(self) -> int | None:
        """The WDR level the device holds, or None.

        The caller writes 0 for Off because mode 0 alone is ignored while the
        level stays at 50 -- Intelbras measured that on both cameras it
        validated. Reading is all this method does.
        """
        try:
            return int(self.get_image_option("WideDynamicRange"))
        except (TypeError, ValueError):
            return None

    def supports_video_widget_overlay(self, field: str) -> bool:
        """Whether this channel reported an overlay visibility field.

        Not on an indoor monitor without a camera: it has no video to burn an
        overlay into, so a VTH that answers the table for its screen would
        otherwise get controls that change nothing. `reads_video_widget_overlay`
        is the same rule for the poll, so the two cannot drift.
        """
        return field in self._video_widget_fields and self.reads_video_widget_overlay()

    def is_video_widget_overlay_on(self, field: str) -> bool | None:
        """Whether an overlay is visible, or None if the poll has no usable value.

        None rather than False so a channel whose table read failed does not
        report an overlay as hidden; the switch also gates `available` on it.
        A present value this mapping does not recognise is None for the same
        reason: `get_video_image_control` reads its booleans the same way, and
        a guessed "off" is worse than an unavailable switch.
        """
        raw = (getattr(self, "data", None) or {}).get(
            "table.VideoWidget[{0}].{1}".format(self.get_channel(), field)
        )
        if raw is None:
            return None
        return {"true": True, "false": False}.get(str(raw).strip().lower())

    async def async_set_video_widget_overlay(self, field: str, enabled: bool):
        """Show or hide one VideoWidget overlay on this channel."""
        return await self.client.async_set_video_widget_overlay(
            self.get_channel(), field, enabled
        )

    def supports_channel_title(self) -> bool:
        """Whether this channel reported ChannelTitle[ch].Name.

        Not on an indoor monitor without a camera: it has no picture of its own
        to label, even where the table names its screen.
        """
        return self._supports_channel_title and not (
            self.is_indoor_monitor_without_video()
        )

    def get_channel_title(self) -> str | None:
        """This channel's title, or None when the poll has not read one.

        An empty title is ""; a missing row is None, so the entity can show
        unavailable rather than an invented blank title.
        """
        # By name, not by searching: the entity reads this twice on every state
        # write, and the table holds everything the poll read (#1294).
        title = (getattr(self, "data", None) or {}).get(
            CHANNEL_TITLE_KEY.format(self.get_channel())
        )
        return None if title is None else str(title).strip()

    def supports_custom_title(self) -> bool:
        """Whether this channel reported the custom title's text field."""
        return CUSTOM_TITLE_TEXT_FIELD in self._video_widget_fields and (
            self.reads_custom_title()
        )

    def get_custom_title(self) -> str | None:
        """This channel's custom title, or None when the poll has not read one.

        The devices spell an empty title as `none` or `||`, and either means
        the same thing to the text field: no title. A value that is neither is
        returned as the camera stores it.
        """
        raw = (getattr(self, "data", None) or {}).get(
            "table.VideoWidget[{0}].{1}".format(
                self.get_channel(), CUSTOM_TITLE_TEXT_FIELD
            )
        )
        if raw is None:
            return None
        text = str(raw)
        return "" if text.strip().lower() in {"none", "||"} else text

    async def async_set_channel_title(self, title: str):
        """Write this channel's title (ChannelTitle[ch].Name)."""
        return await self.client.async_set_service_set_channel_title(
            self.get_channel(), title, ""
        )

    async def async_set_custom_title(self, title: str):
        """Write this channel's custom title (CustomTitle[1].Text)."""
        return await self.client.async_set_service_set_text_overlay(
            self.get_channel(), 1, title
        )

    # Which region's sensitivity and threshold are exposed, of the four the
    # recorder's own UI offers.
    #
    # One, deliberately. Four regions times two fields times twelve channels is
    # ninety-six entities on one recorder, for a feature whose evidence is that
    # five channels have region 1 tuned and none has ever used regions 2 to 4.
    # Region 1 is also the one every channel has and the one the UI opens on.
    MOTION_REGION = 0

    def motion_region_key(self, field: str) -> str:
        """Where this channel's region 1 sensitivity or threshold lives."""
        return "table.MotionDetect[{0}].MotionDetectWindow[{1}].{2}".format(
            self._channel, self.MOTION_REGION, field
        )

    def get_motion_region_value(self, field: str):
        """This channel's region 1 `Sensitive` or `Threshold`, or None.

        Measured on a DHI-NVR5464-16P-EI, whose own web UI offers both as 0 to
        100 and writes them straight into these fields: setting Channel 1's
        sensitivity to 100 in the UI put 100 into
        `MotionDetect[0].MotionDetectWindow[0].Sensitive`, so the displayed
        scale and the stored field are the same number.
        """
        value = (getattr(self, "data", None) or {}).get(self.motion_region_key(field))
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def supports_motion_region(self, field: str) -> bool:
        """Whether this device reports region 1 at all.

        Judged on the key rather than on the device class, because the two
        kinds really differ: a recorder channel carries
        `MotionDetectWindow[0..3]`, and a VTO2000A carries none at all and has
        only the whole-channel `Level` (#1115). A slider for a field the device
        does not have would read unknown for ever.
        """
        return self.motion_region_key(field) in (getattr(self, "data", None) or {})

    def supports_vth_phone_setting(self, field: str) -> bool:
        """Whether this monitor reported this call setting at setup (#949).

        What the do-not-disturb switch and the volume numbers are created
        from. One source of truth, because the poll reads the same answer to
        decide whether to fetch the table: two copies of the rule drifting
        apart would either spend a request per poll on nothing, or leave an
        entity reading a value nobody fetched.
        """
        return field in getattr(self, "_vth_phone_fields", frozenset())

    def get_vth_phone_number(self, field: str):
        """One of a monitor's volumes, or None if the poll has not got it.

        Separate from the flag below because the device answers these as
        plain integers and the flag as a boolean, and the flat shape makes
        every value a string, so each needs its own conversion.
        """
        raw = self.data.get("table.{0}.{1}".format(VTH_PHONE_TABLE, field))
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def get_vth_phone_flag(self, field: str):
        """One of a monitor's boolean call settings, or None.

        `"true"` compared as a string, because a CGI response is flat text and
        `flatten_rpc2_config` reshapes RPC2's JSON into the identical flat
        keys, so a real boolean arrives here as the word.
        """
        raw = self.data.get("table.{0}.{1}".format(VTH_PHONE_TABLE, field))
        if raw is None:
            return None
        return {"true": True, "false": False}.get(str(raw).strip().lower())

    def get_video_color(self, field: str):
        """A numeric picture adjustment for this channel's general profile.

        Read from the poll's VideoColor table by the image-adjustment number
        entities.
        """
        raw = self.data.get(
            "table.VideoColor[{0}][0].{1}".format(self.get_channel(), field)
        )
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def get_video_image_control(self, field: str) -> bool | int | None:
        """Read a reported image-control field from this channel's latest poll."""
        raw = self.data.get(
            f"table.{self.video_image_control_table()}[{self.get_channel()}].{field}"
        )
        if raw is None:
            return None
        if field in {"Flip", "Mirror"}:
            return {"true": True, "false": False}.get(str(raw).strip().lower())
        if field == "Rotate90":
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None
        return None

    def get_video_color_style(self) -> str | None:
        """The supported Style option for this channel's active profile."""
        profile_index = self.get_active_profile_index()
        if profile_index is None:
            return None
        return video_color_style_option(self.data, self._channel, profile_index)

    async def async_set_video_color_style(self, option: str) -> None:
        """Set Style on the freshly resolved active profile and verify readback."""
        value = VIDEO_COLOR_STYLE_VALUE_BY_OPTION.get(option)
        if value is None:
            return

        mode_data = await self.client.async_get_video_in_mode(fresh=True)
        profile_index = active_profile_index(mode_data, self._channel)
        if profile_index is None:
            raise ConnectionError(
                "The current VideoInMode profile could not be established"
            )
        color_data = await self.client.async_get_video_color(fresh=True)
        if video_color_style_option(color_data, self._channel, profile_index) is None:
            raise ConnectionError(
                "The current VideoColor Style value could not be established"
            )

        await self.client.async_set_video_color_style(
            self._channel, profile_index, value
        )
        readback = await self.client.async_get_video_color(fresh=True)
        if video_color_style_option(readback, self._channel, profile_index) != option:
            raise ConnectionError("VideoColor Style write did not apply")

    async def _async_retry_device_class(self) -> None:
        """Ask again for a device class the device did not answer.

        Called from the poll while `_device_class_unanswered`, which is set only
        when the setup probe failed without an HTTP status. A device that
        answered -- including one that answered "I do not serve this" with a 400
        or a 404 -- never reaches here, so the ordinary case costs nothing.

        Cheap while it does run: the read is `magicBox.cgi?action=getDeviceClass`
        through the shared read cache, so a recorder's channels polling together
        make one request between them.

        **What this does not do is rebuild the entity set.** The disk and
        configured-channel sensors are decided in the one-time block from
        `is_recorder_host()`, and platforms are forwarded once, so a class that
        arrives on the fourth poll corrects the behaviour that is re-decided
        every cycle -- which IVS table is read, which deterrence path a write
        takes -- and not which entities exist. That needs a reload, which the
        log line says. Offering half the recovery beats offering none, and
        rebuilding platforms from a poll is not something to attempt here.
        """
        try:
            answered = await self.client.async_get_device_class()
        except PROBE_FAILED as probe_error:
            if getattr(probe_error, "status", None) is not None:
                # It came back and said it does not serve this. That settles the
                # question the same way a refusal at setup would, so stop asking
                # rather than paying for it on every poll for the life of the
                # entry, and record the reason it finally gave.
                self._device_class_unanswered = False
                self._note_probe_refusal("device_class", probe_error)
                return
            # Still not answering. Nothing is logged: this runs every poll for
            # as long as it lasts, and a device that is unreachable is already
            # saying so through the failure count and its repair card.
            return

        # It answered, whatever it said, so the question is settled either way.
        self._device_class_unanswered = False
        if not answered or answered == self._device_class:
            return
        self._device_class = answered
        _LOGGER.info(
            "%s did not answer what kind of device it is at setup and has now "
            "said %s. The behaviour that is decided per poll follows it from "
            "here; the entities that are decided once at setup, such as a "
            "recorder's disk sensors, need the entry reloaded",
            self._address,
            answered,
        )

    def reported_device_class(self) -> str:
        """The class the device itself answered, folded, or "" if it did not answer.

        Only its own answer: unlike is_doorbell, no model-name list stands in for
        it, so callers that need certainty about what the device is can tell
        "it said so" from "its model looks like it".
        """
        device_class = getattr(self, "_device_class", "")
        return device_class.strip().upper() if isinstance(device_class, str) else ""

    def is_indoor_monitor(self) -> bool:
        """Whether the device says it is an indoor monitor (VTH).

        Only its own answer counts. No VTH has ever been recognised by model name
        here, and the class is only "VTH" when the RPC2 identity said so.
        """
        device_class = getattr(self, "_device_class", "")
        return isinstance(device_class, str) and device_class.strip().upper() == "VTH"

    def is_indoor_monitor_without_video(self) -> bool:
        """Whether this is an indoor monitor (VTH) that says it has no camera.

        Such a device got the same set of camera entities as any other, for a
        camera it does not have: a VTH2421F-P has none, and says so in its own
        RemoteDevice entry (SupportVideo false). Some indoor monitors do have one, so the
        class alone does not decide this; the device's own answer does, and no
        answer leaves the cameras where they were.

        Both halves come from the RPC2 identity a VTH is given when it has no
        magicBox CGI, so nothing else can reach this.
        """
        device_class = getattr(self, "_device_class", "")
        if not isinstance(device_class, str) or device_class.strip().upper() != "VTH":
            return False
        own_video = getattr(self.client, "vth_own_video", None)
        return own_video is not None and own_video() is False

    def uses_recorder_deterrence(self) -> bool:
        """Use reported host class, falling back to legacy routing if unavailable."""
        device_class = getattr(self, "_device_class", "")
        if isinstance(device_class, str) and device_class.strip():
            return self.is_recorder_host()
        return self.is_nvr_channel()

    def get_siren_detection_sources(self) -> list[str]:
        """Describe the evidence and failed checks used by supports_siren."""
        sources = list(getattr(self, "_siren_detection_sources", []))
        if getattr(self, "_manual_siren", False) and not self.is_doorbell():
            sources.append("Manual override: manual_siren=true")
        m = self.model.upper()
        if "AS-PV" in m:
            sources.append("Model fallback: contains AS-PV")
        if "L46N" in m:
            sources.append("Model fallback: contains L46N")
        if m.startswith("W452ASD"):
            sources.append("Model fallback: starts with W452ASD")
        if "TPC-BF1241" in m:
            sources.append("Model fallback: contains TPC-BF1241")
        if sources:
            return sources
        failures = list(getattr(self, "_siren_detection_failures", []))
        if not failures:
            failures.append(
                "Automatic detection has not run or evidence is unavailable"
            )
        failures.append("Model fallback: no matching siren model")
        failures.append(
            "Manual override: excluded for doorbell"
            if getattr(self, "_manual_siren", False) and self.is_doorbell()
            else "Manual override: disabled"
        )
        return failures

    def get_security_light_detection_sources(self) -> list[str]:
        """Describe the evidence and failed checks used by supports_security_light."""
        sources = list(getattr(self, "_security_light_detection_sources", []))
        if getattr(self, "_manual_security_light", False) and not self.is_doorbell():
            sources.append("Manual override: manual_security_light=true")
        m = self.model.upper()
        if "AS-PV" in m:
            sources.append("Model fallback: contains AS-PV")
        if m in {"AD410", "DB61I"}:
            sources.append(f"Model fallback: {m}")
        if m.startswith("IP8M-2796E"):
            sources.append("Model fallback: starts with IP8M-2796E")
        if m.startswith("IPC-COLOR4M-TZ"):
            sources.append("Model fallback: starts with IPC-COLOR4M-TZ")
        if m.startswith("PTZ3E10X-T180"):
            sources.append("Model fallback: starts with PTZ3E10X-T180")
        if sources:
            return sources
        failures = list(getattr(self, "_security_light_detection_failures", []))
        if not failures:
            failures.append(
                "Automatic detection has not run or evidence is unavailable"
            )
        failures.append("Model fallback: no matching security-light model")
        failures.append(
            "Manual override: excluded for doorbell"
            if getattr(self, "_manual_security_light", False) and self.is_doorbell()
            else "Manual override: disabled"
        )
        return failures

    def get_siren_detection_failures(self) -> list[str]:
        """Every siren check that did not pass, whether or not one did.

        The sources readers above answer "why has my camera no siren?" and
        return the failures only when there is no evidence at all. This
        answers the mirror of that, which #942 is: the AD410 claims a siren
        through `AudioFileManager.SirenFileManager.Support=true` and then
        refuses `CoaxialControlIO.control` with "Method not found", so the
        entity is created and cannot work.

        On that device the ProductDefinition source exists, so the getCaps
        reason beside it was suppressed for being a failure in a list that had
        a success. That reason is the one thing that separates a device whose
        `CoaxialControlIO` is absent from one that answers and simply does not
        list speaker control, and the two want different fixes. Unconditional
        here for exactly that reason: a failure matters most when something
        else succeeded.

        Reasons only, never device data, which is the rule the two
        `*_failure_reason` parsers in deterrence.py already follow.
        """
        return list(getattr(self, "_siren_detection_failures", []))

    def get_security_light_detection_failures(self) -> list[str]:
        """Every security-light check that did not pass, whether or not one did.

        The siren's twin above. The getCaps handler writes its reason into
        both lists, so a device that refuses that call is as invisible on this
        side as on the other.
        """
        return list(getattr(self, "_security_light_detection_failures", []))

    def supports_siren(self) -> bool:
        """
        Returns true if this camera has a siren. For example, the IPC-HDW3849HP-AS-PV does
        https://dahuawiki.com/Template:NameConvention
        """
        m = self.model.upper()
        return (
            getattr(self, "_supports_rpc2_siren", False)
            or (getattr(self, "_manual_siren", False) and not self.is_doorbell())
            or self.uses_rpc2_deterrence(2)
            or "AS-PV" in m
            or "L46N" in m
            or m.startswith("W452ASD")
            or "TPC-BF1241" in m
        )

    def supports_nvr_active_deterrence(self) -> bool:
        """Return whether NVR active-deterrence entities were explicitly enabled."""
        return self._nvr_active_deterrence

    def supports_security_light(self) -> bool:
        """
        Returns true if this camera has the red/blue flashing security light feature.  For example, the
        IPC-HDW3849HP-AS-PV does https://dahuawiki.com/Template:NameConvention
        Addressed issue https://github.com/rroller/dahua/pull/405
        """
        m = self.model.upper()
        return (
            getattr(self, "_supports_rpc2_security_light", False)
            or (
                getattr(self, "_manual_security_light", False)
                and not self.is_doorbell()
            )
            or self.uses_rpc2_deterrence(1)
            or "AS-PV" in m
            or m == "AD410"
            or m == "DB61I"
            or m.startswith("IP8M-2796E")
            # Verified on two IPC-Color4M-TZ cameras: Type=1 drives the
            # alternating red/blue active-deterrence LEDs, despite the CGI
            # status field calling the output WhiteLight.
            or m.startswith("IPC-COLOR4M-TZ")
            # Both sensor channels alias one shared warning-light circuit.
            # Keep a CGI fallback when the RPC2 capability probe is unavailable.
            or m.startswith("PTZ3E10X-T180")
        )

    def is_doorbell(self) -> bool:
        """Returns true if this is a doorbell (VTO)

        The device's own answer first, then the model-name list. Measured on a
        VTO2000A, which reports `class=VTO`, and on a DHI-NVR5464-16P-EI, which
        reports `class=NVR`.

        Deliberately additive. A device that answers `VTO` is one, whatever its
        model string says, which is what the list of prefixes below keeps
        failing to cover for rebadges (#690). But a device that answers
        something else, or does not answer at all, still gets the list, and a
        wrong negative would take every doorbell entity away from people who
        have them today.

        `DB` is the second answer that means doorbell, measured by @phabibjr
        on a DH-DB6I in #1131: HTTP 200, `class=DB`, not `VTO`. So the Amcrest
        and Imou family names itself too, and it names itself something the
        VTO check alone does not recognise. Additive for the same reason as
        above: it can only make a device a doorbell, never stop one being one.
        """
        if getattr(self, "_device_class", "") in ("VTO", "DB"):
            return True
        m = self.model.upper()
        return (
            m.startswith(("VTO", "DH-VTO", "DHI-VTO", "DH_VTO", "DHI_VTO"))
            or "-VTO" in m
            or "_VTO" in m
            or self.is_amcrest_doorbell()
            or self.is_empiretech_doorbell()
            or self.is_avaloidgoliath_doorbell()
        )

    def is_amcrest_doorbell(self) -> bool:
        """Returns true if this is an Amcrest doorbell - IMOU DB61i is identical

        The `DB6` family is matched as a prefix and also after a vendor prefix,
        which is the same shape `is_doorbell` already allows for VTO: a rebadge
        reports `DH-DB6I` rather than `DB6I`, and a prefix test alone takes
        every doorbell entity away from it.

        Reported and verified on hardware by @phabibjr in #1131: a DH-DB6I on
        firmware 1.000.020000000.9.R, where the four doorbell sensors never
        appeared and the button press was doing nothing, and where making this
        match brought them back and lit `button_pressed` for about 5 seconds.

        This gates more than those sensors. The illuminator light, the security
        light select and one poll read are all behind it, so a device that
        falls through here loses all of them silently. Deliberately not
        extended to `AD`: two letters that short appear inside unrelated model
        strings, and nothing has been measured for a vendor-prefixed one.
        """
        m = self.model.upper()
        return m.startswith(("AD", "DB6")) or "-DB6" in m or "_DB6" in m

    def is_empiretech_doorbell(self) -> bool:
        """Returns true if this is an EmpireTech doorbell"""
        return self.model.upper().startswith("DB2X")

    def is_avaloidgoliath_doorbell(self) -> bool:
        """Returns true if this is an Avaloid Goliath doorbell"""
        return self.model.upper().startswith("AV-V")

    def is_flood_light(self) -> bool:
        """Returns true if this camera is an floodlight camera (eg.ASH26-W)"""
        m = self.model.upper()
        return (
            m.startswith("ASH26")
            or "L26N" in m
            or "L46N" in m
            or m.startswith("V261LC")
            or m.startswith("W452ASD")
        )

    def supports_infrared_light(self) -> bool:
        """Return whether this channel has an infrared light.

        Banked `Lighting_V2` emitter declarations decide first, falling back to
        the legacy model-name exclusions (`-AS-PV`, `-AS-NI`, `LED-S2`) when the
        table names no banked emitters.
        """
        if not self._supports_lighting:
            return False
        if self.is_indoor_monitor_without_video():
            # A VTH5221D answers the Lighting table with exactly one key,
            # `Mode=Off`, and no light bank at all -- so the probe above reads
            # "this channel has an infrared light" from a table that is there
            # rather than from an emitter that is there. A camera on the same
            # recorder returns Mode, Correction, Sensitive and MiddleLight.
            #
            # The device has already said it has no camera, in its own
            # RemoteDevice entry, and every other camera capability is gated on
            # that answer. These two were the last ones that were not, so an
            # indoor monitor kept an Infrared light and an Infrared Mode select
            # and nothing else.
            #
            # Here rather than in light.py and select.py because the poll reads
            # the same rule: this also stops `async_get_config_lighting` being
            # fetched every scan interval for the life of the entry.
            #
            # Judged on `is_indoor_monitor_without_video` and not on the class,
            # because some indoor monitors do have a camera and this says
            # nothing about those.
            return False
        declared = self._declared_infrared_emitter()
        if declared is not None:
            return declared
        return (
            "-AS-PV" not in self.model
            and "-AS-NI" not in self.model
            and "LED-S2" not in self.model
        )  # IPC-HFW2439SP-SA-LED-S2 also has no infrared light

    def _note_lighting_v2_table(self, table: dict) -> None:
        """Remember emitter and profile facts observed in a Lighting_V2 reply.

        What a reply shows is kept, and what one leaves out takes nothing back.
        Devices answer 200 with no body, and the table is host-wide, so a reply
        can hold other channels and not this one, or part of this one. The
        emitter is still fitted. Forgetting it then would stop a select-only
        setup from ever asking again, because this memory is what keeps that
        read going. A reload starts from nothing.
        """
        if not table:
            return
        self._lighting_v2_profiles |= self._parse_lighting_v2_profiles(table)
        declared = self._parse_declared_infrared_emitter(table)
        if declared is not None and not self._lighting_v2_declared_infrared:
            self._lighting_v2_declared_infrared = declared

    def _parse_lighting_v2_profiles(self, data: dict | None) -> frozenset:
        """The profiles one Lighting_V2 reply has rows for on this channel."""
        prefix = f"table.Lighting_V2[{self._channel}]["
        return frozenset(
            key[len(prefix) :].split("]", 1)[0]
            for key in data or {}
            if key.startswith(prefix)
        )

    def _lighting_v2_has_other_profiles(self) -> bool:
        """Whether this channel has Lighting_V2 rows outside profile 0."""
        held = self._parse_lighting_v2_profiles(getattr(self, "data", None))
        return bool((self._lighting_v2_profiles | held) - {"0"})

    def _infrared_mode_select_reads_lighting(self) -> bool:
        """Whether the Infrared Mode select alone needs the lighting tables.

        Only where this channel's own `Lighting_V2` declared a banked infrared
        emitter, which the setup probe has already found out. Asking
        `supports_infrared_light()` instead would read both tables on every
        model the name list does not exclude, for as long as Select is enabled.
        """
        return (
            self._wanted_by(SELECT)
            and self._declared_infrared_emitter() is True
            and self.supports_infrared_light()
        )

    def _declared_infrared_emitter(self) -> bool | None:
        """Whether this channel's Lighting_V2 emitters include infrared.

        Returns True when at least one banked `InfraredLight` row is declared
        in any profile of this channel, False when banked emitters are listed
        without `InfraredLight`, and None when no banked emitters are named
        (so the caller falls back to the model-name exclusion list).

        Measured on two Smart Dual Light `-AS-PV` cameras
        (`DH-IPC-HDW3549H-AS-PV` and `DH-IPC-HFW3549T1-AS-PV`, firmware
        `3.140.0000000.39.R,build:2025-07-18`): `Lighting_V2[0][0]` declares
        `[0] InfraredLight` with `MiddleLight[0].Light=50`, `[1] WhiteLight`
        with `NearLight[0].Light=50`, and `[2] AIMixLight` (agreeing with
        `devVideoInput.getCapsEx` `LightTypeComplex: ["InfraredLight",
        "WhiteLight", "AIMixLight"]`). Night-time tests confirmed profile 0 is
        the live row and `Lighting_V2` drives the physical IR LED under
        `InfraredMode`, while #1274 refuses `Manual`/`Off` writes under `AIMode`.

        On the negative side (#1094), an `IPC-Color4K-X` has no infrared
        emitter, matches none of the excluded model strings, and reports on
        two firmwares (2.840...28.R and 35.R) one row `LightType=WhiteLight`
        with `NearLight` and `FarLight` banks and no `InfraredLight` row at all
        (`getCapsEx` `LightTypeComplex: ["WhiteLight"]`).

        **Believed only where the table names a real emitter.** A row counts
        when it is `InfraredLight` or `WhiteLight` and carries a brightness
        bank. Measured on a DHI-NVR5464-16P-EI against `LightTypeComplex`,
        that test agreed on all 36 such rows, while `LightType` alone names
        stubs for emitters that are not fitted (see `_declares_a_white_light`).
        `AIMixLight` is excluded: it is the Smart Dual Light composite, has no
        bank of its own and says nothing about which emitters exist.

        So a device that names no lights, or only stub or composite rows,
        returns None and keeps the model-name answer it has always had. That is
        not the same rule as the white light's, which withdraws on any named
        row: infrared presence or absence is only believed from a table that
        demonstrably lists the emitters that are there.

        **Every profile of the channel, not the first.** The table is
        `[channel][profile][light]`, and a profile lists the lights it uses.
        A channel whose profile 0 holds only the white emitter and whose
        profile 1 holds the infrared one has an infrared emitter, and
        `infrared_v2_row` finds and drives that row whenever profile 1 is the
        live one. So the rows are taken from the keys that are there, whatever
        their profile or index, and one banked infrared row anywhere in the
        channel keeps the controls.

        **An emitter once seen stays declared**, whatever the reply held now
        leaves out: see `_note_lighting_v2_table`. Whether it can be written to
        at the moment is `infrared_has_usable_row`'s question.
        """
        if self._lighting_v2_declared_infrared:
            return True
        parsed = self._parse_declared_infrared_emitter(getattr(self, "data", None))
        if parsed is not None:
            return parsed
        return self._lighting_v2_declared_infrared

    def _parse_declared_infrared_emitter(self, data: dict | None) -> bool | None:
        """Scan one data dict for banked InfraredLight / WhiteLight emitters."""
        if not data:
            return None
        prefix = "table.Lighting_V2[{0}][".format(self._channel)
        emitters = set()
        for key, light in data.items():
            if light not in (INFRARED_LIGHT, WHITE_LIGHT):
                continue
            if not key.startswith(prefix) or not key.endswith("].LightType"):
                continue
            row = key[: -len("LightType")]
            if any(
                "{0}{1}[0].Light".format(row, bank) in data
                for bank in LIGHT_BRIGHTNESS_BANKS
            ):
                emitters.add(light)
        if not emitters:
            return None
        return INFRARED_LIGHT in emitters

    def supports_floodlightmode(self) -> bool:
        """Returns true if this camera supports floodlight mode"""
        return "W452ASD" in self.model.upper() or "L46N" in self.model.upper()

    def supports_illuminator(self) -> bool:
        """
        Returns true if this camera has an illuminator (white light for color cameras).  For example, the
        IPC-HDW3849HP-AS-PV does
        """
        if self.model.upper().startswith("IPC-COLOR4M-TZ"):
            return self._supports_lighting_scheme_illuminator and any(
                self.data.get(
                    "table.Lighting_V2[{0}][{1}][{2}].LightType".format(
                        self._channel, profile, index
                    )
                )
                == WHITE_LIGHT
                for profile in range(9)
                for index in range(MAX_LIGHTING_V2_LIGHTS)
            )
        if self.is_amcrest_doorbell() or self.is_flood_light():
            return False
        if "table.Lighting_V2[{0}][0][0].Mode".format(self._channel) not in self.data:
            return False
        return self._declares_a_white_light()

    def _declares_a_white_light(self) -> bool:
        """Whether this channel reports a white emitter, if it says at all.

        Having a Lighting_V2 row only says the camera has *a* light. #540 is
        an IPC-HDW2831T-AS-S2, which has no white light at all: its single
        emitter is infrared, so the Illuminator entity drove the night vision
        LED and the camera's own UI calls that control Illuminator too, which
        is how it went unnoticed.

        The same check already existed for one model, behind a name prefix.
        This is it applied to whatever the device says, which is the fourth
        time a capability here turns out to be gated on a model string when
        the device was willing to answer the question (#570, #676, #690).

        A device that names no LightType keeps exactly the behaviour it has
        always had. Older firmware does not report them, and withdrawing an
        entity on silence would take the light away from everyone who has one
        working. Only a device that lists its emitters and names no white one
        loses it, which is the only case where we know it was wrong.

        **A named white row is not enough either, and that is #1094.** A row
        can name `WhiteLight` for an emitter the camera does not have.
        Measured on a DHI-NVR5464-16P-EI whose owner could say which channels
        are physically fitted with one, and only two channels of twelve report
        a white row at all:

            ch 1   no white light fitted     3 fields, no brightness bank
                     LightType, Mode, PercentOfMaxBrightness
            ch 11  white light fitted        9 fields, NearLight and FarLight

        The tell is the **brightness bank**, and specifically that rather than
        any brightness-shaped field: the phantom row carries
        `PercentOfMaxBrightness` too, so reading that as evidence of an emitter
        is the same mistake one layer down.

        On the phantom the entity is not merely decorative, it raises.
        `illuminator_brightness_bank` falls back to `MiddleLight` when a device
        names none, so turning it on composes a key the row has never had and
        the recorder refuses the whole write:

            setConfig&Lighting_V2[1][0][1].Mode=Manual
                     &Lighting_V2[1][0][1].MiddleLight[0].Light=100
              -> declined the write: Error

        Only a row that names white **and** names a bank is believed. A device
        that names no emitters at all is still left alone, as above.
        """
        key = "table.Lighting_V2[{0}][0][{1}].LightType"
        declared = [
            (index, self.data.get(key.format(self._channel, index)))
            for index in range(MAX_LIGHTING_V2_LIGHTS)
        ]
        named = [(index, light) for index, light in declared if light is not None]
        if not named:
            return True
        return any(
            light == WHITE_LIGHT and self._names_a_brightness_bank(index)
            for index, light in named
        )

    def _names_a_brightness_bank(self, index: int) -> bool:
        """Whether this Lighting_V2 row carries a brightness bank at all.

        The same three banks `illuminator_brightness_bank` chooses between, so
        the question asked here is exactly the one the write will ask: a row
        with none of them is one whose write cannot be composed.
        """
        return any(
            "table.Lighting_V2[{0}][0][{1}].{2}[0].Light".format(
                self._channel, index, bank
            )
            in self.data
            for bank in LIGHT_BRIGHTNESS_BANKS
        )

    async def _async_probe_lighting_schemes(self) -> bool:
        """Require a readable scene table and the channel's reported mode list."""
        try:
            # A successful override probe already established this table's
            # shape. Otherwise check it independently before the three-call
            # mode-capability query, so unsupported channels stop after one read.
            if not self.uses_channel_scoped_illuminator():
                await self.client.async_get_channel_lighting_scheme(self._channel)
            schemes = await self.client.async_get_lighting_schemes(self._channel)
        except Exception as probe_error:  # pylint: disable=broad-except
            self._note_probe_refusal("lighting_schemes", probe_error)
            return False
        self._note_probe_answered("lighting_schemes")
        self._lighting_schemes = schemes or None
        return self.supports_lighting_schemes()

    async def _async_retry_lighting_schemes(self) -> bool:
        already = self.supports_lighting_schemes()
        return await self._async_probe_lighting_schemes() and not already

    async def _async_fetch_channel_lighting_scheme(self) -> dict:
        """Keep only this channel's previous scene modes if its read fails."""
        try:
            scenes = await self.client.async_get_channel_lighting_scheme(self._channel)
            self._lighting_scheme_carried = False
            return scenes
        except Exception:
            self._lighting_scheme_carried = True
            _LOGGER.debug("Could not read channel illumination modes", exc_info=True)
            prefix = "table.LightingScheme[%d][" % self._channel
            return {
                key: value
                for key, value in (self.data or {}).items()
                if key.startswith(prefix)
            }

    def supports_lighting_schemes(self) -> bool:
        """Whether this channel named any illumination modes it can be put in.

        Split from the getter so the platform gate keeps the `supports_`
        prefix every other capability question here uses. That is not
        cosmetic: `test_setup_doubles_answer_every_capability` finds setup
        doubles by that prefix, and a capability named outside it is added
        without any of them being told.
        """
        return bool(self._lighting_schemes)

    def get_lighting_schemes(self) -> list[str] | None:
        """The illumination modes this channel offers, or None where it has none.

        The device's own spellings, so callers write back exactly what was
        read. `AIMode` is what the web interface calls Smart Dual Light.
        """
        return self._lighting_schemes

    def get_lighting_scheme(self) -> str | None:
        """The mode every scene agrees on, or None where they disagree.

        A camera holds nine scenes and each carries its own mode. Reporting
        the "active" one would mean resolving which scene is live, and that
        resolution is exactly what #959 kept getting wrong -- VideoInMode has
        three shapes on one recorder. Unanimity needs no such resolution, and
        a split set genuinely is not one mode, so None is the honest answer.
        """
        prefix = "table.LightingScheme[{0}][".format(self._channel)
        modes = {
            value
            for key, value in (self.data or {}).items()
            if key.startswith(prefix) and key.endswith("].LightingMode")
        }
        if len(modes) != 1:
            return None
        return next(iter(modes))

    def uses_lighting_scheme_illuminator(self) -> bool:
        """Whether this device needs the two-table white-light contract."""
        return getattr(self, "_supports_lighting_scheme_illuminator", False)

    def uses_channel_scoped_illuminator(self) -> bool:
        """Whether this channel needs the channel-scoped two-table white light.

        The recorder-channel variant of the above (#959). Mutually exclusive
        with it: the detection only sets this when the whole-table path was not.
        """
        return getattr(self, "_supports_channel_scoped_illuminator", False)

    def motion_detection_was_read(self) -> bool:
        """Whether the last poll carried this channel's motion detection setting.

        It doesn't when the device refused `MotionDetect`. In #1235 an account
        got 403 on that table on every poll, and the switch showed "off"
        because the reader below treats a missing key as false, while the
        camera kept pushing motion events. The switch asks this first so it
        can say unknown instead. The reader itself stays a bool: the camera
        entity and the event stream use it as a plain yes or no.
        """
        return "table.MotionDetect[{0}].Enable".format(self._channel) in self.data

    def is_motion_detection_enabled(self) -> bool:
        """Returns true if motion detection is enabled for the camera"""
        return (
            self.data.get(
                "table.MotionDetect[{0}].Enable".format(self._channel), ""
            ).lower()
            == "true"
        )

    def supports_cloud_connection(self) -> bool:
        """Whether this device reports the key the cloud switch reads."""
        return self._supports_cloud_connection

    def supports_talking(self) -> bool:
        """Whether Home Assistant's talk button has somewhere to send audio.

        A doorbell, as before. Otherwise a directly connected camera that said
        it has an audio output. What the device is gets asked again here and
        not only when the question was put: its class can arrive after setup,
        and a device that then turns out to be a recorder must lose the button
        its own audio output earned it.
        """
        if self.is_doorbell():
            return True
        return self._supports_audio_output and self._talk_follows_the_audio_output()

    def is_cloud_connection_enabled(self) -> bool:
        """Whether the device's cloud connection is switched on."""
        return str(self.data.get(CLOUD_CONNECTION_ENABLE, "")).lower() == "true"

    def supports_h265_auto_switch(self) -> bool:
        """Whether this recorder reports the key the H.265 Auto Switch reads."""
        return self._supports_h265_auto_switch

    def is_h265_auto_switch_enabled(self) -> bool | None:
        """Whether the recorder sets cameras to H.265, or None if not read yet."""
        value = (self.data or {}).get(H265_AUTO_SWITCH_ENABLE)
        return None if value is None else str(value).lower() == "true"

    def supports_doorbell_chime(self) -> bool:
        """Whether this doorbell reports the key the chime select reads."""
        return self._supports_doorbell_chime

    def get_doorbell_chime(self) -> str | None:
        """Which chime the doorbell rings, or None for a Type not measured.

        None rather than a guess: a value no option writes would otherwise
        show as one that was chosen.
        """
        value = (self.data or {}).get(DOORBELL_CHIME_TYPE)
        if value is None:
            return None
        return DOORBELL_CHIME_OPTION_BY_TYPE.get(str(value).strip())

    def supports_intelli_tour(self) -> bool:
        """Whether this channel reports the key the AI tour switch reads."""
        return self._supports_intelli_tour

    def is_intelli_tour_enabled(self) -> bool:
        """Whether this channel's AI tour plan is running."""
        return (
            str(self.data.get(INTELLI_TOUR_ENABLE.format(self._channel), "")).lower()
            == "true"
        )

    def is_disarming_linkage_enabled(self) -> bool:
        """Returns true if disarming linkage is enable"""
        return self.data.get(DISARMING_LINKAGE_ENABLE, "").lower() == "true"

    def is_event_notifications_enabled(self) -> bool:
        """Returns true if event notifications is enable"""
        return self.data.get(EVENT_NOTIFY_ENABLE, "").lower() == "false"

    def _smart_motion_row(self):
        """This channel's row in the SmartMotionDetect table, or None.

        SmartMotionDetect is a host-wide read that returns a row per channel,
        and the rows are sparse: a device only reports the channels that can
        actually do it. The row is therefore the per-channel capability signal
        as well as the state -- measured on an NVR, disabling it leaves the row
        in place reading false, and writing a row that does not exist is
        accepted with 200 and silently discarded.

        Both the capability check and the state read go through here so they
        cannot disagree about which row belongs to this channel.

        There is no fallback to row 0. A single camera sits on channel 0, so the
        lookup below already reads row 0 for it -- a fallback can only ever fire
        on a channel that is not row 0's owner, and handing it that row reports
        another camera's state and creates a switch whose writes the device
        accepts and discards.
        """
        return self.data.get(
            "table.SmartMotionDetect[{0}].Enable".format(self._channel)
        )

    def get_ivs_rules(self) -> list[dict]:
        """Return the normal rules discovered during setup."""
        return list(getattr(self, "_ivs_rules", []))

    def is_ivs_rule_enabled(self, channel: int, rule_id: str) -> bool | None:
        """Read the rule's current position; absent rules have unknown state."""
        table = self.data or {}
        name = "RemoteVideoAnalyseRule" if self.is_nvr_channel() else "VideoAnalyseRule"
        index = self._ivs_positions(table, channel, name).get(str(rule_id))
        if index is None:
            return None
        return table[f"table.{name}[{channel}][{index}].Enable"] == "true"

    def _ivs_positions(self, table: dict, channel: int, name: str) -> dict[str, int]:
        """Where each rule on this channel sits in `table`, worked out once.

        Every rule switch asks twice on every state write, and finding the rows
        means going through the whole table, so a recorder's switches held up
        the event loop (#1294). Each poll builds a new table, so the answer is
        kept for as long as `table` is the same object. Only the positions are
        kept: whether a rule is on is still read from the table itself.
        """
        held = self._ivs_positions_held
        if held is None or held[0] is not table or held[1] != (channel, name):
            rules = ivs_rules_for_channel(table, channel, name)
            positions = {rule["id"]: rule["index"] for rule in rules}
            held = self._ivs_positions_held = (table, (channel, name), positions)
        return held[2]

    def is_smart_motion_detection_enabled(self) -> bool:
        """Returns true if smart motion detection is enabled"""
        if self.supports_smart_motion_detection_amcrest():
            return (
                self.data.get("table.VideoAnalyseRule[0][0].Enable", "").lower()
                == "true"
            )
        return (self._smart_motion_row() or "").lower() == "true"

    def get_smart_motion_sensitivity(self):
        """This channel's smart motion sensitivity word, or None.

        Read from the same per-channel SmartMotionDetect row the enable switch
        uses. None when the poll has not landed or the device reports a value
        the select does not offer, which shows as unknown rather than as a
        sensitivity the camera is not in.
        """
        return self.data.get(
            "table.SmartMotionDetect[{0}].Sensitivity".format(self._channel)
        )

    def creates_siren_entity(self) -> bool:
        """Whether switch.py creates the siren for this entry.

        One source of truth, because two places need the same answer: the platform
        deciding whether to create the entity, and the poll deciding whether anything
        will read what it fetches. Two copies of this rule drifting apart would either
        spend a request per poll on nothing or leave a switch reading a value nobody
        fetched, and the second is much worse than the first.
        """
        if self.uses_recorder_deterrence():
            return self.supports_nvr_active_deterrence()
        return self.supports_siren()

    def creates_security_light_entity(self) -> bool:
        """Whether light.py creates the security light for this entry.

        An Amcrest doorbell is excluded because its Security Light is a *select* built in
        select.py, and that reads `Lighting_V2` rather than the coaxial status.
        """
        if self.is_amcrest_doorbell():
            return False
        # Both sensor channels on this camera address one chassis-wide warning
        # circuit. Keep one entity on the primary channel rather than exposing
        # two controls that race the same output.
        if (
            str(getattr(self, "model", "")).upper().startswith("PTZ3E10X-T180")
            and getattr(self, "_channel", 0) != 0
        ):
            return False
        if self.uses_recorder_deterrence():
            return self.supports_nvr_active_deterrence()
        return self.supports_security_light()

    def reads_coaxial_status(self) -> bool:
        """Whether any entity this entry creates reads `coaxialControlIO` status.

        Three do, and the third is the one to miss: a flood light reads `WhiteLight` out
        of this same status when the camera reports floodlightmode, and reads
        `Lighting_V2` when it does not. See `is_flood_light_on`.

        Measured on a DHI-NVR5464 with eleven entries: it answered this endpoint on every
        poll while having no siren and no security light entity anywhere, which is on the
        order of 7,900 requests a day for a value nothing displays. The platform gates
        were always there; the poll simply asked a broader question than the entities did.

        The RPC2 branch deliberately keeps its own condition. `uses_rpc2_deterrence`
        already returns False unless a speaker or light is detected or manually enabled,
        so it cannot fetch for nothing.
        """
        if self.creates_siren_entity() and self._wanted_by(SWITCH):
            return True
        if self._wanted_by(LIGHT):
            if self.creates_security_light_entity():
                return True
            # The flood light only reads the coaxial status on firmware that reports
            # floodlightmode. Without it the same entity reads Lighting_V2 instead, and
            # fetching this would be pointless for it too. The method rather than
            # `_supports_floodlightmode`, which setup only assigns after the
            # coaxial probe has asked this.
            if self.is_flood_light() and self.supports_floodlightmode():
                return True
        return False

    def is_siren_on(self) -> bool:
        """Returns true if the camera siren is on"""
        return self.get_status_value("Speaker").lower() == "on"

    def get_device_name(self) -> str:
        """returns the device name, e.g. Cam 2"""
        if self._name is not None:
            return self._name
        # Earlier releases of this integration didn't allow for setting the camera name, it always used the machine name
        # Now we fall back to the machine name if that wasn't supplied at config time.
        return self.machine_name

    def get_model(self) -> str:
        """returns the device model, e.g. IPC-HDW3849HP-AS-PV"""
        return self.model

    def get_channel_model(self):
        """The model of the camera on this channel, or None if unknown.

        Deliberately separate from get_model(), which still answers what the
        device itself reports. Nothing is gated on this yet -- see #690.
        """
        return self._channel_model

    def get_firmware_version(self) -> str:
        """The firmware the device reported, e.g. 2.800.0000016.0.R.

        Kept on the coordinator rather than read back out of ``data``.
        The poll rebuilds that dict from scratch every cycle and only the
        one-time initialization ever puts a version in it, so anything
        reading it there got an answer on the first refresh and nothing
        at all from the second one onwards.
        """
        return self._firmware_version

    def get_build_date(self) -> str:
        """Return the firmware build date, e.g. 2020-06-05, if known.

        The CGI endpoint returns strings like
        ``2.800.0000016.0.R,build:2020-06-05``; peel the date off.
        """
        version = self._firmware_version
        if "build:" in version:
            return version.rsplit("build:", 1)[-1].strip()
        return ""

    def get_device_serial_number(self) -> str:
        """The serial the device reports, without the channel suffix.

        get_serial_number below appends the channel so that every entry on an
        NVR gets its own entity keys. That composite is not a serial number and
        should not be shown to anyone as one.
        """
        return self._serial_number

    def uses_separate_host_device(self) -> bool:
        """Whether the box itself gets a device, apart from its channels.

        Only a recorder. A camera is one device already: the box and the
        channel are the same thing, so a parent above it would hold two
        entities over a child holding thirty, which is worse than what it
        replaced. `is_recorder_host` reads the class the device reported
        (NVR/DVR/XVR/HCVR) rather than matching its model name, which is the
        bug class in #570, #676 and #690.

        A recorder that never answered the class question gets no host device
        and keeps the old arrangement. `_async_retry_device_class` asks again on
        later polls, but the entity set is decided at setup, so the recorder
        appears after a reload rather than during a poll.
        """
        return self.is_recorder_host()

    def stands_in_for_the_host(self) -> bool:
        """Whether this channel's device page is also the box's page.

        True only for the lowest channel of a device that has no separate host
        device: `get_serial_number` gives that one the bare serial, which is
        what the box is keyed on. Everything on such a page has to describe the
        box, because the box has nowhere else to be described.

        False everywhere else, including the lowest channel of a recorder that
        now has a device of its own, which is the point of having one.

        One definition, read by `device_info` and by the firmware and serial
        sensors. They disagreed when it was written out twice: the page said
        the camera and the sensors on it said the recorder (#1043).
        """
        return (
            self.get_serial_number() == self.get_device_serial_number()
            and not self.uses_separate_host_device()
        )

    def host_device_identifier(self) -> str:
        """The identifier of the device that stands for the box itself.

        Deliberately not the bare serial, which `get_serial_number` already
        gives to the lowest channel. Taking it would mean renaming the device
        somebody has named after a camera and moving its entities off it, and a
        migration that orphans a device on this integration's registry has gone
        badly before: see the #827 merge card, which destroyed 232 entities.
        This adds a device and moves ten or so entities onto it, and nothing
        that exists today changes its identity.
        """
        return "{0}_host".format(self._serial_number)

    def channel_option(self, key: str, default=None):
        """One channel's setting, preferring its own over the entry's.

        A single camera has no channel config, so this is exactly
        `entry.options.get(key, default)` and nothing changes for it.

        On a merged recorder the channel's subentry wins. That distinction is the
        whole reason this exists: `manual_siren`, `manual_security_light` and
        `nvr_active_deterrence` are per channel by nature -- they exist because
        one camera on a recorder has the hardware and the others do not -- and they
        were read from the entry's options back when an entry *was* a channel.
        Merging the entries without this would have quietly applied one channel's
        answer to all 64.
        """
        if key in self._channel_config:
            return self._channel_config[key]
        return self.config_entry.options.get(key, default)

    def get_serial_number(self) -> str:
        """returns the device serial number. This is unique per device"""
        if self._channel > 0:
            # We need a unique identifier. For NVRs we get back the same serial, so add the channel to the end of the sn
            return "{0}_{1}".format(self._serial_number, self._channel)
        return self._serial_number

    @callback
    def device_identifier(self) -> tuple[str, str]:
        """The registry identifier of this channel's device.

        The same pair `entity.py` files every entity against, which is the
        device `event_device_id` has to find. It is not called from there: most
        of the doubles in the suite are not coordinator instances, so demanding
        this method of them reddens twenty-two tests that only ever needed
        `get_serial_number`. The two are held together by a test that registers
        a device under what `device_info` reports and looks it up with this,
        which is the coupling that matters rather than the shared expression.
        """
        return (DOMAIN, self.get_serial_number())

    @callback
    def event_device_id(self) -> str | None:
        """This channel's device registry id, or None if it has none yet.

        What Home Assistant means by "which device sent this", and what core
        integrations put on a bus event they fire: rfxtrx, deconz, zwave_js, zha
        and others all carry `device_id`, holding the registry entry id rather
        than a vendor serial. A device trigger matches on it, so it is also the
        prerequisite for offering one.

        None rather than an exception for every way this can fail to resolve.
        The device is registered when the first entity is added, so an event
        arriving before that has no id to carry, and an entry being removed
        unregisters it. This runs on the event stream, where an unguarded
        exception takes every camera on the host down until the stream
        reconnects (#705, #706), so it is written to be incapable of raising.

        The lookup is not cached. `DeviceRegistryItems.get_entry` is index
        backed, two dict reads, so caching would buy nothing and cost a stale id
        after a device is deleted and recreated.
        """
        try:
            device = dr.async_get(self.hass).async_get_device_by_identifier(
                self.device_identifier(),
                self.config_entry.entry_id,
            )
        except Exception:  # pylint: disable=broad-except
            return None

        device_id = getattr(device, "id", None)

        # A str and nothing else. Much of the suite hands the coordinator a
        # MagicMock for `hass`, and a mock registry answers every lookup with a
        # mock whose `.id` is itself a mock: without this the payload would
        # carry that object and every assertion about it would still pass.
        if isinstance(device_id, str) and device_id:
            return device_id
        return None

    def get_last_plate(self) -> str:
        """Return the last recognized license plate string, or 'unknown'."""
        if self._last_plate_data:
            return self._last_plate_data.get("plate", "unknown")
        return "unknown"

    def get_last_plate_data(self) -> dict:
        """Return the full metadata dict for the last recognized plate."""
        return self._last_plate_data or {}

    def get_last_plate_timestamp(self) -> int:
        """Return the unix epoch timestamp when the last plate was recognized."""
        return self._last_plate_timestamp

    def add_plate_listener(self, listener) -> CALLBACK_TYPE:
        """Listen for a parsed plate, and return how to stop.

        Same reason as add_dahua_event_listener: this returned nothing, so the
        authorized vehicle sensor could not let go of its callback and a removed
        one kept being called.
        """
        self._plate_listeners.append(listener)

        def remove() -> None:
            if listener in self._plate_listeners:
                self._plate_listeners.remove(listener)

        return remove

    def get_configured_area(self):
        """The area_id this channel was given, or None.

        Options win over data, like every other setting that can be changed
        after setup. Chosen while adding a recorder so that ten channels do not
        all arrive unfiled.

        `entry.data` is only this channel's data when the entry has no subentry
        for it, which is a single camera. On a merged recorder `entry.data` is the
        *primary* channel's config, so using it as the fallback filed every
        channel the user left blank into the primary's area. That is exactly what
        `_channel_subentries` pops the key to prevent, and the two cancelled out:
        measured, a channel whose area had been popped still reported the
        primary's.

        The entry's *options* are left as a fallback on purpose. That area is an
        entry-wide answer the user gave in the options flow, so applying it to a
        channel that has not chosen one is coherent. `entry.data`'s area is the
        primary channel's own answer during the add flow, which is nobody else's.
        """
        own_data_is_this_channels = not self._channel_config
        fallback = (
            self.config_entry.data.get(CONF_AREA) if own_data_is_this_channels else None
        )
        return self.channel_option(CONF_AREA, fallback) or None

    def configured_area_name(self):
        """That area's *name*, which is what device_info has to be given.

        The picker in the config flow returns an area_id; `suggested_area` in
        device_info is matched on the name. So this is the one conversion in the
        middle, and it has to tolerate an area the user has since deleted --
        passing a stale id through would have Home Assistant create a new area
        named after it.
        """
        area_id = self.get_configured_area()
        if not area_id:
            return None
        area = ar.async_get(self.hass).async_get_area(area_id)
        return area.name if area else None

    def get_authorized_plates(self) -> list[str]:
        """Return the list of configured authorized license plates (uppercase & normalized)."""
        raw = self.channel_option(
            CONF_AUTHORIZED_PLATES,
            self.config_entry.data.get(CONF_AUTHORIZED_PLATES, ""),
        )
        return dahua_utils.parse_authorized_plates(raw)

    def get_authorized_hold_time(self) -> int:
        """Return the duration in seconds an authorized vehicle binary sensor stays active."""
        try:
            return int(
                self.channel_option(
                    CONF_AUTHORIZED_HOLD_TIME,
                    self.config_entry.data.get(
                        CONF_AUTHORIZED_HOLD_TIME, DEFAULT_AUTHORIZED_HOLD_TIME
                    ),
                )
            )
        except (ValueError, TypeError):
            return DEFAULT_AUTHORIZED_HOLD_TIME

    def is_plate_authorized(self, plate: str | None) -> bool:
        """Return True if the given plate matches any configured authorized plate."""
        if not plate or plate == "unknown":
            return False
        norm = dahua_utils.normalize_plate(plate)
        auth_plates = self.get_authorized_plates()
        if norm in auth_plates:
            return True
        # Equate 0 and O OCR confusions as fallback
        norm_fuzzy = norm.replace("0", "O")
        return any(norm_fuzzy == p.replace("0", "O") for p in auth_plates)

    def get_event_list(self) -> list:
        """
        Returns the list of events selected when configuring the camera in Home Assistant. For example:
        [VideoMotion, VideoLoss, CrossLineDetection]

        Empty for an indoor monitor without a camera. The add-device form offers
        the camera events to every device, and a VTH2421F-P answered none of the
        nine it was given over RPC2 (VideoMotion, CrossLineDetection, AlarmLocal,
        VideoLoss, VideoBlind, AudioMutation, CrossRegionDetection,
        SmartMotionHuman, SmartMotionVehicle): its event stream ended with
        "reports none of the selected event types" and was retried for ever,
        and each of those events got a sensor that could never change.
        """
        if self.is_indoor_monitor_without_video():
            return []
        return self.events

    def get_infrared_profile(self) -> str:
        """The Lighting profile this channel's infrared light is really using."""
        return infrared_profile(self.data, self._channel, self.get_profile_mode())

    def supports_day_night_color(self) -> bool:
        """True if this channel reported a Day/Night mode we understand.

        Not on an indoor monitor without a camera. A VTH2421F-P has no camera
        and still answers a VideoInOptions table with DayNightColor in it, so
        the probe passed and it got a Day/Night select for an image it does
        not have.
        """
        return (
            self._supports_day_night_color
            and not self.is_indoor_monitor_without_video()
        )

    def reads_video_in_day_night(self) -> bool:
        """Whether this channel's Day/Night mode is read from VideoInDayNight.

        Set only where that table answered with a row 2 this mapping
        understands, which is the same condition under which the write lands
        there. Read and write therefore name one table between them, which is
        the whole of #1194: the write went to VideoInDayNight, the read came
        from VideoInOptions, and the select reported `Auto` for ever on a
        camera that was plainly in black and white.
        """
        return self._reads_video_in_day_night

    def note_day_night_write_table(self, table) -> None:
        """Follow the write if it landed somewhere else than expected.

        The probe decides from what the table holds, and a device can serve
        VideoInDayNight and still refuse the write to it, which sends
        `async_set_video_in_day_night_mode` to its VideoInOptions fallback.
        Without this the select would then read the table the picture no
        longer follows, which is #1194 again with the two tables swapped.
        """
        if table in (VIDEO_IN_DAY_NIGHT, VIDEO_IN_OPTIONS):
            self._reads_video_in_day_night = table == VIDEO_IN_DAY_NIGHT

    def get_day_night_color(self):
        """This channel's Day/Night mode by name, or None.

        From whichever table the write goes to. Deliberately no fall back to
        VideoInOptions when VideoInDayNight is the live one and its value is
        unrecognised: that stale `1` is exactly what #1194 was reading.
        """
        if self._reads_video_in_day_night:
            return day_night_mode_name(self.data, self._channel)
        return day_night_color_name(self.data, self._channel)

    def get_infrared_mode(self) -> str:
        """This channel's infrared lighting mode, exactly as the device reports it.

        `Manual`, `Auto` and `Off` are the three the integration writes. A device
        may report others it chose itself -- a DHI-NVR5464-16P-EI answers
        `ZoomPrio` on two of fifteen channels -- and those are passed through
        rather than flattened, because a caller checking whether a write landed
        has to be able to see that it did not.

        Read from Lighting_V2 whenever this channel has a row there, whichever
        table the write went to. The two tables can disagree, and on firmware
        that does not link them the v1 table is the one that lies: measured on an
        EmpireTech IPC-T5442TM-AS-6mm (#647), a `Lighting[0][0].Mode=Manual`
        write answers `OK` and reads back `Manual` while
        `Lighting_V2[0][0][0].Mode` stays `Off` and the emitter stays dark.

        Reading whichever table was written is what made that invisible: the
        check after a write compared the v1 value against the v1 value it had
        just stored and agreed with itself. The emitter follows v2 wherever v2
        exists, so that is the honest thing to report, even on a channel still
        being written through v1.

        Empty when this channel reports no lighting at all.
        """
        if self.infrared_reads_lighting_v2():
            profile, index, _bank = self.get_infrared_v2_row()
            return self.data.get(
                "table.Lighting_V2[{0}][{1}][{2}].Mode".format(
                    self._channel, profile, index
                ),
                "",
            )
        if not self.infrared_has_usable_row():
            return ""
        return self.data.get(
            "table.Lighting[{0}][{1}].Mode".format(
                self._channel, self.get_infrared_profile()
            ),
            "",
        )

    def is_infrared_light_on(self) -> bool:
        """Whether the infrared light is held on by its own row.

        `Manual`, and not while the camera's illumination mode has taken the
        emitter. Under Smart Dual Light the row stores `Manual` and the camera
        goes on deciding the emitter itself (#1094), so reporting on there is
        the claim `is_illuminator_on` already refuses to make for the white
        light. Judged on the scenes the poll holds, for the profile of the row
        the mode is read from; a channel that reports no scenes is judged on
        the mode alone, as it always was.
        """
        if self.get_infrared_mode() != "Manual":
            return False
        row = self.get_infrared_v2_row()
        if row is None:
            return True
        return scheme_holding_infrared(self.data, self._channel, row[0]) is None

    def get_infrared_bank(self) -> str:
        """The brightness bank this channel's infrared emitter uses."""
        if self.infrared_uses_lighting_v2():
            return self.get_infrared_v2_row()[2]
        bank = infrared_brightness_bank(
            self.data, self._channel, self.get_infrared_profile()
        )
        if bank is not None:
            return bank
        if self._declared_infrared_emitter() is True:
            row = self.get_infrared_v2_row()
            if row is not None:
                return row[2]
        return None

    def lighting_v2_samples(self) -> int:
        """How many real Lighting_V2 readings this channel's poll has taken.

        Compare before and after a successful `async_refresh`. Equal means no
        new reading arrived: the read failed and carried the previous table,
        or the poll did not ask for the table at all.
        An increased count alone does not guarantee publication: another read
        can fail the overall refresh after the lighting branch has succeeded.
        """
        return self._lighting_v2_samples

    def lighting_scheme_is_current(self) -> bool:
        """Whether the illumination modes held came from the last refresh.

        Not when that refresh failed, which leaves `data` as it was, nor when
        its read of the modes failed and the previous ones were carried over.
        An infrared write judges itself on them, and a mode from before the
        write says nothing about whether the camera acted on it.
        """
        return self.last_update_success and not self._lighting_scheme_carried

    def get_infrared_v2_row(self):
        """(profile, index, bank) for infrared in Lighting_V2, or None.

        None means this channel has no v2 row and the v1 `Lighting` table is all
        there is. On the recorder this was measured on, the channels that do have
        one are writable through it while v1 is refused outright.

        The Night row on a camera that switches profiles by itself. Which one is
        live cannot be read there, and infrared is for the dark, when it is
        Night (#1230).
        """
        if self._profile_switches_by_itself:
            return next(iter(self._day_night_infrared_rows()), None)
        return self._infrared_v2_row_in(self.get_profile_mode())

    def _infrared_v2_row_in(self, profile):
        """`infrared_v2_row` for one profile, by the rule this channel is under.

        Where a banked infrared emitter is declared, only a banked row is one.
        A write names the bank, and a device declines one naming a field the row
        does not have, so a stub written first would end the press before the
        real row was reached. Nor is another profile's row used in place of one
        the device has and this reply left out: that is a write to a profile
        the camera is not on.
        """
        declared = self._declared_infrared_emitter() is True
        if declared and self._lighting_v2_profile_is_left_out(profile):
            return None
        return infrared_v2_row(self.data, self._channel, profile, banked_only=declared)

    def _lighting_v2_profile_is_left_out(self, profile) -> bool:
        """Whether a profile this channel has reported is not in the reply held."""
        profile = str(profile)
        return (
            profile in self._lighting_v2_profiles
            and profile not in self._parse_lighting_v2_profiles(self.data)
        )

    def _day_night_infrared_rows(self) -> list:
        """The rows of a camera that switches by itself, Night's first.

        None while either profile is left out of the reply. It may be the live
        one, and a write to the other alone would be reported as a success.
        """
        if self._declared_infrared_emitter() is True and any(
            map(self._lighting_v2_profile_is_left_out, DAY_NIGHT_SWITCH_PROFILES)
        ):
            return []
        rows = dict.fromkeys(
            self._infrared_v2_row_in(profile) for profile in DAY_NIGHT_SWITCH_PROFILES
        )
        return [row for row in rows if row is not None]

    def get_infrared_other_v2_rows(self) -> list:
        """The rows an infrared write has to reach besides `get_infrared_v2_row`.

        Empty everywhere but on a camera that switches between Day and Night by
        itself. Either row may be the live one there and the camera does not say
        which, so a write to one is a write the camera may be ignoring. Asking
        for Off means off whichever it is on, now or after it next switches.
        """
        if not self._profile_switches_by_itself:
            return []
        return self._day_night_infrared_rows()[1:]

    def infrared_has_usable_row(self) -> bool:
        """Whether the active profile has an addressable infrared row.

        A channel that declares banked emitters in `Lighting_V2` (for example,
        `WhiteLight` in profile 0 and `InfraredLight` in profile 1) keeps its
        infrared controls so profile 1 can drive the emitter when active. While
        a profile with no banked `InfraredLight` row in `Lighting_V2` is active,
        `get_infrared_v2_row()` is None and the legacy `Lighting` table cannot
        address any infrared emitter row.

        Channels that declare no banked `Lighting_V2` emitters continue to use
        the legacy `Lighting` table.
        """
        if self._declared_infrared_emitter() is True:
            return self.get_infrared_v2_row() is not None
        return True

    def infrared_reads_lighting_v2(self) -> bool:
        """Whether this channel's infrared state should be *read* from Lighting_V2.

        Wherever the device serves a row, which is a weaker test than the one the
        *write* uses. The two are deliberately different: a write has to go to a
        table the device will accept, while a read has to come from the table the
        emitter follows, and on firmware that does not link them those are not
        the same table (#647). Reading v2 while still writing v1 is what lets the
        write check in infrared.py notice that an accepted write changed nothing.
        """
        return self.get_infrared_v2_row() is not None

    def infrared_uses_lighting_v2(self) -> bool:
        """Whether this channel's infrared is *written* through Lighting_V2.

        Only once the v1 table has been refused for this channel, and only when the
        device serves a v2 row to fall back to. See `infrared_transport` for why it
        is not simply "v2 wherever a v2 row exists".
        """
        row = self.get_infrared_v2_row()
        if row is None:
            # No fallback exists, so the answer is v1 whatever the store says.
            # Short-circuited rather than asked: this is the common case -- thirteen
            # of the measured recorder's fifteen channels and every camera serving
            # only the v1 table -- and asking would make a read of the mode depend
            # on the refusal store, and through it on the device address. That is
            # not hypothetical: it broke five tests in test_infrared_profile.py,
            # which build the real coordinator with object.__new__ and never set
            # _address, and it would equally affect any caller holding a
            # half-constructed coordinator.
            return False
        return (
            infrared_transport(row, refusals.is_refused(self, refusals.INFRARED_V1))
            == "v2"
        )

    def get_infrared_level(self):
        """The infrared level on the device's own 0..100 scale, or None.

        Home Assistant publishes a light's `brightness` only while that light is
        on, and this light is on only when the mode is `Manual`. A camera on
        `Auto` is illuminating at this level and reads off, so the level has to be
        readable separately or it cannot be shown at all.

        None rather than a number when the channel reports none, so the attribute
        says "not known" instead of claiming the emitter is at zero.
        """
        if self.infrared_reads_lighting_v2():
            profile, index, bank = self.get_infrared_v2_row()
            level = self.data.get(
                "table.Lighting_V2[{0}][{1}][{2}].{3}[0].Light".format(
                    self._channel, profile, index, bank
                )
            )
        else:
            if not self.infrared_has_usable_row():
                return None
            bank = self.get_infrared_bank()
            if bank is None:
                # A doorbell's infrared has no brightness bank, so there is no
                # level to read. Returning None here says "not known" rather than
                # reading a "Lighting[c][p].None[0].Light" key that cannot exist.
                return None
            level = self.data.get(
                "table.Lighting[{0}][{1}].{2}[0].Light".format(
                    self._channel, self.get_infrared_profile(), bank
                )
            )
        if level is None or level == "":
            return None
        try:
            return int(level)
        except (TypeError, ValueError):
            return None

    def get_infrared_brightness(self) -> int:
        """Return the brightness of this light, as reported by the camera itself, between 0..255 inclusive"""

        level = self.get_infrared_level()
        return dahua_utils.dahua_brightness_to_hass_brightness(
            None if level is None else str(level)
        )

    def get_illuminator_index(self) -> int:
        """The Lighting_V2 light index this device puts its white light on."""
        return illuminator_light_index(
            self.data, self._channel, self.get_profile_mode()
        )

    def get_illuminator_bank(self) -> str:
        """The brightness bank this device's white light actually uses."""
        return illuminator_brightness_bank(
            self.data,
            self._channel,
            self.get_profile_mode(),
            self.get_illuminator_index(),
        )

    def illuminator_lock(self, channel: int | None = None) -> asyncio.Lock:
        """Held by everything that changes this channel's white light.

        Changing it takes several requests: two profiles on a camera that
        switches between Day and Night by itself, and two tables for a press.
        Two callers let in between each other's left Day off and Night on, with
        both reported as done (review of #1281).

        Here and not on the light, because the light is not the only caller. By
        channel, because a coordinator can hold an entity on another: the
        SDT4E425's second sensor.
        """
        if self._illuminator_locks is None:
            self._illuminator_locks = {}
        key = self._channel if channel is None else channel
        return self._illuminator_locks.setdefault(key, asyncio.Lock())

    def get_illuminator_other_row(self) -> tuple | None:
        """(profile, index, bank) of a second row the white light has to reach.

        None everywhere but on a camera that switches between Day and Night by
        itself, where either may be live and it does not say which (#647). None
        there too when the other profile serves no white light.
        """
        if not self._profile_switches_by_itself:
            return None
        profile = next(
            other
            for other in DAY_NIGHT_SWITCH_PROFILES
            if other != str(self.get_profile_mode())
        )
        index = illuminator_light_index(self.data, self._channel, profile)
        row = "table.Lighting_V2[{0}][{1}][{2}].".format(self._channel, profile, index)
        if self.data.get(row + "Mode") is None:
            return None
        if self.data.get(row + "LightType") not in (None, WHITE_LIGHT):
            return None
        bank = illuminator_brightness_bank(self.data, self._channel, profile, index)
        return profile, index, bank

    def is_illuminator_on(self) -> bool:
        """Return true if the illuminator light is on"""
        # profile_mode 0=day, 1=night, 2=scene
        profile_mode = self.get_profile_mode()
        index = self.get_illuminator_index()
        manually_on = (
            self.data.get(
                "table.Lighting_V2[{0}][{1}][{2}].Mode".format(
                    self._channel, profile_mode, index
                ),
                "",
            )
            == "Manual"
        )
        if self.uses_lighting_scheme_illuminator():
            scheme_mode = self.data.get(
                "table.LightingScheme[{0}][{1}].LightingMode".format(
                    self._channel, profile_mode
                ),
                "",
            )
            return scheme_mode == "WhiteMode" and manually_on
        return manually_on

    def is_flood_light_on(self) -> bool:

        if self._supports_floodlightmode:
            # 'coaxialControlIO.cgi?action=getStatus&channel=1'
            return self.get_status_value("WhiteLight").lower() == "on"
        else:
            """Return true if the amcrest flood light light is on"""
            # profile_mode 0=day, 1=night, 2=scene
            profile_mode = self.get_profile_mode()
            return (
                self.data.get(
                    f"table.Lighting_V2[{self._channel}][{profile_mode}][1].Mode"
                )
                == "Manual"
            )

    def is_ring_light_on(self) -> bool:
        """Return true if ring light is on for an Amcrest Doorbell"""
        return self.data.get("table.LightGlobal[0].Enable") == "true"

    def get_illuminator_brightness_field(self) -> str:
        """Return the brightness field used by this WhiteLight."""
        profile_mode = self.get_profile_mode()
        index = self.get_illuminator_index()

        base = f"table.Lighting_V2[{self._channel}]" f"[{profile_mode}][{index}]"

        if f"{base}.NearLight[0].Light" in self.data:
            return "NearLight"

        if f"{base}.MiddleLight[0].Light" in self.data:
            return "MiddleLight"

        return "MiddleLight"

    def get_illuminator_brightness(self) -> int:
        """Return the brightness of the illuminator light, as reported by the camera itself, between 0..255 inclusive"""

        if self.uses_lighting_scheme_illuminator():
            bri = self.data.get(
                "table.Lighting_V2[{0}][{1}][{2}].PercentOfMaxBrightness".format(
                    self._channel, self.get_profile_mode(), self.get_illuminator_index()
                )
            )
            return dahua_utils.dahua_brightness_to_hass_brightness(bri)
        # The profile was hardcoded to 0 here while is_illuminator_on reads the
        # live one, so on a camera running Night this reported the Day
        # brightness. The bank was hardcoded too; see illuminator_brightness_bank.
        bri = self.data.get(
            "table.Lighting_V2[{0}][{1}][{2}].{3}[0].Light".format(
                self._channel,
                self.get_profile_mode(),
                self.get_illuminator_index(),
                self.get_illuminator_bank(),
            )
        )
        return dahua_utils.dahua_brightness_to_hass_brightness(bri)

    def is_security_light_on(self) -> bool:
        """Return true if the security light is on. This is the red/blue flashing light"""
        return self.get_status_value("WhiteLight").lower() == "on"

    def read_profile_mode(self, mode_data: dict) -> str:
        """Picks this channel's day/night profile out of the VideoInMode table.

        The profile chooses which Lighting[channel][profile] the light is read
        from and written to, so getting it wrong means commands are accepted and
        nothing lights up.

        Three device behaviours have to coexist here, and two of them disagree
        about which field is authoritative:

        - **General profile management** (`Config[0]` = 2). One profile covers
          all conditions and it is profile 2. `ConfigEx` is still present and
          still echoes day/night, but it selects nothing -- preferring it sent
          every write to the day profile while the camera rendered from 2 (#605).
        - **IL series dual smart light.** The profile is chosen by the `ConfigEx`
          string; `Config[0]` stays a static 0 whichever profile is live, so
          reading it left the illuminator permanently tracking day (#582).
        - **Everything else.** `Config[0]` is the profile.

        The read is host-wide -- getConfig&name=VideoInMode returns a row per
        channel -- so an NVR channel takes its own row and no other. There is no
        fallback to row 0: a single camera sits on channel 0, so the lookup
        below already reads row 0 for it, and a fallback could therefore only
        ever fire on a channel that is not row 0's owner. On a recorder that row
        is camera 1, and adopting its profile decides which
        Lighting_V2[channel][profile] every light command for this camera is
        written to. Camera 1 on day and this one on night sends every write to a
        profile the camera is not using, where it is accepted and ignored.

        Worse, the fallback was per field, so Config[0] could come from this
        channel while ConfigEx came from another -- one answer assembled from
        two cameras.
        """

        return resolve_profile_mode(mode_data, self._channel) or "0"

    def describe_video_profile_shape(self) -> str:
        """Which of the three VideoInMode shapes this channel is in, by name.

        `read_profile_mode` already tells these apart to decide which profile is live.
        This says the same thing in a form a log line can use, because the shape also
        decides whether `set_video_profile_mode` can work at all: that service writes
        `VideoInMode[ch].Config[0]`, which only selects the profile in the ordinary
        shape.

        Measured on one DHI-NVR5464, all three shapes at once on different channels of
        the same recorder, which is why this is read per channel and not per model:

            ch0       Config[0]=0  ConfigEx=None   ordinary
            ch1       Config[0]=0  ConfigEx=Day    the IL shape
            ch9       Config[0]=2  ConfigEx=None   general profile management

        Returns "ordinary", "general", "configex", or "unknown" when nothing has been
        polled yet.
        """
        data = self.data or {}
        if video_in_mode_channel_is_rejected(data, self._channel):
            return "ambiguous"

        def field(name):
            return data.get("table.VideoInMode[{0}].{1}".format(self._channel, name))

        config = field("Config[0]")
        config_ex = field("ConfigEx")
        if config is None and config_ex is None:
            return "unknown"
        if config == "2":
            return "general"
        if config_ex is not None and str(config_ex).strip().lower() in ("day", "night"):
            return "configex"
        return "ordinary"

    def video_profile_mode_is_writable(self) -> bool:
        """Whether writing Config[0] actually selects the profile on this channel.

        True for the ordinary shape and for a channel nothing has been read from yet,
        because refusing on an unknown is worse than trying: the write is what the
        service has always done and some devices this has never been measured on may
        well answer it.
        """
        return self.describe_video_profile_shape() in ("ordinary", "unknown")

    async def async_detect_lighting_support(self) -> bool:
        """Does this channel have an infrared light?

        Judged by what comes back, not by an exception. async_get_config
        catches aiohttp.ClientResponseError and returns {}, so an
        exception-only probe could never fail: every device was marked as
        having an IR light and then fetched Lighting[channel][mode] on every
        poll, forever. The profile mode probe reads its result the same way.
        """
        try:
            conf = await self.client.async_get_config_lighting(
                self._channel, self._profile_mode
            )
        except PROBE_FAILED as probe_error:
            self._note_probe_refusal("lighting", probe_error)
            return False
        # It answered, whichever way. An empty table is this device saying it
        # has no infrared light, which is worth keeping; what must not survive
        # is the record of it having said nothing at all (#1057).
        self._note_probe_answered("lighting")
        return len(conf) > 0

    def get_camera_reboot_generation(self) -> int:
        """Return the host reboot generation observed by this coordinator."""
        return self._camera_reboot_generation

    def get_profile_mode(self) -> str:
        # profile_mode 0=day, 1=night, 2=scene
        return self._profile_mode

    def get_channel(self) -> int:
        """returns the channel index of this camera. 0 based. Channel index 0 is channel number 1"""
        return self._channel

    async def _async_get_encode_config(self) -> dict:
        """Read this channel's audio fields, retaining them on a failed read."""
        try:
            encode = await self.client.async_get_config("Encode")
        except PROBE_FAILED as exception:
            _LOGGER.debug(
                "Could not read Encode audio configuration", exc_info=exception
            )
            encode = {}
        # async_get_config also returns {} for HTTP refusals. A failed read is
        # not evidence that the device turned audio off.
        self._encode_audio_last_values = {
            **self._encode_audio_last_values,
            **{key: encode[key] for key in self._encode_audio_keys if key in encode},
        }
        self._async_refresh_stream_codecs(encode)
        return self._encode_audio_last_values.copy()

    @callback
    def _async_refresh_stream_codecs(self, encode: dict) -> None:
        """Keep the codec metadata current from an Encode answer already in hand.

        `_stream_codecs` was written once, by `_async_read_stream_codecs` during
        initialisation, and never again. Turning a stream's audio on with the
        switch this poll feeds therefore left `get_stream_has_audio` reporting
        False until the entry was reloaded, and left the `webrtc_cannot_play`
        card standing after the thing it complains about was fixed (#997
        review).

        Costs no request: this is the same `Encode` answer the audio poll just
        read, and `parse_stream_codecs` takes exactly that shape.

        An empty answer keeps what is held, for the same reason the audio
        values above do: `async_get_config` returns {} for a refusal as well as
        for a device with nothing to say, and discarding the codecs on a
        momentary refusal would raise the card rather than clear it.

        Nothing here may fail the poll. The fan-out has no `return_exceptions`,
        so the card is guarded separately from the parse exactly as it is at
        setup: the codecs are what the camera attributes read, and a card that
        cannot be raised must cost the card and nothing else.
        """
        if not encode:
            return
        codecs = dahua_utils.parse_stream_codecs(encode, self._channel)
        if not codecs:
            # The answer said nothing about *this* channel. A nonempty table is
            # not the same thing: a recorder can answer with one channel's rows
            # and none of another's, and `parse_stream_codecs` returns {} for a
            # channel it did not find, which is indistinguishable from knowing
            # nothing (#997 review).
            #
            # Assigning it anyway erased the codecs this channel really has and
            # then let `_async_report_unplayable_stream` re-decide on that
            # emptiness, clearing the `webrtc_cannot_play` card while having
            # learned nothing about the stream it is about. Keeping what is
            # held is the same rule the empty-answer branch above follows, and
            # the one the audio values already follow, so the two views of the
            # same read stop disagreeing.
            return
        # ⚠ Merged per FIELD, not assigned per answer, and the guard above is
        # one question short without this. @rroller on the #997 review: a
        # reply can carry this channel's `AudioEnable` and no
        # `Video.Compression`, and `parse_stream_codecs` seeds every field it
        # did not see with None. That record is nonempty, so the guard accepts
        # it, and assigning it erases a codec this channel really has. Then
        # `webrtc_cannot_play` reads a codec of "" and clears the card having
        # learned nothing about the codec at all.
        #
        # None already means "the answer did not say" in the parser, so the
        # rule falls out of a convention both halves already keep: a field the
        # answer stated wins, a field it did not keeps what is held, and a
        # stream it did not mention is untouched. The whole-channel case above
        # is then the same rule one level up.
        merged = {
            index: dict(held) for index, held in (self._stream_codecs or {}).items()
        }
        for index, stream in codecs.items():
            into = merged.setdefault(index, {"codec": None, "audio": None})
            into.update(
                {field: value for field, value in stream.items() if value is not None}
            )
        self._stream_codecs = merged
        try:
            self._async_report_unplayable_stream()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not report the unplayable stream on %s",
                self._address,
                exc_info=exception,
            )

    def is_ptz3e10x_t180(self) -> bool:
        """Return whether this is the verified dual-sensor T180 family."""
        return self.model.upper().startswith("PTZ3E10X-T180")

    def get_coaxial_status_channel(self) -> int:
        """Return the CGI channel that reports coaxial deterrence state."""
        if self.uses_recorder_deterrence():
            return self._channel_number
        if self.is_ptz3e10x_t180():
            return 2
        return 1

    def get_rpc2_coaxial_status_channel(self) -> int:
        """Return the RPC2 channel that reports direct deterrence state."""
        if self.is_ptz3e10x_t180():
            return 1
        return 0

    def get_security_light_control_channel(self) -> int:
        """Return the CGI channel that controls the security light."""
        if self.uses_recorder_deterrence():
            return self._channel_number
        if self.is_ptz3e10x_t180():
            return 1
        return self._channel

    def get_security_light_off_io(self) -> int:
        """Return the device-specific IO value that disables the light."""
        if not self.uses_recorder_deterrence() and self.is_ptz3e10x_t180():
            return 0
        return 2

    def is_nvr_channel(self) -> bool:
        """Return whether this entry represents a camera channel on an NVR.

        Channel 0 is the awkward one. It is both the only channel a standalone
        camera has and the first channel of every recorder, so the model string
        is all that separates them -- and plenty of recorders do not say "NVR"
        in theirs. A Lorex N843A8 does not, nor do most OEM rebrands.

        The consequence was silent and lopsided: a user who switched on NVR
        active deterrence got the entity on channels 1 upwards and nothing at
        all on channel 0, because that channel took the standalone-camera branch
        and was tested against a model whitelist the recorder can never match.

        So the option counts as an answer. It is offered for recorders, it
        defaults off, and a user who turns it on has said what this entry is
        more directly than any model string does.

        And the device's own answer counts for more than either. `getDeviceClass`
        returns NVR, DVR, XVR or HCVR on a recorder that says nothing of the kind
        in its model name, which is exactly the N843A8 case above, so asking it
        removes the guess rather than adding another one. `uses_recorder_deterrence`
        already preferred it for the deterrence entity; the remaining callers did
        not, and on channel 0 of such a recorder that meant the IVS rules were read
        from `VideoAnalyseRule` instead of `RemoteVideoAnalyseRule` and the
        floodlight drove the camera coaxial path instead of the recorder one.

        The model match stays as the fallback for a device that reports no class
        at all, which is what every pre-RPC2 identity path leaves behind.

        This decides the control path as well as whether the entity exists --
        an NVR channel drives deterrence through coaxialControlIO on its own
        channel number, a camera through its channel index -- so the two have to
        be decided by the same question or the entity would appear and then
        write to the wrong place.
        """
        return (
            self._channel > 0
            or self.is_recorder_host()
            or "NVR" in self.model.upper()
            or self._nvr_active_deterrence
        )

    def get_channel_number(self) -> int:
        """returns the channel number of this camera"""
        return self._channel_number

    def get_snapshot_channel(self) -> int:
        """The channel number this channel's still is fetched with.

        Separate from get_channel_number, which numbers the stream and the
        controls, because a device can number the two paths differently. On a
        Lorex LHV2008 (#1151) `snapshot.cgi` counts from 0 while RTSP counts
        from 1: its owner read `snapshot.cgi?channel=1` in a browser and got
        the second camera, and reported that every live view is right when the
        stream is numbered `index + 1`. One number cannot be right for both
        paths on that device.

        **It follows the stream unless the owner says otherwise.** The obvious
        rule -- give the still whatever the channel-0 probe concluded -- is the
        one thing that cannot be done here, because a successful snapshot on
        channel 0 has two explanations and the probe cannot tell them apart:

          - the device genuinely numbers from 0, or
          - channel 0 *aliases* channel 1 and the numbering is one-based.

        On the second kind, unticking auto-detect is the owner's only way to
        put the stream back on `index + 1`, and letting the probe keep the
        still on the probe's answer would hand them the first camera's picture
        under every other camera's name with nothing left to untick. rroller
        replayed exactly that against the first version of this: responses
        0=first, 1=first, 2=second, channel index 1, auto-detect off -- the
        stream stayed correctly on 2 and the still moved to 1.

        So the split is opt-in and the default is what the integration has
        always done, which is also what every device but the measured one
        wants. The owner reads `snapshot.cgi?channel=<n>` in a browser, sees
        which camera comes back, and ticks the box if the stills are numbered
        from zero. That is a measurement, which is what the probe is not.

        A doorbell keeps its channel number either way: channel 0 does not
        exist on a VTO.
        """
        if self.is_doorbell():
            return self._channel_number
        if self.channel_option(CONF_SNAPSHOT_CHANNEL_FROM_ZERO, False):
            return self._channel
        # Not `self._channel + 1`: the stream's number is the answer, and on a
        # genuinely zero-based device with auto-detect on that is `_channel`
        # already. Deriving it again here would disagree with the stream on the
        # devices the probe got right.
        return self._channel_number

    def get_event_key(self, event_name: str) -> str:
        """returns the event key we use for listeners. It uses the channel index to support multiple channels"""
        return "{0}-{1}".format(event_name, self._channel)

    def get_address(self) -> str:
        """returns the IP address of this camera"""
        return self._address

    def get_configuration_url(self) -> str:
        """Where the device's own web interface actually is.

        The same scheme and port the integration itself uses, because anything else
        is a guess: the device page's link was built as "http://" + address, with no
        port and always plain HTTP, so it was broken for every device on a port other
        than 80 and every device that only serves HTTPS -- on the first page somebody
        opens after adding a camera.
        """
        return self.client.base_url()

    def get_max_streams(self) -> int:
        """Returns the max number of streams supported by the device. All streams might not be enabled though"""
        return self._max_streams

    def supports_smart_motion_detection(self) -> bool:
        """True if *this channel* can do smart motion detection.

        The probe behind _supports_smart_motion_detection fetches the whole
        host-wide table with no channel argument, so it succeeds for every
        channel of an NVR whether or not that channel has the feature. On a
        sixteen channel recorder measured for this, ten channels had cameras
        and two had rows -- the other eight carried a switch that was
        permanently off and whose writes the device accepted and ignored.

        The row is the real signal, and it is already in data we fetch.
        """
        if not self._supports_smart_motion_detection:
            return False
        return self._smart_motion_row() is not None

    def supports_smart_motion_detection_amcrest(self) -> bool:
        """True if smart motion detection is supported for an amcrest device

        Matched the way is_amcrest_doorbell matches, which is the point: these
        two questions are about the same devices and disagreed. That one folds
        case and takes a prefix; this one compared the raw string exactly, so a
        doorbell reporting `DB61I` rather than `DB61i` was a doorbell to one
        check and not to the other.

        A device that falls through here is not merely missing its switch. The
        smart motion state and the write both take the non-Amcrest branch, which
        reads SmartMotionDetect -- a table an Amcrest doorbell does not have --
        so it reports nothing and its IVS rule is never touched.
        """
        model = self.model.upper()
        return model.startswith("AD410") or model.startswith("DB61")

    def supports_privacy_mode(self) -> bool:
        """True if the camera exposes the lens privacy mask over RPC2"""
        return self._supports_privacy_mode

    def is_privacy_mode_enabled(self) -> bool:
        """True if the lens privacy mask is currently enabled"""
        return self.data.get("privacy_mode_enabled", False)

    async def _async_coaxial_status_second_opinion(self, channel: int):
        """Ask RPC2 for the state CGI just refused, because they disagree.

        Measured on a DHI-NVR5464-16P-EI (#555): channel 7 answers
        `coaxialControlIO.cgi?action=getStatus` with HTTP 400 twice in the same
        minute, while `CoaxialControlIO.getStatus` over RPC2 returns a reading
        for that same channel at that same moment. A 400 is **that transport**
        refusing, not the capability being absent, so treating it as the end of
        the question hid a state the device was perfectly willing to report.

        `uses_rpc2_deterrence()` cannot cover this. It is False for every
        recorder channel by construction, and a recorder is where the split
        transports were measured.

        **Asked once per channel, and the asymmetry is deliberate.** The CGI
        refusals here recovered on their own, so that transport keeps being
        asked every poll. An RPC2 refusal is a different kind of answer: "no
        such method" and "Authority:check failure" are both measured to mean
        the firmware does not serve the call, which does not change while the
        process runs. Retrying it would add a request per refusing channel per
        poll for an answer already given, and seven channels here refuse.

        Returns the reading when RPC2 answers, and None when it does not, which
        leaves the caller's existing hold-the-last-value path untouched.
        """
        if getattr(self, "_coaxial_status_rpc2_asked", False):
            return None
        self._coaxial_status_rpc2_asked = True
        try:
            status = await self.client.async_get_coaxial_control_io_status_rpc2(channel)
        except Rpc2MethodRefused as refused:
            if rpc2_refusal_is_a_stale_login(refused):
                # The client has already discarded the expired session. Keep
                # the fallback inside this poll's refusal handling and allow
                # the next poll to ask again with a rebuilt login.
                self._coaxial_status_rpc2_asked = False
                _LOGGER.debug(
                    "%s channel %s: the RPC2 second opinion met an expired "
                    "session (%s); retry on the next poll",
                    self._address,
                    channel,
                    refused,
                )
                return None
            if rpc2_refusal_is_a_failed_login(refused):
                # The device would not accept a login, so RPC2 was never asked
                # about the siren and the answer below would be a fabrication.
                #
                # Retried, but a bounded number of times. Measured in a double:
                # seven channels refreshing together cost **one** declined login,
                # not seven, because `_shared_rpc2` registers the login future
                # before awaiting it and the poll fans out with `asyncio.gather`.
                # One per poll is still not free -- at a 30 second scan interval
                # that is ten inside the 300 second window a device locks out
                # after five failures in -- so this stops after
                # MAX_CAPABILITY_RETRIES rather than asking for ever.
                attempts = self._coaxial_status_login_refusals = (
                    self._coaxial_status_login_refusals + 1
                )
                if attempts < MAX_CAPABILITY_RETRIES:
                    self._coaxial_status_rpc2_asked = False
                _LOGGER.debug(
                    "%s channel %s: RPC2 would not accept a login (%s), so the "
                    "coaxial status was not asked over it. Attempt %s of %s",
                    self._address,
                    channel,
                    refused,
                    attempts,
                    MAX_CAPABILITY_RETRIES,
                )
                return None
            _LOGGER.debug(
                "%s channel %s: RPC2 refuses the coaxial status too (%s)",
                self._address,
                channel,
                refused,
            )
            return None
        except Exception as exception:  # pylint: disable=broad-except
            # A fallback must never be the thing that fails the poll: the
            # caller is already handling a refusal when it gets here.
            # A transport failure is not a verdict on this capability. Let a
            # later poll try again, just as it does after an expired login.
            self._coaxial_status_rpc2_asked = False
            _LOGGER.debug(
                "%s channel %s: the RPC2 coaxial status could not be read",
                self._address,
                channel,
                exc_info=exception,
            )
            return None
        except asyncio.CancelledError:
            self._coaxial_status_rpc2_asked = False
            raise
        self._coaxial_status_over_rpc2 = True
        _LOGGER.info(
            "%s channel %s refuses the siren and white light state over CGI but "
            "answers it over RPC2, so this channel now reads it there. The "
            "capability was present all along; only the transport was wrong",
            self._address,
            channel,
        )
        return status

    async def _async_coaxial_status(self, channel: int):
        """Read the siren and white light state, or give up on this poll only.

        This is one optional capability among a dozen gathered together, and the gather
        is what the coordinator's result depends on, so any exception here used to take
        the **entire entry** offline for that cycle: every entity stale, a host failure
        recorded against the shared count that all of a recorder's channels use, and the
        poll interval backed off.

        Measured on a DHI-NVR5464: `coaxialControlIO.cgi?action=getStatus` answers 400 on
        seven of its channels at various times, once for nine hours straight at about 109
        an hour. A 400 is the device understanding the request and refusing it, which is
        not a reason to report the camera as broken.

        Deliberately does **not** stop asking. The refusals here recovered on their own,
        so a capability the user may rely on must not be switched off for the life of the
        process by one bad answer. What changes is that a refusal costs a stale reading
        rather than a failed poll, and says so once rather than every two minutes.

        Covers the RPC2 transport as well as CGI, and did not (#848). An RPC2
        refusal raises Rpc2MethodRefused rather than ClientResponseError, so it
        missed the clause below, escaped the gather and became UpdateFailed on
        the first refresh: an AD410 answering CoaxialControlIO.getStatus with
        "Method not found!" never finished setup at all. Two reporters, two
        different codes, and a third device answering "Authority:check failure",
        which is measured to mean no such method rather than a permission.

        A stale login holds the last reading without deciding the capability
        is absent. The client discards the session so a later poll can retry.
        """
        try:
            if self.uses_rpc2_deterrence() or getattr(
                self, "_coaxial_status_over_rpc2", False
            ):
                return await self.client.async_get_coaxial_control_io_status_rpc2(
                    channel
                )
            return await self.client.async_get_coaxial_control_io_status(channel)
        except Rpc2MethodRefused as refused:
            if rpc2_refusal_is_a_stale_login(refused):
                # The session, not the capability, and not a reason to fail the
                # refresh either.
                #
                # This used to re-raise, on the stated grounds that letting it
                # out is what rebuilds the shared login. Measured both ways, that
                # is not so: two polls cost four login posts whichever branch
                # takes the refusal, because `_shared_rpc2` clears `holder.task`
                # in its own handler before re-raising. The session is rebuilt
                # either way, so the only thing the escape achieved was an
                # `Error fetching dahua data` for every refresh that met an
                # expired session -- which is the `code=287637505` line in
                # https://github.com/rroller/dahua/issues/1159's log.
                #
                # Reported on its own key, like the declined login below: an
                # expired session is not this device saying what it supports.
                expired = (self.client.device_key, "rpc2-session")
                if expired not in _CAPABILITY_REFUSALS_REPORTED:
                    _CAPABILITY_REFUSALS_REPORTED.add(expired)
                    _LOGGER.warning(
                        "%s had an expired RPC2 session when the siren and white "
                        "light state was read (%s). The session is rebuilt for the "
                        "next poll and those entities hold their last value until "
                        "then. Reported once per device",
                        self._address,
                        refused,
                    )
                else:
                    _LOGGER.debug(
                        "%s met an expired RPC2 session again (%s)",
                        self._address,
                        refused,
                    )
                return self._previous_coaxial_status()
            if rpc2_refusal_is_a_failed_login(refused):
                # The device would not accept a login, so it was never asked
                # about the siren at all. Reported on its own key: spending the
                # capability slot here is what kept the accurate sentence below
                # from ever being printed on a device that had met this first
                # (#1164).
                declined = (self.client.device_key, "rpc2-login")
                if declined not in _CAPABILITY_REFUSALS_REPORTED:
                    _CAPABILITY_REFUSALS_REPORTED.add(declined)
                    _LOGGER.warning(
                        "%s did not accept an RPC2 login (%s), so the siren and "
                        "white light state could not be read over RPC2 this cycle. "
                        "That is not this device saying what it supports, so those "
                        "entities hold their last value and a later poll asks "
                        "again. Reported once per device",
                        self._address,
                        refused,
                    )
                else:
                    _LOGGER.debug(
                        "%s still will not accept an RPC2 login (%s)",
                        self._address,
                        refused,
                    )
                return self._previous_coaxial_status()
            target = (self.client.device_key, "rpc2")
            if target not in _CAPABILITY_REFUSALS_REPORTED:
                _CAPABILITY_REFUSALS_REPORTED.add(target)
                _LOGGER.warning(
                    "%s refused the siren and white light state over RPC2 (%s). "
                    "That is this device saying it does not serve that call, not a "
                    "fault, so those entities will hold their last value and the "
                    "rest of this camera is unaffected. Reported once per device",
                    self._address,
                    refused,
                )
            else:
                _LOGGER.debug(
                    "%s still refuses coaxial status over RPC2 (%s)",
                    self._address,
                    refused,
                )
            return self._previous_coaxial_status()
        except ClientResponseError as error:
            if error.status not in CAPABILITY_REFUSED:
                raise
            recovered = await self._async_coaxial_status_second_opinion(channel)
            if recovered is not None:
                return recovered
            target = (self.client.device_key, channel)
            if target not in _CAPABILITY_REFUSALS_REPORTED:
                _CAPABILITY_REFUSALS_REPORTED.add(target)
                _LOGGER.warning(
                    "%s refused the siren and white light state for channel %s with "
                    "HTTP %s. That is this device saying it does not serve that here, "
                    "not a fault, so those entities will hold their last value and the "
                    "rest of this camera is unaffected. Reported once per channel",
                    self._address,
                    channel,
                    error.status,
                )
            else:
                _LOGGER.debug(
                    "%s still refuses coaxial status for channel %s (HTTP %s)",
                    self._address,
                    channel,
                    error.status,
                )
            return self._previous_coaxial_status()

    def _previous_coaxial_status(self) -> dict | None:
        """The last siren and white light reading, so a refusal holds it.

        The entities reading these say they keep their last value on a refusal,
        but the poll builds its data from scratch and the gather drops a None,
        so without this the siren switch read "off" for that cycle while the
        device was on. Only this read's own keys are carried, never every
        status key, or a stale value would overwrite a fresh one from another
        coroutine in the same gather. None when there is nothing to hold, which
        is what the gather already skips.
        """
        previous = getattr(self, "data", None) or {}
        keys = (
            "status.status.Speaker",
            "status.status.WhiteLight",
            "status.Speaker",
            "status.WhiteLight",
        )
        carried = {key: previous[key] for key in keys if key in previous}
        return carried or None

    async def _async_fetch_vth_camera_links(self) -> dict | None:
        """Poll which camera each VTO's calls open on, keeping the last answer on failure.

        Carried rather than dropped so one refused read does not empty the
        select's options under the user, the same as the preset position.
        """
        try:
            return {VTH_CAMERA_LINKS: await self.client.async_get_vth_camera_links()}
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug("Failed to fetch the VTH camera links", exc_info=exception)
            previous = (getattr(self, "data", None) or {}).get(VTH_CAMERA_LINKS)
            return None if previous is None else {VTH_CAMERA_LINKS: previous}

    def get_vth_camera_links(self) -> dict | None:
        """The links and cameras vth_camera_links describes, or None before a read."""
        return (getattr(self, "data", None) or {}).get(VTH_CAMERA_LINKS)

    def reads_vth_camera_links(self) -> bool:
        """Whether anything on this device reads the VTOInfo table.

        ⚠⚠ NAMED, and on the coordinator, because the poll's condition and the
        entities that need it must not drift apart. This read served one
        platform until #949: it was gated on `SELECT` alone, for the
        camera-link select. The per-door-station ring volume is a **number**,
        and it reads the same table, so with the gate left at `SELECT` a user
        who turns the select platform off in the entry's options gets sliders
        that are permanently unavailable, for a read nothing performs. Nothing
        would log, and the entity would simply never change.

        Found by mutation rather than by review: deleting the platform's own
        `is_indoor_monitor()` guard killed no test, and asking why led here.
        That guard is a readability echo of this one -- the data is None for
        anything that is not a monitor, because of this very method -- so the
        test that matters is this method's, not the platform's.
        """
        return self.is_indoor_monitor() and self._wanted_by(SELECT, NUMBER)

    async def _async_probe_vth_phone_settings(self) -> bool:
        """Ask an indoor monitor which call settings it has (#949, #998).

        Judged on the keys the device returned, not on whether the read
        raised: a device without the table answers emptily, so a probe that
        only caught an exception would report every monitor as having all of
        them.

        Measured on a VTH5221D (3.000.0012000.0.R): all five below are
        present. Stored per field rather than as one flag, because a monitor
        reporting four of them should get four entities rather than a fifth
        that can only ever read unknown.

        **Asked again if the monitor does not answer**, which is why this is
        `"vth_phone_settings"` in `RETRYABLE_CAPABILITIES`. The poll reads this
        table only where fields were found, so an unanswered probe used to
        close the loop for the life of the entry: no fields, nothing fetched,
        nothing to find them later, and the do not disturb switch and the four
        volumes never existed. A monitor is the device most likely to miss the
        question, since it is the one answering over DHIP (#949), where one
        session takes one call at a time.

        The read is strict for the record rather than for the retry, which is
        the distinction #1213 turned up: a refusal arriving as `{}` is popped
        by `_note_probe_answered` and leaves nothing in the dump saying the
        monitor refused, or with what status. Both readers leave a refusal
        un-retried, which is correct either way. Same URL as the lenient
        sibling, so this shares its cache entry and costs no extra request.

        Both gates live here rather than at the call site, so that setup and
        the retry apply the same one. That is @rroller's third finding on
        #1201.
        """
        if not self.is_indoor_monitor() or not self._wanted_by(SWITCH, NUMBER):
            return False
        try:
            table = await self.client.async_probe_video_talk_phone_general()
        except Exception as exception:  # pylint: disable=broad-except
            # Deliberately broad, as it was: this reaches a monitor over DHIP
            # as well as over CGI, and a probe must never be the thing that
            # fails a setup. `_note_probe_refusal` reads a status or an RPC2
            # code off whatever it is given, so anything that arrives here is
            # recorded as answered or as silent without naming its type.
            self._note_probe_refusal("vth_phone_settings", exception)
            _LOGGER.debug(
                "No call settings from the monitor at %s",
                self._address,
                exc_info=exception,
            )
            self._vth_phone_fields = frozenset()
            return False
        self._note_probe_answered("vth_phone_settings")
        prefix = "table.{0}.".format(VTH_PHONE_TABLE)
        self._vth_phone_fields = frozenset(
            field
            for field in VTH_PHONE_SETTINGS
            if table.get(prefix + field) is not None
        )
        _LOGGER.debug(
            "The monitor at %s reports call settings %s",
            self._address,
            sorted(self._vth_phone_fields) or "none",
        )
        return bool(self._vth_phone_fields)

    async def _async_retry_vth_phone_settings(self) -> bool:
        """Whether a monitor's call settings turned up that setup never got.

        Compared against what was held before the probe ran, not after: a
        retry that reports a discovery it already had rebuilds the platforms
        on every poll.
        """
        already = bool(self._vth_phone_fields)
        return await self._async_probe_vth_phone_settings() and not already

    async def _async_fetch_vth_phone_settings(self) -> dict | None:
        """Poll a monitor's call settings, keeping the last answer on a refusal.

        Wrapped for the reason every optional read in the fan-out is: the
        gather has no `return_exceptions`, so a device that stops answering
        would take the whole refresh and every entity with it (#1006).
        Carries only this table's own keys, never the whole of the last poll.

        **The strict reader, deliberately.** `async_get_config` turns an HTTP
        400, 403 or 500 into `{}`, which never reaches the handler below, so
        this returned an empty table and the next data replacement dropped
        every key the switch and the four volumes read. Letting the refusal
        raise is what makes carrying the previous answer possible, while a
        monitor that genuinely answers an empty table stays distinguishable
        from one that refused.
        """
        try:
            return await self.client.async_probe_video_talk_phone_general()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the call settings of the monitor at %s",
                self._address,
                exc_info=exception,
            )
            prefix = "table.{0}.".format(VTH_PHONE_TABLE)
            previous = {
                key: value
                for key, value in (getattr(self, "data", None) or {}).items()
                if key.startswith(prefix)
            }
            return previous or None

    async def _async_fetch_video_color(self) -> dict | None:
        """Poll the picture adjustments, keeping the last answer on a refusal.

        The probe at setup means this is only asked of a device that served the
        table, so a refusal here is a change of mind: an account whose rights
        were narrowed, or a device that has started answering 403 under load.
        Neither is a reason to fail the refresh and take every entity on the
        channel with it, which is what #1006 was.

        Carries only this table's own keys, never the whole of the last poll, so
        a stale value cannot overwrite a fresh one from another coroutine in the
        same gather -- the same rule _previous_coaxial_status follows. None when
        there is nothing to carry, which the gather already skips.
        """
        try:
            return await self.client.async_get_video_color()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the picture adjustments for channel %s",
                self._channel,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith("table.VideoColor[")
            }
            return carried or None

    async def _async_fetch_exposure_compensation(self) -> dict | None:
        """Poll VideoInExposure, carrying only its prior values on failure."""
        try:
            return await self.client.async_get_exposure_anti_flicker_config()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read Exposure Anti-Flicker for channel %s",
                self._channel,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith("table.VideoInExposure[")
            }
            return carried or None

    async def _async_fetch_exposure_anti_flicker(self) -> dict | None:
        """Compatibility name for the shared VideoInExposure poll."""
        return await self._async_fetch_exposure_compensation()

    async def _async_fetch_audio_control(self, config_name: str) -> dict | None:
        """Poll one audio table, carrying only its prior keys on refusal."""
        try:
            return await self.client.async_get_audio_config(config_name)
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read audio control %s for channel %s",
                config_name,
                self._channel,
                exc_info=exception,
            )
            prefix = audio_table_prefix(config_name)
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value for key, value in previous.items() if key.startswith(prefix)
            }
            return carried or None

    async def _async_fetch_video_image_control(self) -> dict | None:
        """Poll image controls, keeping the last answer on a refusal."""
        try:
            return await self.client.async_get_video_image_control(
                self.video_image_control_table()
            )
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read image controls for channel %s",
                self._channel,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith(f"table.{self.video_image_control_table()}[")
            }
            return carried or None

    async def _async_fetch_video_in_options(self) -> dict | None:
        """Poll VideoInOptions, keeping the last answer on a refusal.

        The probe at setup means this is only asked of a device that served the
        table, so a refusal here is a change of mind -- a permissions change
        made after setup, or a device that stops answering under load. Neither
        is a reason to fail the refresh and take every entity on the channel
        with it. Carries only this table's keys, for the reason
        `_async_fetch_video_color` gives.
        """
        try:
            return await self.client.async_get_video_in_options()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the image options for channel %s",
                self._channel,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith("table.VideoInOptions[")
            }
            return carried or None

    async def _async_fetch_video_widget(self) -> dict | None:
        """Poll overlay visibility, keeping the last answer on a refusal.

        The probe at setup means this is only asked of a device that served the
        table. A refusal here is a change of mind, which must not fail the
        refresh and take every entity on the channel with it.
        """
        try:
            return await self.client.async_get_video_widget()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the overlay visibility for channel %s",
                self._channel,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith("table.VideoWidget[")
            }
            return carried or None

    async def _async_fetch_channel_title(self) -> dict | None:
        """Poll ChannelTitle, keeping the last answer on a refusal.

        The probe means this is only asked where this channel reported a row.
        Carries only the table's keys, so a refusal does not blank the text
        field or overwrite another coroutine's fresh answer.
        """
        try:
            return await self.client.async_get_channel_title()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the channel title for channel %s",
                self._channel,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith("table.ChannelTitle[")
            }
            return carried or None

    async def _async_fetch_ivs_rules(self) -> dict | None:
        """Poll the IVS rules, keeping the last answer on a refusal.

        The recorder branch is the one that needed this. It reads the rules over
        RPC2, where a declined table arrives as `Rpc2MethodRefused` -- a
        `ConnectionError` subclass, so nothing in the fan-out treated it as an
        answer, and a recorder that stopped serving `RemoteVideoAnalyseRule`
        failed the whole refresh. Measured already in a different form: the same
        table reports a different rule Id depending on how it is read, so this
        is a read that genuinely changes its mind between polls.

        The direct-camera branch used to go through `async_get_config`, and the
        sentence that stood here said that returning `{}` for a refusal made it
        "never the exposed one". That was wrong, and in a way worth keeping a
        note of: `{}` does not fail the refresh, which is what the handler was
        written to prevent, but it drops the held rows just as completely. The
        switches went unknown on one refused read, with no exception anywhere.
        It reads strictly now, so a refusal reaches the handler and an empty
        answer still means the camera has no rules.

        Carries only this table's own keys, for the reason
        `_async_fetch_video_color` gives: a whole copy of the last poll would
        let a stale value overwrite a fresh one from another coroutine in the
        same gather.
        """
        try:
            if self.is_nvr_channel():
                return await self.client.async_get_remote_ivs_rules(self._channel)
            return await self.client.async_probe_ivs_rules()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read the IVS rules for channel %s",
                self._channel,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith(
                    ("table.VideoAnalyseRule[", "table.RemoteVideoAnalyseRule[")
                )
            }
            return carried or None

    async def _async_fetch_privacy_mode(self) -> dict:
        """Poll the privacy mode state, keeping the last known value on failure"""
        try:
            return {"privacy_mode_enabled": await self.client.async_get_privacy_mode()}
        except Exception as exception:
            _LOGGER.debug("Failed to fetch privacy mode state", exc_info=exception)
            previous = (
                self.data.get("privacy_mode_enabled", False) if self.data else False
            )
            return {"privacy_mode_enabled": previous}

    async def _async_fetch_lighting_v2(self) -> dict | None:
        """Poll the Lighting_V2 table, keeping the last answer on a refusal.

        This is the light platform's table, and it is read on two paths that
        both used to let a refusal out: the fan-out below, and the fallback
        further down for a security light or flood light on a device whose
        setup probe failed. The fan-out has no `return_exceptions`, so either
        one failed the whole refresh -- every entity on the channel
        unavailable, a host failure recorded against the count all of a
        recorder's channels share, and the poll backed off.

        The fallback path is the worse of the two, because it is reached
        *only* when `_supports_lighting_v2` is False, and that flag is set by a
        probe catching `(ClientError, TimeoutError)`. So two quite different
        devices arrive there. One whose table is genuinely refused -- 400 on a
        recorder channel, or an account without rights to it -- fails every
        poll for the life of the entry. One whose probe merely timed out does
        serve the table, and this read is the only thing that recovers its
        light, which is why the read stays rather than being deleted.

        Deliberately does not stop asking, for the reason `_async_coaxial_status`
        gives: the refusals measured on the recorder here recovered on their
        own, so a capability somebody may rely on must not be switched off for
        the process by one bad answer. What changes is that a refusal costs a
        stale reading rather than a failed poll.

        Carries only this table's own keys, never the whole of the last poll, so
        a stale value cannot overwrite a fresh one from another coroutine in the
        same gather -- the rule `_previous_coaxial_status` states. None when
        there is nothing to carry, which the gather already skips.
        """
        try:
            table = await self.client.async_get_lighting_v2()
        except Exception as exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "Could not read Lighting_V2 for channel %s",
                self._channel,
                exc_info=exception,
            )
            previous = getattr(self, "data", None) or {}
            carried = {
                key: value
                for key, value in previous.items()
                if key.startswith("table.Lighting_V2[")
            }
            return carried or None
        # Counted only here, on the path that really spoke to the device. A
        # caller comparing the count across a refresh can then tell a fresh
        # reading from the carried one above, which is otherwise invisible: see
        # `async_write_infrared_mode`, which must not learn a permanent refusal
        # from a sample that may predate the write it is checking.
        if isinstance(table, dict):
            self._note_lighting_v2_table(table)
        self._lighting_v2_samples += 1
        return table

    def get_vto_client(self) -> DahuaVTOClient | None:
        """The doorbell's client, or None when there is not a live one.

        Returns an instance of the connected VTO client if this is a VTO device.
        We need this because there's different ways to call a VTO device and the
        VTO client will handle that. For example, to hang up a call.

        `_vto_client` is only ever assigned, never cleared, so after a drop it
        goes on naming a protocol whose socket has gone -- and a doorbell
        reconnects often enough for that to be reachable. `disconnected` is the
        future the protocol resolves when its connection ends, so a client
        holding a finished one is a client there is no point handing out.
        """
        client = self._vto_client
        if client is None or client.disconnected.done():
            return None
        return client

    def get_status_value(self, key):
        v = self.data.get(f"status.status.{key}")
        if v is None:
            v = self.data.get(f"status.{key}", "")
        return v


# Which capability questions are worth asking a second time, and how.
#
# Keyed by the name `_note_probe_refusal` records, so a probe is retried by the
# same name it failed under and the two cannot drift apart. Defined here rather
# than inside the class because the values are unbound methods of it.
#
# Every one of these gates entities: an infrared light and, through
# `supports_infrared_light`, the Infrared Mode select, which are the pair
# reported in #1043, where two identical cameras on one recorder ended up with
# different entities because one probe expired and the other did not; and the
# Day/Night mode select, whose table is a host-wide read, so on a recorder one
# channel's late answer is served from the shared cache the next asks; and
# smart motion detection, which gates a switch and the Sensitivity select
# together, so a channel that lost that probe lost both of its controls.
RETRYABLE_CAPABILITIES = {
    "alarm_inputs": DahuaDataUpdateCoordinator._async_retry_alarm_inputs,
    "alarm_output": DahuaDataUpdateCoordinator._async_retry_alarm_output,
    "audio_output": DahuaDataUpdateCoordinator._async_retry_audio_output,
    AUDIO_CONTROLS["microphone_volume"][
        3
    ]: DahuaDataUpdateCoordinator._async_retry_audio_input_volume,
    AUDIO_CONTROLS["speaker_volume"][
        3
    ]: DahuaDataUpdateCoordinator._async_retry_audio_output_volume,
    AUDIO_CONTROLS["noise_filter"][
        3
    ]: DahuaDataUpdateCoordinator._async_retry_audio_in_denoise,
    "coaxial_control": DahuaDataUpdateCoordinator._async_retry_coaxial_control,
    "cloud_connection": DahuaDataUpdateCoordinator._async_retry_cloud_connection,
    "h265_auto_switch": DahuaDataUpdateCoordinator._async_retry_h265_auto_switch,
    "doorbell_chime": DahuaDataUpdateCoordinator._async_retry_doorbell_chime,
    "intelli_tour": DahuaDataUpdateCoordinator._async_retry_intelli_tour,
    "cloud_upgrade": DahuaDataUpdateCoordinator._async_retry_cloud_upgrade,
    "channel_title": DahuaDataUpdateCoordinator._async_retry_channel_title,
    "day_night_color": DahuaDataUpdateCoordinator._async_retry_day_night_color,
    "disarming_linkage": DahuaDataUpdateCoordinator._async_retry_disarming_linkage,
    "encode": DahuaDataUpdateCoordinator._async_retry_encode,
    "event_notifications": DahuaDataUpdateCoordinator._async_retry_event_notifications,
    "lighting": DahuaDataUpdateCoordinator._async_retry_lighting,
    "lighting_v2": DahuaDataUpdateCoordinator._async_retry_lighting_v2,
    "lighting_schemes": DahuaDataUpdateCoordinator._async_retry_lighting_schemes,
    "profile_mode": DahuaDataUpdateCoordinator._async_retry_profile_mode,
    "profile_schedule": DahuaDataUpdateCoordinator._async_retry_profile_schedule,
    "smart_motion_detect": DahuaDataUpdateCoordinator._async_retry_smart_motion_detect,
    "storage": DahuaDataUpdateCoordinator._async_retry_storage,
    "vth_phone_settings": DahuaDataUpdateCoordinator._async_retry_vth_phone_settings,
    # Spelled with a space because that is the name `_note_probe_refusal`
    # already records it under, and the registry is keyed by that name so a
    # probe is retried under the name it failed under. Renaming it would
    # also rename the field the diagnostics dump has been reporting.
    "system load": DahuaDataUpdateCoordinator._async_retry_system_load,
    "video_color": DahuaDataUpdateCoordinator._async_retry_video_color,
    "exposure_anti_flicker": DahuaDataUpdateCoordinator._async_retry_exposure_anti_flicker,
    "exposure_mode": DahuaDataUpdateCoordinator._async_retry_exposure_mode,
    "exposure_compensation": DahuaDataUpdateCoordinator._async_retry_exposure_compensation,
    "video_image_control": DahuaDataUpdateCoordinator._async_retry_video_image_control,
    "video_widget": DahuaDataUpdateCoordinator._async_retry_video_widget,
    "video_in_day_night": DahuaDataUpdateCoordinator._async_retry_video_in_day_night,
}
