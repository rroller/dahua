"""The three selects: what they report, and what they write.

test_day_night_select.py covers the coordinator's reading of the day/night value and
test_preset_list.py covers enumerating presets. The entities in between had nothing, which
is most of what select.py was missing.

A select is the one entity type that can lie quietly. A switch is on or off and a wrong
answer is obvious; a select reports one of several named options, and reporting the wrong
name looks exactly like the camera being in that mode.
"""

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.dahua import select as select_module
from custom_components.dahua.const import (
    VIDEO_COLOR_STYLE_OPTIONS,
)
from custom_components.dahua.coordinator import DahuaDataUpdateCoordinator
from custom_components.dahua.select import (
    DahuaCameraPresetPositionSelect,
    DahuaDayNightModeSelect,
    DahuaDoorbellLightSelect,
    DahuaExposureModeSelect,
    DahuaImageRotationSelect,
    DahuaVideoColorStyleSelect,
    DahuaWideDynamicRangeSelect,
)

from . import adds_entities


class _Client:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            self.calls.append((name,) + args)

        return call


class _Coordinator:
    # The platforms file each channel's entities under its own subentry, so they
    # read this on every entity they add. None is a single camera, and is what
    # `async_add_entities` wants for an entry that has no subentries.
    subentry_id = None

    # The real methods rather than copies of them. The platform asks the
    # coordinator to write, because the table the field lives in is something
    # only the coordinator learned, and a hand-written forwarder here would
    # assert this file's idea of that rule instead of production's.
    # The real coordinator carries this as a class default, so a double that
    # borrows its methods has to carry it too.
    _video_image_control_table = "VideoImageControl"

    def supports_profile_management(self):
        return False

    # Borrowed for the same reason: the select tells the coordinator which
    # table took the Day/Night write, and a hand-written stub here would
    # assert this file's idea of that rule instead of production's (#1194).
    _reads_video_in_day_night = False
    note_day_night_write_table = DahuaDataUpdateCoordinator.note_day_night_write_table

    video_image_control_table = DahuaDataUpdateCoordinator.video_image_control_table
    async_set_video_image_control = (
        DahuaDataUpdateCoordinator.async_set_video_image_control
    )

    def __init__(self, data=None, channel=0, day_night=None):
        self.client = _Client()
        self.data = data or {}
        self._channel = channel
        self._day_night = day_night
        self.refreshed = 0
        self.exposure_mode_calls = []
        self.video_color_style_calls = []

    def get_channel(self):
        return self._channel

    def get_serial_number(self):
        return "SERIAL1"

    def get_day_night_color(self):
        return self._day_night

    def get_video_color_style(self):
        return self.data.get("table.VideoColor[{0}][0].Style".format(self._channel))

    def get_video_image_control(self, field):
        return self.data.get(f"table.VideoImageControl[{self._channel}].{field}")

    def get_wide_dynamic_range_option(self):
        return getattr(self, "wdr_option", None)

    def get_wide_dynamic_range_level(self):
        return getattr(self, "wdr_level", None)

    def get_exposure_mode_option(self):
        return getattr(self, "exposure_option", None)

    def get_exposure_mode_options(self):
        return getattr(
            self,
            "exposure_mode_options",
            ("Auto", "Gain Priority", "Shutter Priority", "Manual"),
        )

    def supports_exposure_mode(self):
        return getattr(self, "exposure_mode_supported", True)

    def is_amcrest_doorbell(self):
        return False

    def is_indoor_monitor(self):
        return False

    def is_indoor_monitor_without_video(self):
        return False

    def supports_day_night_color(self):
        return False

    def supports_exposure_anti_flicker(self):
        return False

    def supports_image_option(self, field):
        return False

    def supports_infrared_light(self):
        return False

    def supports_lighting_schemes(self):
        return False

    def supports_doorbell_chime(self):
        """A camera, so no chime (#1258)."""
        return False

    def supports_security_light(self):
        return False

    def supports_smart_motion_detection(self):
        return False

    def supports_video_color(self, field):
        return False

    def supports_video_image_control(self, field):
        return False

    async def async_set_exposure_mode(self, option):
        self.exposure_mode_calls.append(option)

    async def async_set_video_color_style(self, option):
        self.video_color_style_calls.append(option)

    async def async_refresh(self):
        self.refreshed += 1

    async def async_read_ptz_position(self):
        self.position_reads = getattr(self, "position_reads", 0) + 1


