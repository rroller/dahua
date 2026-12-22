"""Constants for Dahua."""

# Base component constants
NAME = "Dahua"
DOMAIN = "dahua"
DOMAIN_DATA = f"{DOMAIN}_data"
ATTRIBUTION = "Data provided by https://ronnieroller.com"
ISSUE_URL = "https://github.com/rroller/dahua/issues"
# Handed to the add dialog's closing message as a placeholder: hassfest
# refuses a URL written into a translation string.
REPOSITORY_URL = "https://github.com/rroller/dahua"

# Icons - https://materialdesignicons.com/

# Device classes - https://www.home-assistant.io/integrations/binary_sensor/#device-class
MOTION_SENSOR_DEVICE_CLASS = "motion"
SAFETY_DEVICE_CLASS = "safety"
TAMPER_DEVICE_CLASS = "tamper"
CONNECTIVITY_DEVICE_CLASS = "connectivity"
SOUND_DEVICE_CLASS = "sound"
DOOR_DEVICE_CLASS = "door"

# Platforms
BINARY_SENSOR = "binary_sensor"
SWITCH = "switch"
LIGHT = "light"
CAMERA = "camera"
SELECT = "select"
BUTTON = "button"
SENSOR = "sensor"
EVENT = "event"
NUMBER = "number"
UPDATE = "update"
TIME = "time"
TEXT = "text"
VIDEO_COLOR_STYLE_VALUE_BY_OPTION = {
    "Soft": "Gentle",
    "Standard": "Standard",
    "Vivid": "Flamboyant",
}
VIDEO_COLOR_STYLE_OPTIONS = tuple(VIDEO_COLOR_STYLE_VALUE_BY_OPTION)
VIDEO_COLOR_STYLE_OPTION_BY_VALUE = {
    value: option for option, value in VIDEO_COLOR_STYLE_VALUE_BY_OPTION.items()
}
EXPOSURE_ANTI_FLICKER_VALUE_BY_OPTION = {"outdoor": 0, "50_hz": 1, "60_hz": 2}
EXPOSURE_ANTI_FLICKER_OPTIONS = tuple(EXPOSURE_ANTI_FLICKER_VALUE_BY_OPTION)
EXPOSURE_ANTI_FLICKER_OPTION_BY_VALUE = {
    value: option for option, value in EXPOSURE_ANTI_FLICKER_VALUE_BY_OPTION.items()
}
# What the doorbell chime select writes to ExternalDoorBell, as (Type, Time)
# (#1258). Each pair is one a doorbell has been seen to hold and act on,
# measured on an AD410 by @prashker: Mechanical is what the Amcrest app
# writes and puts back, Digital is the app's write with its 5 second option,
# and Type -1 silenced the mechanical chime while the press still reached
# Home Assistant. `Enable` is not written: false left the chime ringing, so
# it decides nothing.
DOORBELL_CHIME_WRITES = {"mechanical": (1, 0), "digital": (2, 5), "none": (-1, 0)}
DOORBELL_CHIME_OPTIONS = tuple(DOORBELL_CHIME_WRITES)
# Read by Type alone: the device answers it as text, and Time is the digital
# chime's length rather than which chime it is.
DOORBELL_CHIME_OPTION_BY_TYPE = {
    str(chime_type): option
    for option, (chime_type, _seconds) in DOORBELL_CHIME_WRITES.items()
}
# This profile Mode mapping is separate from VideoInOptions.ExposureMode. Keep
# the accepted values explicit; an unrecognized value is never inferred as Manual.
EXPOSURE_MODE_VALUE_BY_OPTION = {
    "Auto": 0,
    "Gain Priority": 7,
    "Shutter Priority": 8,
    "Manual": 4,
}
EXPOSURE_MODE_OPTION_BY_VALUE = {
    value: option for option, value in EXPOSURE_MODE_VALUE_BY_OPTION.items()
}
EXPOSURE_MODE_OPTIONS = tuple(EXPOSURE_MODE_VALUE_BY_OPTION)
LEGACY_EXPOSURE_MODE_VALUE_BY_OPTION = {
    "Auto": 0,
    "Gain Priority": 1,
    "Shutter Priority": 2,
}
LEGACY_EXPOSURE_MODE_OPTION_BY_VALUE = {
    value: option for option, value in LEGACY_EXPOSURE_MODE_VALUE_BY_OPTION.items()
}
LEGACY_EXPOSURE_MODE_OPTIONS = tuple(LEGACY_EXPOSURE_MODE_VALUE_BY_OPTION)
EXPOSURE_MODE_OPTIONS_BY_ANTI_FLICKER = {
    0: EXPOSURE_MODE_OPTIONS,
    1: ("Auto", "Manual"),
    2: ("Auto", "Manual"),
}
EXPOSURE_COMPENSATION_MIN = 0
EXPOSURE_COMPENSATION_MAX = 100
EXPOSURE_COMPENSATION_STEP = 1

