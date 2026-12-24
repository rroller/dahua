"""The unique_id of every entity, written down.

A unique_id is a promise. Change one and Home Assistant does not rename the
entity -- it orphans the old registry row and creates a second entity beside
it, so the user loses the name they gave it, the area, the icon, the history
under the old entity_id, and every automation that referred to it.

Nothing in this integration declares these strings. Each one is assembled at
runtime from the serial number, the channel index and a per-entity suffix, in
five separate modules. This file is the only place they exist as literals, so
that a change to how they are assembled has to be a change here too.

The channels are not arbitrary: 0 is the single-camera case and the one with
the irregular rule, and 1, 2 and 11 are NVR channels, 11 being the far end of
a real eleven-channel install.
"""

import pytest
from types import SimpleNamespace

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua import binary_sensor as bs_module
from custom_components.dahua import button as button_module
from custom_components.dahua import camera as camera_module
from custom_components.dahua import light as light_module
from custom_components.dahua import select as select_module
from custom_components.dahua import switch as switch_module
from custom_components.dahua.binary_sensor import DahuaEventSensor
from custom_components.dahua.button import (
    DahuaCancelCallButton,
    DahuaOpenDoorButton,
    DahuaRebootButton,
)
from custom_components.dahua.camera import DahuaCamera
from custom_components.dahua.entity import DahuaBaseEntity
from custom_components.dahua.light import (
    AmcrestRingLight,
    DahuaIlluminator,
    DahuaInfraredLight,
    DahuaSecurityLight,
    FloodLight,
)
from custom_components.dahua.select import (
    DahuaCameraPresetPositionSelect,
    DahuaDayNightModeSelect,
    DahuaEncodeAudioSourceSelect,
    DahuaInfraredModeSelect,
    DahuaDoorbellChimeSelect,
    DahuaDoorbellLightSelect,
    DahuaExposureAntiFlickerSelect,
    DahuaExposureModeSelect,
    DahuaImageRotationSelect,
    DahuaLightingSchemeSelect,
    DahuaProfileManagementSelect,
    DahuaSmartMotionSensitivitySelect,
    DahuaVideoColorStyleSelect,
    DahuaVthCameraLinkSelect,
    DahuaVtoRingToneSelect,
    DahuaWideDynamicRangeSelect,
)
from custom_components.dahua.switch import (
    DahuaAlarmOutputSwitch,
    DahuaAudioNoiseFilterSwitch,
    DahuaAllChannelTitlesOverlaySwitch,
    DahuaChannelTitleOverlaySwitch,
    DahuaCloudConnectionSwitch,
    DahuaH265AutoSwitch,
    DahuaCustomTitleOverlaySwitch,
    DahuaEncodeAudioSwitch,
    DahuaIntelliTourSwitch,
    DahuaIVSRuleSwitch,
    DahuaMirrorSwitch,
    DahuaMonitorSilenceSwitch,
    DahuaTimestampOverlaySwitch,
    DahuaDisarmingEventNotificationsLinkageBinarySwitch,
    DahuaDisarmingLinkageBinarySwitch,
    DahuaMotionDetectionBinarySwitch,
    DahuaPrivacyModeBinarySwitch,
    DahuaSirenBinarySwitch,
    DahuaSmartMotionDetectionBinarySwitch,
)
from custom_components.dahua.update import DahuaFirmwareUpdateEntity

SERIAL = "4L03CB4PAZC9E8F"

CHANNELS = [0, 1, 2, 11]

# The serial the coordinator reports for a channel. Channel 0 is bare, and it
# has to stay bare: every single-camera install ever set up has entities keyed
# on it with no suffix.
GOLDEN_SERIALS = {
    0: "4L03CB4PAZC9E8F",
    1: "4L03CB4PAZC9E8F_1",
    2: "4L03CB4PAZC9E8F_2",
    11: "4L03CB4PAZC9E8F_11",
}


# --- the coordinator's half -------------------------------------------------


@pytest.mark.parametrize("channel", CHANNELS)
def test_the_serial_a_channel_reports(channel):
    coordinator = object.__new__(DahuaDataUpdateCoordinator)
    coordinator._channel = channel
    coordinator._serial_number = SERIAL

    assert coordinator.get_serial_number() == GOLDEN_SERIALS[channel]