def _select(cls, coordinator, **attrs):
    entity = object.__new__(cls)
    entity._coordinator = coordinator
    entity.coordinator = coordinator
    for key, value in attrs.items():
        setattr(entity, key, value)
    return entity


# --- the doorbell light, which has three states rather than two ---------------
#
# Off, On and Strobe, read out of a Mode and a State together. ForceOn on its own does not
# say which of the two it is, so reading only the Mode would report a steady light for a
# strobing one.

LIGHT = "table.Lighting_V2[0][0][1]."


def _light(mode=None, state=None):
    data = {}
    if mode is not None:
        data[LIGHT + "Mode"] = mode
    if state is not None:
        data[LIGHT + "State"] = state
    return _select(DahuaDoorbellLightSelect, _Coordinator(data))


def test_a_steady_light_reads_as_on():
    assert _light(mode="ForceOn", state="On").current_option == "On"


def test_a_flickering_light_reads_as_strobe():
    """The State is the only thing that separates this from On."""
    assert _light(mode="ForceOn", state="Flicker").current_option == "Strobe"


def test_forceon_with_any_other_state_is_off():
    """Not guessed at. A state this does not recognise is not evidence the light is on."""
    assert _light(mode="ForceOn", state="Off").current_option == "Off"
    assert _light(mode="ForceOn", state="Something").current_option == "Off"


def test_a_light_the_camera_is_not_forcing_is_off():
    """Auto is the camera deciding, and the select has no option for that, so it reports
    Off rather than claiming a mode it cannot express."""
    assert _light(mode="Auto", state="On").current_option == "Off"


def test_a_camera_that_has_reported_nothing_yet_is_off():
    """A poll that has not landed must not read as a light that is on."""
    assert _light().current_option == "Off"


async def test_choosing_a_light_option_writes_it_and_reads_back():
    c = _Coordinator()
    s = _select(DahuaDoorbellLightSelect, c)

    await s.async_select_option("Strobe")

    assert c.client.calls == [("async_set_lighting_v2_for_amcrest_doorbells", "Strobe")]
    assert c.refreshed == 1


# --- the preset position ------------------------------------------------------


async def test_a_firmware_with_no_readback_does_not_claim_a_position():
    """The SDT4E425 has no supported CGI position readback. Reporting the last preset
    asked for would show a position the camera may have been driven away from since,
    which is worse than admitting to not knowing."""
    s = _select(
        DahuaCameraPresetPositionSelect,
        _Coordinator({"status.PresetID": "3"}),
        _rpc2_channel=1,
        _attr_options=["Manual", "1", "2"],
    )

    assert s.current_option == "Manual"


def test_a_camera_at_no_preset_reads_as_manual():
    s = _select(
        DahuaCameraPresetPositionSelect,
        _Coordinator({"status.PresetID": "0"}),
        _rpc2_channel=None,
        _attr_options=["Manual", "1"],
    )

    assert s.current_option == "Manual"


def test_a_camera_sitting_at_a_preset_reports_it():
    s = _select(
        DahuaCameraPresetPositionSelect,
        _Coordinator({"status.PresetID": "3"}),
        _rpc2_channel=None,
        _attr_options=["Manual", "3"],
    )

    assert s.current_option == "3"


def test_a_camera_that_has_not_reported_a_preset_reads_as_manual():
    s = _select(
        DahuaCameraPresetPositionSelect,
        _Coordinator(),
        _rpc2_channel=None,
        _attr_options=["Manual"],
    )

    assert s.current_option == "Manual"