# The three image orientation fields, and the tables that carry them.
#
# A camera keeps Flip, Mirror and Rotate90 in `VideoImageControl`. A doorbell
# has the same hardware and the same three fields, but keeps them among the
# picture settings in `VideoInOptions` and answers an empty table for
# `VideoImageControl`, so the mirror switch and the rotation select were never
# built for it. Measured on a VTO2000A at 3.120.0000.0.R, where its own web
# page reads and writes `VideoInOptions[0].Mirror` and `.Flip`.
#
# Order matters: the first table that reports a field wins, so a camera that
# serves both is read exactly where it was read before.
VIDEO_IMAGE_CONTROL_FIELDS = ("Flip", "Rotate90", "Mirror")
VIDEO_IMAGE_CONTROL_TABLES = ("VideoImageControl", "VideoInOptions")
VIDEO_IMAGE_CONTROL_TABLE = VIDEO_IMAGE_CONTROL_TABLES[0]
PLATFORMS = [
    BINARY_SENSOR,
    SWITCH,
    LIGHT,
    CAMERA,
    SELECT,
    BUTTON,
    SENSOR,
    EVENT,
    NUMBER,
    UPDATE,
    TIME,
    TEXT,
]


# Configuration and options
CONF_ENABLED = "enabled"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_ADDRESS = "address"
CONF_PORT = "port"
CONF_RTSP_PORT = "rtsp_port"
CONF_EVENTS = "events"
CONF_NAME = "name"
CONF_CHANNEL = "channel"
CONF_AUTO_DETECT_CHANNEL = "auto_detect_channel"
# Numbers the still independently of the stream, for a device that numbers
# snapshot.cgi and RTSP differently (#1151). Off by default, so the still keeps
# following the stream's number on every device that has not been measured: the
# channel-0 probe cannot tell genuine zero-based numbering from channel 0
# aliasing channel 1, so it must not decide this on its own.
CONF_SNAPSHOT_CHANNEL_FROM_ZERO = "snapshot_channel_from_zero"
# Which other channels of a recorder to add alongside the one being set up.
CONF_EXTRA_CHANNELS = "extra_channels"
# Take every channel discovery found, without ticking sixteen boxes.
CONF_ALL_CHANNELS = "all_channels"
# Which Home Assistant area this device belongs in, as an area_id. Chosen while
# adding a recorder, so ten channels do not arrive unfiled.
CONF_AREA = "area"
CONF_USE_HTTPS = "use_https"
CONF_SCAN_INTERVAL = "scan_interval"
# Prototype: route config reads over RPC2's session instead of a fresh digest
# handshake per call. Off by default -- see #636.
CONF_USE_RPC2 = "use_rpc2"
# This device serves no HTTP at all, so every read goes over DHIP on 5000
# (#949). An indoor monitor: a VTH5221D has only 5000 and 37777 open. Written
# by the add flow, which is the only place that can tell "no web server" apart
# from "camera is switched off", since both answer connection-refused.
CONF_RPC2_OVER_DHIP = "rpc2_over_dhip"
# Internal identity policy, persisted after a monitor adopts its real serial.
CONF_REQUIRE_REPORTED_SERIAL = "require_reported_serial"
# An indoor monitor's call settings (#949, #998), as the device names them.
# Measured on a VTH5221D (3.000.0012000.0.R), where all five are present.
# One list, shared by the probe that decides which exist and by the two
# platforms that create entities from the answer, so the three cannot drift.
VTH_SILENCE_FIELD = "SilenceEnable"
# The volumes, as the device names them. The translation keys live beside the
# entities in number.py, where the two name scanners can read them out of a
# literal table; `test_monitor_call_settings.py` checks the two agree, so a
# field added in one place cannot go missing from the other.
VTH_VOLUME_FIELD_NAMES = (
    "RingVolume",
    "VthRingVolume",
    "TalkVolume",
    "AlarmVolume",
)
VTH_PHONE_SETTINGS = (VTH_SILENCE_FIELD,) + VTH_VOLUME_FIELD_NAMES
# Some recorders push IVS/SMD events over the CGI stream but expose ordinary
# VideoMotion only through eventManager's current-state endpoint.
CONF_POLL_VIDEO_MOTION = "poll_video_motion"
CONF_NVR_ACTIVE_DETERRENCE = "nvr_active_deterrence"
CONF_MANUAL_SIREN = "manual_siren"
CONF_MANUAL_SECURITY_LIGHT = "manual_security_light"
# Ask go2rtc not to open the RTSP talk channel. It otherwise holds it for as
# long as HA streams, which puts doorbells in a call state -- see #595.
CONF_DISABLE_BACKCHANNEL = "disable_backchannel"
# Or keep the backchannel open on only one stream (Main, Sub, or Sub 2) so
# watching another stream live does not steal the camera's single backchannel
# (#1253).
CONF_BACKCHANNEL_STREAM = "backchannel_stream"
BACKCHANNEL_STREAM_ALL = "all"
BACKCHANNEL_STREAM_MAIN = "main"
BACKCHANNEL_STREAM_SUB = "sub"
BACKCHANNEL_STREAM_SUB_2 = "sub_2"
BACKCHANNEL_STREAMS = (
    BACKCHANNEL_STREAM_ALL,
    BACKCHANNEL_STREAM_MAIN,
    BACKCHANNEL_STREAM_SUB,
    BACKCHANNEL_STREAM_SUB_2,
)
DEFAULT_BACKCHANNEL_STREAM = BACKCHANNEL_STREAM_ALL