def test_channel_zero_is_bare_and_the_others_are_not():
    """Stated on its own because it is the irregularity, not a typo."""
    assert GOLDEN_SERIALS[0] == SERIAL
    assert all(GOLDEN_SERIALS[c] != SERIAL for c in CHANNELS if c != 0)


# --- building real entities -------------------------------------------------


class _Client:
    @staticmethod
    def to_stream_name(subtype):
        if subtype == 0:
            return "Main"
        if subtype == 1:
            return "Sub"
        return "Sub" + str(subtype)

    @staticmethod
    def get_rtsp_stream_url(channel, subtype):
        return "rtsp://host/cam?channel=%s&subtype=%s" % (channel, subtype)


class _Coordinator:
    """Reports identity through the real coordinator's own method."""

    def __init__(self, channel):
        self._channel = channel
        self._serial_number = SERIAL
        self._channel_number = channel + 1
        self.client = _Client()

    get_serial_number = DahuaDataUpdateCoordinator.get_serial_number
    # The box's serial, with no channel on it. What an entity belonging to
    # the chassis rather than to a camera keys on.
    get_device_serial_number = DahuaDataUpdateCoordinator.get_device_serial_number

    def get_alarm_output_slots(self):
        return 1

    def get_alarm_output_name(self, output=0):
        return "Alarm output %d" % (output + 1)

    # Borrowed the same way, because entity code now asks the coordinator for its
    # channel's settings rather than reading the entry's options directly. A fake
    # that answered differently would be testing the fake.
    channel_option = DahuaDataUpdateCoordinator.channel_option
    _channel_config: dict = {}
    config_entry = SimpleNamespace(options={})

    def get_channel(self):
        return self._channel

    def get_channel_number(self):
        return self._channel_number

    def get_device_name(self):
        return "Front Street"

    # The row the noise filter's capability probe settled on, read through the
    # real coordinator's method for the same reason as channel_option above.
    audio_control_owner = DahuaDataUpdateCoordinator.audio_control_owner
    _audio_control_owners = {"noise_filter": 2}


class _Entry:
    title = "Front Street"
    options = {}


@pytest.fixture(autouse=True)
def _skip_ha_plumbing(monkeypatch):
    """Build the real entities, skipping only Home Assistant's own __init__."""
    for module in (
        bs_module,
        button_module,
        camera_module,
        light_module,
        select_module,
        switch_module,
    ):
        monkeypatch.setattr(
            module.DahuaBaseEntity,
            "__init__",
            lambda self, c, e: setattr(self, "_coordinator", c),
        )
    monkeypatch.setattr(bs_module.BinarySensorEntity, "__init__", lambda self: None)
    monkeypatch.setattr(select_module.SelectEntity, "__init__", lambda self: None)
    monkeypatch.setattr(camera_module.Camera, "__init__", lambda self: None)


def _audio_key(coordinator, format_type, format_index, field="AudioEnable"):
    """The Encode key the device answers with for one format's audio field.

    Spelled the way the coordinator stores it, since the entity keeps it to
    read its own value. It plays no part in the id, which is the point: a key
    and an id are different promises and this file only guards the second.
    """
    return "table.Encode[%s].%s[%s].%s" % (
        coordinator.get_channel(),
        format_type,
        format_index,
        field,
    )


def _bare(cls, coordinator, **attributes):
    """A class whose id comes from the base entity and takes no constructor.

    Or whose constructor reads state this file has no reason to fake (a door
    station's name, a camera's list of lighting schemes): `attributes` are the
    ones its id is made from, set as the constructor sets them.
    """
    entity = object.__new__(cls)
    entity._coordinator = coordinator
    for name, value in attributes.items():
        setattr(entity, name, value)
    return entity