async def test_choosing_manual_moves_nothing():
    """Manual is what the select reports when the camera is not at a preset, so it has to
    be selectable without meaning "go somewhere". There is no position to go to."""
    c = _Coordinator()
    s = _select(
        DahuaCameraPresetPositionSelect,
        c,
        _rpc2_channel=None,
        _attr_options=["Manual", "1"],
    )

    await s.async_select_option("Manual")

    assert c.client.calls == []


async def test_choosing_a_preset_on_the_rpc2_firmware_uses_rpc2():
    """And passes the RPC2 channel rather than the logical one, which is the whole reason
    that attribute exists."""
    c = _Coordinator()
    s = _select(
        DahuaCameraPresetPositionSelect,
        c,
        _rpc2_channel=1,
        _attr_options=["Manual", "4"],
    )

    await s.async_select_option("4")

    assert c.client.calls == [("async_goto_preset_rpc2", 1, 4)]
    assert (c.position_reads, c.refreshed) == (1, 0)


# --- the day/night mode -------------------------------------------------------


def test_the_mode_is_whatever_the_device_reported():
    s = _select(
        DahuaDayNightModeSelect,
        _Coordinator(day_night="BlackWhite"),
        _attr_options=["Color", "BlackWhite", "Auto"],
    )

    assert s.current_option == "BlackWhite"


def test_a_device_that_reported_nothing_has_no_mode():
    """None shows as unknown, which is what a poll that has not landed means. Picking one
    of the three would claim the camera is in a mode nobody has read."""
    s = _select(
        DahuaDayNightModeSelect,
        _Coordinator(day_night=None),
        _attr_options=["Color", "BlackWhite", "Auto"],
    )

    assert s.current_option is None


async def test_choosing_a_mode_writes_it_against_the_general_profile():
    c = _Coordinator(channel=2)
    s = _select(
        DahuaDayNightModeSelect, c, _attr_options=["Color", "BlackWhite", "Auto"]
    )

    await s.async_select_option("Color")

    assert c.client.calls == [
        ("async_set_video_in_day_night_mode", 2, "general", "Color")
    ]
    assert c.refreshed == 1


async def test_an_option_the_select_does_not_offer_is_ignored():
    """A service call can name anything. Passing it through would write a mode the device
    does not accept and then refresh as though something had changed."""
    c = _Coordinator()
    s = _select(
        DahuaDayNightModeSelect, c, _attr_options=["Color", "BlackWhite", "Auto"]
    )

    await s.async_select_option("Sepia")

    assert c.client.calls == []
    assert c.refreshed == 0


# --- VideoColor Style --------------------------------------------------------


@pytest.mark.parametrize("style", VIDEO_COLOR_STYLE_OPTIONS)
def test_style_reports_only_values_the_device_supports(style):
    c = _Coordinator(
        {"table.VideoColor[2][0].Style": style},
        channel=2,
    )
    s = _select(DahuaVideoColorStyleSelect, c)

    assert s.current_option == style
    assert s.options == ["Soft", "Standard", "Vivid"]
    assert s.unique_id == "SERIAL1_video_color_style"
    assert s.entity_category.value == "config"


def test_unknown_style_is_reported_as_unknown():
    s = _select(
        DahuaVideoColorStyleSelect,
        _Coordinator({"table.VideoColor[0][0].Style": "Custom"}),
    )

    assert s.current_option is None


@pytest.mark.parametrize("style", VIDEO_COLOR_STYLE_OPTIONS)
async def test_selecting_a_style_writes_the_exact_value_and_refreshes(style):
    c = _Coordinator(channel=3)
    s = _select(DahuaVideoColorStyleSelect, c)

    await s.async_select_option(style)

    assert c.video_color_style_calls == [style]
    assert c.client.calls == []
    assert c.refreshed == 1


async def test_an_invalid_style_is_ignored_without_a_write_or_refresh():
    c = _Coordinator(channel=3)
    s = _select(DahuaVideoColorStyleSelect, c)

    await s.async_select_option("Custom")

    assert c.client.calls == []
    assert c.refreshed == 0