# The user has looked at live view, found H.265 plays fine in the browsers they
# use, and asked to stop being warned about it (#1138). Per entry, so one
# recorder's decision does not silence another's, and an option rather than a
# hidden store so it can be undone in the same place it is seen.
CONF_ACCEPT_H265 = "accept_h265"
CONF_AUTHORIZED_PLATES = "authorized_plates"
CONF_AUTHORIZED_HOLD_TIME = "authorized_hold_time"

# Settings that belong to one channel rather than to the host.
#
# `channel_option` reads a channel's own answer before the entry's, and a merged
# recorder's channel keeps its answer in its subentry's data. So this is the set of
# keys the #827 migration has to carry across: a key that belongs here and is left
# behind reverts to whatever was stored when the camera was added, and a key that
# does not belong here would be frozen per channel instead of following the host.
#
# test_channel_options_survive_the_merge.py scans the package for every key read
# through channel_option, _channel_first or events_for_channel and fails if one is
# missing from here, so a new per-channel option cannot be added without it.
# Labels to put on every device this entry creates. Entry wide on purpose: a
# recorder's twelve channels are twelve devices and the point of the option is
# to label them together. Deliberately NOT in CHANNEL_OPTION_KEYS below, which
# is for settings that differ per channel -- the area is one of those, this is
# not.
CONF_LABELS = "labels"

CHANNEL_OPTION_KEYS = frozenset(
    {
        CONF_AREA,
        CONF_AUTHORIZED_HOLD_TIME,
        CONF_AUTHORIZED_PLATES,
        CONF_AUTO_DETECT_CHANNEL,
        CONF_BACKCHANNEL_STREAM,
        CONF_DISABLE_BACKCHANNEL,
        CONF_EVENTS,
        CONF_MANUAL_SECURITY_LIGHT,
        CONF_MANUAL_SIREN,
        CONF_NVR_ACTIVE_DETERRENCE,
        CONF_SNAPSHOT_CHANNEL_FROM_ZERO,
    }
)

# Events
EVENT_DAHUA_ANPR_RECOGNIZED = "dahua_anpr_recognized"
# Fired for every face the device reports starting to see, recognised or not,
# with `recognized` saying which (#1089).
EVENT_DAHUA_FACE_RECOGNITION = "dahua_face_recognition"

# Defaults
DEFAULT_NAME = "Dahua"
# What an entry subscribes to when nothing has ever said otherwise. Lives here
# rather than in config_flow because __init__ needs it too, and config_flow
# imports __init__ back.
DEFAULT_EVENTS = [
    "VideoMotion",
    "CrossLineDetection",
    "AlarmLocal",
    "VideoLoss",
    "VideoBlind",
    "AudioMutation",
    "CrossRegionDetection",
    "SmartMotionHuman",
    "SmartMotionVehicle",
]
DEFAULT_AUTHORIZED_HOLD_TIME = 60
# How often the coordinator polls each device for its settings. Events do not
# come from polling - they arrive on the event stream - so this only paces the
# configuration read-back.
DEFAULT_SCAN_INTERVAL = 30
# Below this the polling costs more than it tells you, especially on an NVR
# where every channel is a separate entry against the same host.
MIN_SCAN_INTERVAL = 10
# How long a read of the device's cloud upgrade record is reused. The device
# only rewrites that record after its own OTA check (daily by default), so the
# informational update entity does not need it re-read on every poll. The
# record is host-wide, but the reuse is per channel that reads it.
FIRMWARE_UPGRADE_REFRESH_SECONDS = 6 * 60 * 60