# Every unique_id this integration produces is a golden serial above followed
# by exactly one of these. The builder is what the platform module actually
# calls, so a constructor that starts computing the suffix differently is
# caught here.
GOLDEN_SUFFIXES = [
    # binary_sensor.py -- one per event the camera reports
    ("", lambda c: DahuaEventSensor(c, _Entry(), "VideoMotion")),
    (
        "_cross_line_alarm",
        lambda c: DahuaEventSensor(c, _Entry(), "CrossLineDetection"),
    ),
    (
        "_smart_motion_human",
        lambda c: DahuaEventSensor(c, _Entry(), "SmartMotionHuman"),
    ),
    (
        "_smart_motion_vehicle",
        lambda c: DahuaEventSensor(c, _Entry(), "SmartMotionVehicle"),
    ),
    ("_alarm_local", lambda c: DahuaEventSensor(c, _Entry(), "AlarmLocal")),
    ("_button_pressed", lambda c: DahuaEventSensor(c, _Entry(), "DoorbellPressed")),
    # camera.py -- one per stream
    ("_Main", lambda c: DahuaCamera(c, 0, _Entry())),
    ("_Sub", lambda c: DahuaCamera(c, 1, _Entry())),
    ("_Sub2", lambda c: DahuaCamera(c, 2, _Entry())),
    # switch.py
    ("_motion_detection", lambda c: _bare(DahuaMotionDetectionBinarySwitch, c)),
    ("_disarming", lambda c: _bare(DahuaDisarmingLinkageBinarySwitch, c)),
    (
        "_event_notifications",
        lambda c: _bare(DahuaDisarmingEventNotificationsLinkageBinarySwitch, c),
    ),
    (
        "_smart_motion_detection",
        lambda c: _bare(DahuaSmartMotionDetectionBinarySwitch, c),
    ),
    ("_siren", lambda c: _bare(DahuaSirenBinarySwitch, c)),
    ("_privacy_mode", lambda c: _bare(DahuaPrivacyModeBinarySwitch, c)),
    ("_mirror", lambda c: _bare(DahuaMirrorSwitch, c)),
    ("_timestamp_overlay", lambda c: _bare(DahuaTimestampOverlaySwitch, c)),
    ("_channel_title_overlay", lambda c: _bare(DahuaChannelTitleOverlaySwitch, c)),
    ("_custom_title_overlay", lambda c: _bare(DahuaCustomTitleOverlaySwitch, c)),
    ("_vth_silence", lambda c: _bare(DahuaMonitorSilenceSwitch, c)),
    ("_intelli_tour", lambda c: _bare(DahuaIntelliTourSwitch, c)),
    ("_cloud_connection", lambda c: _bare(DahuaCloudConnectionSwitch, c)),
    # The owner is the audio row the probe found, not the channel.
    ("_noise_filter_2", lambda c: DahuaAudioNoiseFilterSwitch(c, _Entry())),
    # The rule's own channel and Dahua Id, so a renamed or reordered rule
    # keeps its entity.
    (
        "_ivs_rule_4_7",
        lambda c: DahuaIVSRuleSwitch(
            c, _Entry(), {"channel": 4, "id": 7, "name": "Gate line"}
        ),
    ),
    # One per audio field the channel reports under Encode. A channel can hold
    # MainFormat[0..3] and ExtraFormat[0..2] at once, so these are the entities
    # that collide with each other when an id is not read.
    (
        "_audio_mainformat_0",
        lambda c: DahuaEncodeAudioSwitch(
            c, _Entry(), "MainFormat", 0, _audio_key(c, "MainFormat", 0)
        ),
    ),
    (
        "_audio_extraformat_0",
        lambda c: DahuaEncodeAudioSwitch(
            c, _Entry(), "ExtraFormat", 0, _audio_key(c, "ExtraFormat", 0)
        ),
    ),
    (
        "_audio_extraformat_1",
        lambda c: DahuaEncodeAudioSwitch(
            c, _Entry(), "ExtraFormat", 1, _audio_key(c, "ExtraFormat", 1)
        ),
    ),
    # light.py
    ("_infrared", lambda c: DahuaInfraredLight(c, _Entry())),
    ("_illuminator", lambda c: DahuaIlluminator(c, _Entry())),
    ("_ring_light", lambda c: AmcrestRingLight(c, _Entry())),
    ("_flood_light", lambda c: FloodLight(c, _Entry())),
    (
        "_security",
        lambda c: DahuaSecurityLight(c, _Entry(), translation_key="security_light"),
    ),
    # button.py
    ("_reboot", lambda c: _bare(DahuaRebootButton, c)),
    ("_open_door", lambda c: _bare(DahuaOpenDoorButton, c)),
    ("_cancel_call", lambda c: _bare(DahuaCancelCallButton, c)),
    # select.py
    ("_security_light", lambda c: DahuaDoorbellLightSelect(c, _Entry())),
    ("_preset_position", lambda c: DahuaCameraPresetPositionSelect(c, _Entry())),
    (
        "_1_preset_position",
        lambda c: DahuaCameraPresetPositionSelect(c, _Entry(), rpc2_channel=1),
    ),
    ("_day_night_mode", lambda c: DahuaDayNightModeSelect(c, _Entry())),
    ("_infrared_mode", lambda c: DahuaInfraredModeSelect(c, _Entry())),
    (
        "_audio_source_mainformat_0",
        lambda c: DahuaEncodeAudioSourceSelect(
            c,
            _Entry(),
            "MainFormat",
            0,
            _audio_key(c, "MainFormat", 0, "Audio.AudioSource"),
        ),
    ),
    (
        "_audio_source_extraformat_0",
        lambda c: DahuaEncodeAudioSourceSelect(
            c,
            _Entry(),
            "ExtraFormat",
            0,
            _audio_key(c, "ExtraFormat", 0, "Audio.AudioSource"),
        ),
    ),
    (
        "_audio_source_extraformat_1",
        lambda c: DahuaEncodeAudioSourceSelect(
            c,
            _Entry(),
            "ExtraFormat",
            1,
            _audio_key(c, "ExtraFormat", 1, "Audio.AudioSource"),
        ),
    ),
    (
        "_smart_motion_sensitivity",
        lambda c: DahuaSmartMotionSensitivitySelect(c, _Entry()),
    ),
    ("_image_rotation", lambda c: DahuaImageRotationSelect(c, _Entry())),
    ("_image_wide_dynamic_range", lambda c: DahuaWideDynamicRangeSelect(c, _Entry())),
    ("_image_exposure_mode", lambda c: DahuaExposureModeSelect(c, _Entry())),
    ("_video_color_style", lambda c: DahuaVideoColorStyleSelect(c, _Entry())),
    ("_profile_management", lambda c: DahuaProfileManagementSelect(c, _Entry())),
    ("_exposure_anti_flicker", lambda c: DahuaExposureAntiFlickerSelect(c, _Entry())),
    ("_doorbell_chime", lambda c: _bare(DahuaDoorbellChimeSelect, c)),
    ("_lighting_scheme", lambda c: _bare(DahuaLightingSchemeSelect, c)),
    # One per door station an indoor monitor knows, keyed on its slot name in
    # lower case.
    (
        "_vto_ring_tone_vto001",
        lambda c: _bare(DahuaVtoRingToneSelect, c, _vto="VTO001"),
    ),
    (
        "_camera_link_vto001",
        lambda c: _bare(DahuaVthCameraLinkSelect, c, _vto="VTO001"),
    ),
    # update.py
    ("_firmware_update", lambda c: _bare(DahuaFirmwareUpdateEntity, c)),
]