# --- the two VideoInOptions picture controls ---------------------------------


def test_the_wdr_select_reports_the_word_the_coordinator_read():
    c = _Coordinator()
    c.wdr_option = "Mode 2"
    s = _select(DahuaWideDynamicRangeSelect, c)

    assert s.current_option == "Mode 2"


def test_the_wdr_select_reports_unknown_rather_than_a_wrong_mode():
    """A value this mapping does not cover is None, not Off. Reporting Off
    would look exactly like the camera being off while it stayed on."""
    c = _Coordinator()
    c.wdr_option = None
    s = _select(DahuaWideDynamicRangeSelect, c)

    assert s.current_option is None


async def test_wdr_off_writes_level_zero_as_well():
    """Mode 0 alone is ignored while the level stays at 50, so Off has to clear
    both. Intelbras measured that on both cameras it validated."""
    c = _Coordinator(channel=3)
    s = _select(DahuaWideDynamicRangeSelect, c)

    await s.async_select_option("Off")

    assert c.client.calls == [("async_set_wide_dynamic_range", 3, 0, 0)]
    assert c.refreshed == 1


async def test_wdr_on_keeps_the_level_the_camera_reported():
    c = _Coordinator(channel=3)
    c.wdr_level = 70
    s = _select(DahuaWideDynamicRangeSelect, c)

    await s.async_select_option("On")

    assert c.client.calls == [("async_set_wide_dynamic_range", 3, 1, 70)]


@pytest.mark.parametrize("level", [None, 0])
async def test_wdr_on_without_a_usable_level_uses_the_measured_default(level):
    """A level of 0 is inert on its own, and None means the field was not read.
    Both fall back to the same 50 the cameras shipped with."""
    c = _Coordinator(channel=3)
    c.wdr_level = level
    s = _select(DahuaWideDynamicRangeSelect, c)

    await s.async_select_option("On")

    assert c.client.calls == [("async_set_wide_dynamic_range", 3, 1, 50)]


async def test_wdr_mode_two_writes_the_measured_number():
    """Mode 2 was accepted by both cameras but its vendor name was not
    confirmed. The number is what the test can pin; the label stays "Mode 2"."""
    c = _Coordinator(channel=3)
    c.wdr_level = 60
    s = _select(DahuaWideDynamicRangeSelect, c)

    await s.async_select_option("Mode 2")

    assert c.client.calls == [("async_set_wide_dynamic_range", 3, 2, 60)]


async def test_an_invalid_wdr_option_is_ignored_without_a_write():
    c = _Coordinator(channel=3)
    s = _select(DahuaWideDynamicRangeSelect, c)

    await s.async_select_option("Auto")

    assert c.client.calls == []
    assert c.refreshed == 0


def test_the_exposure_select_reports_the_word_the_coordinator_read():
    c = _Coordinator()
    c.exposure_option = "Shutter Priority"
    s = _select(DahuaExposureModeSelect, c)

    assert s.current_option == "Shutter Priority"


async def test_the_exposure_select_writes_its_number():
    """Mode selection delegates to the coordinator's fresh Profile-aware path."""
    c = _Coordinator(channel=3)
    s = _select(DahuaExposureModeSelect, c)

    await s.async_select_option("Gain Priority")

    assert c.exposure_mode_calls == ["Gain Priority"]
    assert c.client.calls == []
    assert c.refreshed == 1


async def test_an_invalid_exposure_option_is_ignored_without_a_write():
    c = _Coordinator(channel=3)
    s = _select(DahuaExposureModeSelect, c)

    await s.async_select_option("Not a Mode")

    assert c.exposure_mode_calls == []
    assert c.refreshed == 0


async def test_exposure_mode_rejects_an_option_not_currently_advertised():
    c = _Coordinator(channel=3)
    c.exposure_mode_options = ("Auto",)
    s = _select(DahuaExposureModeSelect, c)

    await s.async_select_option("Manual")

    assert c.exposure_mode_calls == []
    assert c.client.calls == []
    assert c.refreshed == 0