STARTUP_MESSAGE = f"""
-------------------------------------------------------------------
{NAME}
This is a custom integration for Dahua cameras!
If you have any issues with this you need to open an issue here:
{ISSUE_URL}
-------------------------------------------------------------------
"""


# Every configuration table this integration can change, which is what a backup
# of it has to cover. A Dahua config write is often not reversible from here --
# VideoAnalyseRule enables over CGI and will not disable, and several writes are
# accepted and ignored -- so the value of this is being able to read back what a
# setting was before something changed it.
#
# Not hand-maintained: test_the_backup_covers_what_can_be_changed.py reads every
# setConfig table name out of client.py and fails if one is missing from here.
# A list of what another file does goes stale the moment that file grows, which
# is the whole reason the test exists rather than a comment asking nicely.
#
# Read-only tables are deliberately absent. A backup is for things that can be
# put back; diagnostics already reports the rest, and the get_config service
# reads any table at all.
BACKED_UP_TABLES = (
    "AudioInDenoise",
    "AudioInputVolume",
    "AudioOutputVolume",
    "ChannelTitle",
    "DisableEventNotify",
    "DisableLinkage",
    # The doorbell chime the chime select writes (#1258).
    "ExternalDoorBell",
    "FloodLightMode",
    # The AI tour plan the tour switch starts and stops (#1051). The switch
    # writes only Enable, but the backup takes the table, so a restore brings
    # back the plan itself as well.
    "IntelliTour",
    # The privacy mask on the cameras that have one, measured on an
    # IP4M-1041W. Found by the guard test rather than by me: the first
    # version of its scan only matched a table named straight after
    # `action=setConfig&`, and this one is appended to the URL further
    # along, so the backup would have shipped without it.
    "LeLensMask",
    "LightGlobal",
    "Lighting",
    "LightingScheme",
    "Lighting_V2",
    "MotionDetect",
    "PrivacyMasking",
    "RecordMode",
    "SmartMotionDetect",
    "SyncLocalityConfig",
    # The cloud connection the cloud switch writes (#591). Its neighbours
    # in that table are not settings, which is what REDACTED_BACKUP_FIELDS
    # below is for.
    "VSP_PaaS",
    "VideoAnalyseRule",
    "VideoColor",
    "VideoImageControl",
    "VideoInDayNight",
    "VideoInExposure",
    "VideoInMode",
    "VideoInOptions",
    "VideoWidget",
)


# Every event code a user can subscribe to, in the order the selection list
# shows them. `All` is the device's own catch-all rather than a code it ever
# sends, which is why every consumer filters it out.
#
# Here rather than in config_flow.py, which is where it used to live, because
# three other modules need the same list: binary_sensor.py builds the set of
# codes it ships a translation for from it, client.py expands `All` for the
# RPC2 event poll, and the config flow offers it. binary_sensor.py held its
# own copy of all 41 codes, so adding one meant editing two files and nothing
# failed if you edited one.
ALL_EVENTS = [
    "VideoMotion",
    "VideoLoss",
    "AlarmLocal",
    "CrossLineDetection",
    "CrossRegionDetection",
    "AudioMutation",
    "SmartMotionHuman",
    "SmartMotionVehicle",
    "DoorbellPressed",
    "VideoBlind",
    "AudioAnomaly",
    "VideoMotionInfo",
    "NewFile",
    "IntelliFrame",
    "LeftDetection",
    "TakenAwayDetection",
    "VideoAbnormalDetection",
    "FaceDetection",
    "FaceRecognition",
    "HumanTrait",
    "VideoUnFocus",
    "WanderDetection",
    "RioterDetection",
    "ParkingDetection",
    "MoveDetection",
    "StorageNotExist",
    "StorageFailure",
    "StorageLowSpace",
    "AlarmOutput",
    "InterVideoAccess",
    "NTPAdjustTime",
    "TimeChange",
    "MDResult",
    "HeatImagingTemper",
    "CrowdDetection",
    "FireWarning",
    "FireWarningInfo",
    "ObjectPlacementDetection",
    "ObjectRemovalDetection",
    "All",
    "Traffic",
    "TrafficJunction",
    "TrafficSnapshot",
]
# Fields that identify the device to Dahua's cloud rather than configure
# anything. A backup is a file somebody attaches to a bug report, and
# VSP_PaaS carries the device's cloud key, its serial and its cloud login.
# Matched on the field name, the part after the last dot, so the same rule
# covers a table added later that carries one of them.
REDACTED_BACKUP_FIELDS = frozenset(
    {"AbHash", "CheckCode", "Key", "Password", "SN", "UUID", "Username"}
)