# Entities that belong to the box rather than to a channel. Their ids carry
# the bare serial on every channel, because the thing they describe is the
# chassis: a relay screwed to the back panel is not channel 7's relay, and
# keying it on the carrying channel would rename it if that channel were
# removed. Listed separately from the table above precisely because the rule
# is the opposite one.
BOX_SUFFIXES = [
    ("_alarm_output_0", lambda c: DahuaAlarmOutputSwitch(c, _Entry(), output=0)),
    ("_alarm_output_3", lambda c: DahuaAlarmOutputSwitch(c, _Entry(), output=3)),
    # One setting for the recorder, whichever channel carries the switch.
    ("_h265_auto_switch", lambda c: _bare(DahuaH265AutoSwitch, c)),
    # One switch for every channel's title, so it is no one channel's.
    (
        "_channel_title_overlay_all",
        lambda c: _bare(DahuaAllChannelTitlesOverlaySwitch, c),
    ),
]


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("suffix,build", BOX_SUFFIXES, ids=[s for s, _ in BOX_SUFFIXES])
def test_a_box_level_id_does_not_move_with_the_channel(channel, suffix, build):
    """On channel 0 this is the same string the per-channel rule would give,
    which is what makes the existing ids survive. On every other channel it
    differs, and that difference is the point."""
    entity = build(_Coordinator(channel))

    assert entity.unique_id == SERIAL + suffix