def test_exposure_mode_unique_id_does_not_depend_on_transport():
    legacy = _Coordinator()
    profile = _Coordinator()
    assert (
        _select(DahuaExposureModeSelect, legacy).unique_id
        == _select(DahuaExposureModeSelect, profile).unique_id
        == "SERIAL1_image_exposure_mode"
    )


async def test_exposure_mode_options_follow_the_coordinator_without_recreating_entity():
    c = _Coordinator(channel=3)
    s = _select(DahuaExposureModeSelect, c)

    assert s.options == ["Auto", "Gain Priority", "Shutter Priority", "Manual"]
    c.exposure_mode_options = ("Auto", "Manual")
    assert s.options == ["Auto", "Manual"]


# --- which selects an entry creates ------------------------------------------


async def _added_for(coordinator, cgi_presets=None):
    """Run the real setup with the entities recorded.

    `_async_preset_ids` is replaced as well, because the branch for an ordinary camera
    goes through it and its own behaviour -- an empty list meaning "no presets" and None
    meaning "the camera would not say" -- is covered by test_preset_list.py. Leaving it
    live here would make these tests depend on that instead of on what setup decides.
    """
    from types import SimpleNamespace
    from unittest.mock import patch

    async def _preset_ids(_coordinator):
        return cgi_presets

    entry = SimpleNamespace(
        entry_id="e1",
        options={},
        runtime_data={0: coordinator},
        # Setup keeps a listener for capabilities that turn up on a later poll.
        async_on_unload=lambda unsub: None,
    )
    added = []
    with patch.multiple(
        select_module,
        DahuaDoorbellLightSelect=lambda *a, **k: "light",
        DahuaCameraPresetPositionSelect=lambda *a, **k: ("preset", k.get("preset_ids")),
        DahuaDayNightModeSelect=lambda *a, **k: "day_night",
        DahuaExposureAntiFlickerSelect=lambda *a, **k: "exposure_anti_flicker",
        DahuaVideoColorStyleSelect=lambda *a, **k: "style",
        DahuaImageRotationSelect=lambda *a, **k: "rotation",
        DahuaWideDynamicRangeSelect=lambda *a, **k: "wdr",
        DahuaExposureModeSelect=lambda *a, **k: "exposure",
        _async_preset_ids=_preset_ids,
    ):
        await select_module.async_setup_entry(
            SimpleNamespace(data={}), entry, adds_entities(added)
        )
    return added


class _SetupCoordinator(_Coordinator):
    def __init__(
        self,
        amcrest=False,
        security_light=False,
        model="IPC-HDW1234",
        presets=(1, 2),
        preset_error=None,
        day_night_supported=False,
        exposure_anti_flicker_supported=False,
        exposure_mode_supported=False,
        profile_management_supported=False,
        infrared_supported=False,
        style_supported=False,
        image_control_fields=(),
        image_options=(),
    ):
        super().__init__()
        self._day_night_supported = day_night_supported
        self._exposure_anti_flicker_supported = exposure_anti_flicker_supported
        self._exposure_mode_supported = exposure_mode_supported
        self._profile_management_supported = profile_management_supported
        self._infrared_supported = infrared_supported
        self._style_supported = style_supported
        self._image_control_fields = frozenset(image_control_fields)
        self._image_options = frozenset(image_options)
        self._amcrest = amcrest
        self._security_light = security_light
        self._model = model
        self._presets = list(presets)
        self._preset_error = preset_error

        async def _get_ptz_preset_ids(channel):
            if self._preset_error is not None:
                raise self._preset_error
            return self._presets

        self.client.async_get_ptz_preset_ids = _get_ptz_preset_ids

    def is_amcrest_doorbell(self):
        return self._amcrest

    def supports_security_light(self):
        return self._security_light

    def get_model(self):
        return self._model

    def get_channel_number(self):
        return 1

    def supports_day_night_color(self):
        return self._day_night_supported

    def supports_exposure_anti_flicker(self):
        return self._exposure_anti_flicker_supported

    def supports_exposure_mode(self):
        return self._exposure_mode_supported or "ExposureMode" in self._image_options

    def supports_profile_management(self):
        return self._profile_management_supported

    def supports_video_color(self, field):
        return field == "Style" and self._style_supported

    def supports_video_image_control(self, field):
        return field in self._image_control_fields

    def supports_image_option(self, field):
        return field in self._image_options

    def supports_infrared_light(self):
        return self._infrared_supported

    def supports_smart_motion_detection(self):
        return False

    def supports_lighting_schemes(self):
        return False

    def supports_doorbell_chime(self):
        """A camera, so no chime (#1258)."""
        return False

    def is_indoor_monitor(self):
        # A camera. The indoor monitor's camera-link selects are in
        # test_vth_camera_link.py.
        return False

    def is_indoor_monitor_without_video(self):
        # A camera; the indoor monitor is in test_preset_list.py.
        return False

    def reported_device_class(self):
        # What a camera answers; the VTO is in test_preset_list.py.
        return "IPC"


async def test_the_doorbell_light_select_needs_a_doorbell_with_one():
    assert "light" not in await _added_for(_SetupCoordinator())
    assert "light" not in await _added_for(_SetupCoordinator(amcrest=True))
    assert "light" not in await _added_for(_SetupCoordinator(security_light=True))
    assert "light" in await _added_for(
        _SetupCoordinator(amcrest=True, security_light=True)
    )


async def test_wdr_needs_its_mode_and_level_before_the_select_is_created():
    """The mode alone is ignored while the level stays at 50, and a write that
    names a level field the camera does not carry is refused wholesale."""
    assert "wdr" not in await _added_for(
        _SetupCoordinator(image_options={"WideDynamicRangeMode"})
    )
    assert "wdr" in await _added_for(
        _SetupCoordinator(image_options={"WideDynamicRangeMode", "WideDynamicRange"})
    )


async def test_exposure_mode_is_offered_independently_of_wdr():
    only_exposure = await _added_for(_SetupCoordinator(exposure_mode_supported=True))
    assert "exposure" in only_exposure
    assert "wdr" not in only_exposure

    legacy_only = await _added_for(_SetupCoordinator(image_options={"ExposureMode"}))
    assert legacy_only.count("exposure") == 1

    only_wdr = await _added_for(
        _SetupCoordinator(
            image_options={
                "WideDynamicRangeMode",
                "WideDynamicRange",
            }
        )
    )
    assert "wdr" in only_wdr
    assert "exposure" not in only_wdr


async def test_exposure_mode_is_not_created_without_either_transport():
    assert "exposure" not in await _added_for(_SetupCoordinator())


async def test_a_camera_with_wdr_and_exposure_mode_gets_both_selects():
    added = await _added_for(
        _SetupCoordinator(
            image_options={"WideDynamicRangeMode", "WideDynamicRange"},
            exposure_mode_supported=True,
        )
    )

    assert "wdr" in added
    assert "exposure" in added
    assert added.count("exposure") == 1


@pytest.mark.parametrize(
    "flip,rotate,expected",
    [
        (False, 0, "0°"),
        (True, 0, "180°"),
        (False, 1, None),
        (False, 2, None),
        (True, 1, None),
        (None, 0, None),
    ],
)
def test_image_rotation_reads_only_supported_combinations(flip, rotate, expected):
    c = _Coordinator(
        {
            "table.VideoImageControl[3].Flip": flip,
            "table.VideoImageControl[3].Rotate90": rotate,
        },
        channel=3,
    )
    entity = _select(DahuaImageRotationSelect, c)

    assert entity.current_option == expected