def test_the_box_level_ids_are_not_the_per_channel_ones():
    """Stated on its own so the test above cannot pass by both rules agreeing."""
    on_channel_7 = DahuaAlarmOutputSwitch(_Coordinator(7), _Entry(), output=0)

    assert on_channel_7.unique_id == SERIAL + "_alarm_output_0"
    assert "_7_" not in on_channel_7.unique_id


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize(
    "suffix,build", GOLDEN_SUFFIXES, ids=[s or "bare" for s, _ in GOLDEN_SUFFIXES]
)
def test_the_unique_id_of_every_entity(channel, suffix, build):
    entity = build(_Coordinator(channel))

    assert entity.unique_id == GOLDEN_SERIALS[channel] + suffix


def test_the_whole_set_for_one_nvr_channel_spelled_out():
    """Channel 2, in full, with nothing composed.

    The alarm output switch is deliberately absent: it belongs to the box and
    is spelled out in BOX_SUFFIXES above, where the rule is the opposite one.

    If the table above is ever regenerated from the code it is meant to be
    checking, this is what still says what the strings are.
    """
    ids = {build(_Coordinator(2)).unique_id for _, build in GOLDEN_SUFFIXES}

    assert ids == {
        "4L03CB4PAZC9E8F_2",
        "4L03CB4PAZC9E8F_2_cross_line_alarm",
        "4L03CB4PAZC9E8F_2_smart_motion_human",
        "4L03CB4PAZC9E8F_2_smart_motion_vehicle",
        "4L03CB4PAZC9E8F_2_alarm_local",
        "4L03CB4PAZC9E8F_2_button_pressed",
        "4L03CB4PAZC9E8F_2_Main",
        "4L03CB4PAZC9E8F_2_Sub",
        "4L03CB4PAZC9E8F_2_Sub2",
        "4L03CB4PAZC9E8F_2_motion_detection",
        "4L03CB4PAZC9E8F_2_disarming",
        "4L03CB4PAZC9E8F_2_event_notifications",
        "4L03CB4PAZC9E8F_2_smart_motion_detection",
        "4L03CB4PAZC9E8F_2_siren",
        "4L03CB4PAZC9E8F_2_privacy_mode",
        "4L03CB4PAZC9E8F_2_mirror",
        "4L03CB4PAZC9E8F_2_timestamp_overlay",
        "4L03CB4PAZC9E8F_2_channel_title_overlay",
        "4L03CB4PAZC9E8F_2_custom_title_overlay",
        "4L03CB4PAZC9E8F_2_vth_silence",
        "4L03CB4PAZC9E8F_2_intelli_tour",
        "4L03CB4PAZC9E8F_2_cloud_connection",
        "4L03CB4PAZC9E8F_2_noise_filter_2",
        "4L03CB4PAZC9E8F_2_ivs_rule_4_7",
        "4L03CB4PAZC9E8F_2_audio_mainformat_0",
        "4L03CB4PAZC9E8F_2_audio_extraformat_0",
        "4L03CB4PAZC9E8F_2_audio_extraformat_1",
        "4L03CB4PAZC9E8F_2_infrared",
        "4L03CB4PAZC9E8F_2_illuminator",
        "4L03CB4PAZC9E8F_2_ring_light",
        "4L03CB4PAZC9E8F_2_flood_light",
        "4L03CB4PAZC9E8F_2_security",
        "4L03CB4PAZC9E8F_2_reboot",
        "4L03CB4PAZC9E8F_2_open_door",
        "4L03CB4PAZC9E8F_2_cancel_call",
        "4L03CB4PAZC9E8F_2_security_light",
        "4L03CB4PAZC9E8F_2_preset_position",
        "4L03CB4PAZC9E8F_2_1_preset_position",
        "4L03CB4PAZC9E8F_2_day_night_mode",
        "4L03CB4PAZC9E8F_2_infrared_mode",
        "4L03CB4PAZC9E8F_2_audio_source_mainformat_0",
        "4L03CB4PAZC9E8F_2_audio_source_extraformat_0",
        "4L03CB4PAZC9E8F_2_audio_source_extraformat_1",
        "4L03CB4PAZC9E8F_2_smart_motion_sensitivity",
        "4L03CB4PAZC9E8F_2_image_rotation",
        "4L03CB4PAZC9E8F_2_image_wide_dynamic_range",
        "4L03CB4PAZC9E8F_2_image_exposure_mode",
        "4L03CB4PAZC9E8F_2_video_color_style",
        "4L03CB4PAZC9E8F_2_profile_management",
        "4L03CB4PAZC9E8F_2_exposure_anti_flicker",
        "4L03CB4PAZC9E8F_2_doorbell_chime",
        "4L03CB4PAZC9E8F_2_lighting_scheme",
        "4L03CB4PAZC9E8F_2_vto_ring_tone_vto001",
        "4L03CB4PAZC9E8F_2_camera_link_vto001",
        "4L03CB4PAZC9E8F_2_firmware_update",
    }