@pytest.mark.parametrize(
    "option,expected_flip",
    [("0°", False), ("180°", True)],
)
async def test_image_rotation_writes_only_flip_and_refreshes(option, expected_flip):
    c = _Coordinator(
        {"table.VideoImageControl[3].Rotate90": 0},
        channel=3,
    )
    entity = _select(DahuaImageRotationSelect, c)

    await entity.async_select_option(option)

    assert c.client.calls == [
        ("async_set_video_image_control", 3, "Flip", expected_flip, "VideoImageControl")
    ]
    assert c.refreshed == 1


@pytest.mark.parametrize(
    "rotate,option",
    [
        (1, "0°"),
        (1, "180°"),
        (2, "0°"),
        (2, "180°"),
        (None, "0°"),
        (None, "180°"),
    ],
)
async def test_image_rotation_rejects_unsupported_rotate90(rotate, option):
    c = _Coordinator(
        {"table.VideoImageControl[3].Rotate90": rotate},
        channel=3,
    )
    entity = _select(DahuaImageRotationSelect, c)

    with pytest.raises(HomeAssistantError):
        await entity.async_select_option(option)

    assert c.client.calls == []
    assert c.refreshed == 0


async def test_invalid_image_rotation_does_not_write_or_refresh():
    c = _Coordinator()
    entity = _select(DahuaImageRotationSelect, c)

    await entity.async_select_option("90°")

    assert c.client.calls == []
    assert c.refreshed == 0


@pytest.mark.parametrize("fields", [{"Flip"}, {"Rotate90"}])
async def test_image_rotation_requires_both_reported_fields(fields):
    coordinator = _SetupCoordinator(image_control_fields=fields)

    assert "rotation" not in await _added_for(coordinator)


async def test_image_rotation_is_created_when_both_fields_are_reported():
    coordinator = _SetupCoordinator(image_control_fields={"Flip", "Rotate90"})

    assert "rotation" in await _added_for(coordinator)


async def test_a_device_that_refuses_to_list_its_presets_still_gets_a_select():
    """The enumeration is over RPC2 and can fail. Losing the entity with it would leave a
    PTZ camera with no preset control at all, where an empty list still offers Manual and
    can be corrected by a reload."""
    added = await _added_for(
        _SetupCoordinator(
            model="DH-SDT4E425-4F-GB-A-PV1", preset_error=RuntimeError("refused")
        )
    )

    assert ("preset", []) in added


async def test_presets_that_were_listed_reach_the_select():
    added = await _added_for(
        _SetupCoordinator(model="DH-SDT4E425-4F-GB-A-PV1", presets=[1, 4])
    )

    assert ("preset", [1, 4]) in added


async def test_the_day_night_select_needs_a_device_that_reports_the_mode():
    """Reading it back is the point of the entity, so a device that does not report it
    would leave a control showing unknown for ever."""
    assert "day_night" not in await _added_for(_SetupCoordinator())
    assert "day_night" in await _added_for(_SetupCoordinator(day_night_supported=True))


async def test_exposure_anti_flicker_select_needs_reported_support():
    assert "exposure_anti_flicker" not in await _added_for(_SetupCoordinator())
    assert "exposure_anti_flicker" in await _added_for(
        _SetupCoordinator(exposure_anti_flicker_supported=True)
    )


async def test_style_select_requires_reported_style_support():
    assert "style" not in await _added_for(_SetupCoordinator())
    assert "style" in await _added_for(_SetupCoordinator(style_supported=True))


async def test_a_camera_that_holds_no_presets_gets_no_preset_control():
    """#525: four reporters, four cameras, one 400 from a dropdown that was never going
    to work, and two of those cameras have no PTZ motor at all. An empty list is the
    camera answering that it holds nothing."""
    added = await _added_for(_SetupCoordinator(), cgi_presets=[])

    assert not any(isinstance(item, tuple) for item in added)


async def test_a_camera_that_would_not_say_keeps_its_control():
    """None is the device declining to answer, which is not the same as holding none.
    The SDT4E425 is that shape: its CGI getStatus answers 400 while its PTZ works, so
    taking the control away would lose a working feature."""
    added = await _added_for(_SetupCoordinator(), cgi_presets=None)

    assert ("preset", None) in added