def test_the_base_entity_falls_back_to_the_bare_serial():
    """An entity that declares no suffix of its own gets the device's id."""
    entity = object.__new__(DahuaBaseEntity)
    entity._coordinator = _Coordinator(2)

    assert entity.unique_id == "4L03CB4PAZC9E8F_2"


# --- collisions -------------------------------------------------------------

# select.py picks exactly one preset select per entry: the rpc2 one for an
# SDT4E425, the plain one otherwise. They cannot both exist, which is the only
# reason the pair below does not collide.
EXCLUSIVE = "_1_preset_position"
COEXISTING = [
    (suffix, build) for suffix, build in GOLDEN_SUFFIXES if suffix != EXCLUSIVE
]


@pytest.mark.parametrize("channel", CHANNELS)
def test_no_two_entities_on_a_channel_share_an_id(channel):
    ids = [build(_Coordinator(channel)).unique_id for _, build in COEXISTING]

    assert len(set(ids)) == len(ids)


def test_no_two_channels_share_an_id():
    """The whole reason the channel is in the serial at all."""
    ids = [
        build(_Coordinator(channel)).unique_id
        for channel in CHANNELS
        for _, build in COEXISTING
    ]

    assert len(set(ids)) == len(ids)


def test_the_rpc2_preset_select_reads_as_channel_ones_plain_one():
    """The near miss, written down so it is a decision and not an accident.

    The suffix "1_preset_position" puts a "1" exactly where the channel
    separator goes, so channel 0's rpc2 select and channel 1's plain select
    both come out as SERIAL_1_preset_position.

    They never coexist -- select.py creates the rpc2 one only for an SDT4E425
    and the plain one only for everything else, and two entries against one
    serial are one device and so one model. Making that branch anything other
    than mutually exclusive would make this a live collision.
    """
    rpc2_on_channel_zero = DahuaCameraPresetPositionSelect(
        _Coordinator(0), _Entry(), rpc2_channel=1
    ).unique_id
    plain_on_channel_one = DahuaCameraPresetPositionSelect(
        _Coordinator(1), _Entry()
    ).unique_id

    assert (
        rpc2_on_channel_zero
        == plain_on_channel_one
        == "4L03CB4PAZC9E8F_1_preset_position"
    )


def test_a_channel_id_is_not_a_prefix_of_a_different_entity_on_channel_zero():
    """Channel 1's bare id must not read as a suffixed id on channel 0.

    "SERIAL_1" is the motion sensor for channel 1. Any entity on channel 0
    whose suffix happened to be "1" would take the same string.
    """
    channel_one = _Coordinator(1).get_serial_number()
    channel_zero_ids = {
        build(_Coordinator(0)).unique_id for _, build in GOLDEN_SUFFIXES
    }

    assert channel_one not in channel_zero_ids
