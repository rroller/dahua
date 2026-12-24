"""The poll must not fetch answers nothing is going to read.

Each request costs the device a connection and a login it has to refuse, so an
entry with a platform switched off should stop paying for the reads that only
that platform consumes. These pin each request to the platform that reads it.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from custom_components.dahua import DahuaDataUpdateCoordinator


class _Client:
    """Records which API each poll actually calls."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            self.calls.append(name)
            return {}

        return call


def _coordinator(**options):
    c = object.__new__(DahuaDataUpdateCoordinator)
    c.client = _Client()
    c.hass = SimpleNamespace()
    c._address = "10.0.0.5"
    c._channel = 0
    c.initialized = True
    c.model = ""  # keeps every model-string capability out of the way
    c._profile_mode = 0
    c._supports_profile_mode = False
    c._supports_ptz_position = True
    c._supports_disarming_linkage = True
    c._supports_event_notifications = True
    c._supports_coaxial_control = True
    # `model = ""` above keeps the model-string capabilities out of the way, which also
    # means this device has no siren and no security light. The poll now asks whether any
    # entity will read the coaxial status before fetching it, so the reads these tests pin
    # need a reader to exist. Overriding the leaf capabilities rather than
    # creates_siren_entity keeps the real rule in play.
    c.supports_siren = lambda: True
    c.supports_security_light = lambda: True
    # is_nvr_channel reads this, and the poll asks it when choosing the
    # coaxial channel. object.__new__ means an attribute the class sets in
    # __init__ does not exist here unless it is named.
    c._nvr_active_deterrence = False
    c._supports_smart_motion_detection = True
    c._alarm_output_slots = 1
    c._supports_lighting_v2 = True
    c._supports_privacy_mode = True
    c._supports_day_night_color = True
    c._supports_lighting = True  # gates supports_infrared_light()
    c._supports_floodlightmode = False
    c._channel_number = 1
    c._max_streams = 3
    c._serial_number = "SER1"
    c.machine_name = "cam"
    c._preset_position = "0"
    c.config_entry = SimpleNamespace(data={}, options=dict(options), entry_id="e1")
    c.update_interval = timedelta(seconds=30)
    return c


async def _poll(**options):
    c = _coordinator(**options)
    await c._async_update_data()
    return c.client.calls


PTZ = "async_get_ptz_position"
COAXIAL = "async_get_coaxial_control_io_status"
MOTION = "async_get_config_motion_detection"
LIGHTING_V2 = "async_get_lighting_v2"
INFRARED = "async_get_config_lighting"
DISARMING = "async_get_disarming_linkage"
NOTIFICATIONS = "async_get_event_notifications"
SMART_MOTION = "async_get_smart_motion_detection"
PRIVACY = "async_get_privacy_mode"
DAY_NIGHT = "async_get_video_in_options"
VIDEO_WIDGET = "async_get_video_widget"
CHANNEL_TITLE = "async_get_channel_title"
ALARM_OUT = "async_get_alarm_output_state"
CLOUD_UPGRADE = "async_get_cloud_upgrade_info"
VIDEO_IMAGE_CONTROL = "async_get_video_image_control"
VIDEO_IN_MODE = "async_get_video_in_mode"
GET_EXPOSURE_CONFIG = "async_get_exposure_anti_flicker_config"


async def test_everything_is_fetched_when_every_platform_is_on():
    """The default must not change: this is what an untouched entry does."""
    calls = await _poll()

    for api in (
        PTZ,
        COAXIAL,
        MOTION,
        LIGHTING_V2,
        INFRARED,
        DISARMING,
        NOTIFICATIONS,
        SMART_MOTION,
        PRIVACY,
        DAY_NIGHT,
    ):
        assert api in calls, f"{api} stopped being fetched by default"


# --- each request follows the platform that reads it -------------------------


async def test_ptz_position_is_skipped_without_the_select_platform():
    """Only the preset position select reads it, and it is uncached."""
    assert PTZ not in await _poll(select=False)


async def test_the_day_night_read_is_skipped_without_the_select_platform():
    """VideoInOptions is 1998 lines on a recorder, so it is worth not asking.

    Only the Day/Night select reads it.
    """
    assert DAY_NIGHT not in await _poll(select=False)


async def test_the_day_night_read_is_skipped_when_the_device_has_no_mode():
    """A device that reported no DayNightColor and no image option must not be
    polled for a table it does not serve."""
    c = _coordinator()
    c._supports_day_night_color = False

    await c._async_update_data()

    assert DAY_NIGHT not in c.client.calls


async def test_the_day_night_read_is_kept_for_wdr_or_exposure_alone():
    """The same table carries WDR, so a camera without DayNightColor but
    with a WDR field still has a select reading it. The
    gate used to be Day/Night only, which left those selects stale for ever."""
    c = _coordinator()
    c._supports_day_night_color = False
    c._image_option_fields = frozenset({"WideDynamicRangeMode"})

    await c._async_update_data()

    assert DAY_NIGHT in c.client.calls

    c = _coordinator()
    c._supports_day_night_color = False
    c._image_option_fields = frozenset({"ExposureMode"})
    await c._async_update_data()
    assert DAY_NIGHT in c.client.calls


async def test_video_widget_is_polled_only_when_a_supported_overlay_has_a_reader():
    c = _coordinator()
    c._video_widget_fields = frozenset({"TimeTitle.EncodeBlend"})
    await c._async_update_data()
    assert VIDEO_WIDGET in c.client.calls

    c = _coordinator(switch=False, text=False)
    c._video_widget_fields = frozenset({"TimeTitle.EncodeBlend"})
    await c._async_update_data()
    assert VIDEO_WIDGET not in c.client.calls


async def test_video_widget_is_polled_for_the_custom_title_text_alone():
    """The text field is the second reader of VideoWidget. With the switch
    platform off, a channel that reported CustomTitle[1].Text still needs the
    table."""
    c = _coordinator(switch=False)
    c._video_widget_fields = frozenset({"CustomTitle[1].Text"})
    await c._async_update_data()
    assert VIDEO_WIDGET in c.client.calls

    c = _coordinator(switch=False, text=False)
    c._video_widget_fields = frozenset({"CustomTitle[1].Text"})
    await c._async_update_data()
    assert VIDEO_WIDGET not in c.client.calls


async def test_channel_title_is_polled_only_for_the_text_platform():
    c = _coordinator()
    c._supports_channel_title = True
    await c._async_update_data()
    assert CHANNEL_TITLE in c.client.calls

    c = _coordinator(text=False)
    c._supports_channel_title = True
    await c._async_update_data()
    assert CHANNEL_TITLE not in c.client.calls


async def test_video_widget_is_not_polled_for_a_monitor_without_a_camera():
    """The probe can answer for a VTH's screen, but no switch is created there,
    so reading the table every cycle would feed nothing."""
    c = _coordinator()
    c._video_widget_fields = frozenset({"TimeTitle.EncodeBlend"})
    c.is_indoor_monitor_without_video = lambda: True

    await c._async_update_data()

    assert VIDEO_WIDGET not in c.client.calls


async def test_switch_reads_are_skipped_without_the_switch_platform():
    calls = await _poll(switch=False)

    for api in (DISARMING, NOTIFICATIONS, PRIVACY, ALARM_OUT):
        assert api not in calls, f"{api} is only read by a switch"


async def test_smart_motion_is_read_for_the_switch_or_the_select():
    """SmartMotionDetect carries both the enable (switch) and the sensitivity
    (select), so it is skipped only when neither platform is on."""
    assert SMART_MOTION in await _poll(select=False), "the enable switch still wants it"
    assert SMART_MOTION in await _poll(switch=False), "the sensitivity select wants it"
    assert SMART_MOTION not in await _poll(switch=False, select=False)


async def test_light_reads_are_skipped_without_the_light_platform():
    calls = await _poll(light=False)

    assert LIGHTING_V2 not in calls
    assert INFRARED not in calls


async def test_a_declared_infrared_emitter_is_read_for_the_mode_select_alone():
    """The Infrared Mode select reads both tables, so Light being off keeps them.

    Only for a channel whose own table declared the emitter: one that declared
    only white light has no such select, and is not asked.
    """
    for emitter, options, read in (
        ("InfraredLight", {"light": False}, True),
        ("InfraredLight", {"light": False, "select": False}, False),
        ("WhiteLight", {"light": False}, False),
    ):
        c = _coordinator(**options)
        c.data = {
            "table.Lighting_V2[0][0][0].LightType": emitter,
            "table.Lighting_V2[0][0][0].MiddleLight[0].Light": "50",
        }

        await c._async_update_data()

        assert (LIGHTING_V2 in c.client.calls) is read, (emitter, options)
        assert (INFRARED in c.client.calls) is read, (emitter, options)


async def test_image_controls_are_polled_only_when_a_supported_control_has_a_reader():
    c = _coordinator()
    c._video_image_control_fields = frozenset({"Mirror"})
    await c._async_update_data()
    assert VIDEO_IMAGE_CONTROL in c.client.calls

    c = _coordinator(select=False, switch=False)
    c._video_image_control_fields = frozenset({"Flip", "Rotate90"})
    await c._async_update_data()
    assert VIDEO_IMAGE_CONTROL not in c.client.calls


async def test_video_color_style_polls_profile_mode_only_for_its_select():
    c = _coordinator()
    c._video_color_fields = frozenset({"Style"})

    await c._async_update_data()

    assert VIDEO_IN_MODE in c.client.calls

    c = _coordinator(select=False)
    c._video_color_fields = frozenset({"Style"})

    await c._async_update_data()

    assert VIDEO_IN_MODE not in c.client.calls


async def test_exposure_anti_flicker_polls_only_for_its_select():
    c = _coordinator()
    c._supports_exposure_anti_flicker = True
    await c._async_update_data()
    assert VIDEO_IN_MODE in c.client.calls
    assert GET_EXPOSURE_CONFIG in c.client.calls

    c = _coordinator(select=False)
    c._supports_exposure_anti_flicker = True
    await c._async_update_data()
    assert VIDEO_IN_MODE not in c.client.calls
    assert GET_EXPOSURE_CONFIG not in c.client.calls


async def test_exposure_compensation_polls_only_for_its_number_entity():
    c = _coordinator()
    c._supports_exposure_compensation = True
    await c._async_update_data()
    assert VIDEO_IN_MODE in c.client.calls
    assert c.client.calls.count(GET_EXPOSURE_CONFIG) == 1

    c = _coordinator(number=False)
    c._supports_exposure_compensation = True
    await c._async_update_data()
    assert VIDEO_IN_MODE not in c.client.calls
    assert GET_EXPOSURE_CONFIG not in c.client.calls


async def test_exposure_mode_polls_only_for_its_select():
    c = _coordinator()
    c._supports_exposure_mode = True
    await c._async_update_data()
    assert VIDEO_IN_MODE in c.client.calls
    assert GET_EXPOSURE_CONFIG in c.client.calls

    c = _coordinator(select=False)
    c._supports_exposure_mode = True
    await c._async_update_data()
    assert VIDEO_IN_MODE not in c.client.calls
    assert GET_EXPOSURE_CONFIG not in c.client.calls

    c = _coordinator()
    c._image_option_fields = frozenset({"ExposureMode"})
    await c._async_update_data()
    assert DAY_NIGHT in c.client.calls
    assert VIDEO_IN_MODE not in c.client.calls
    assert GET_EXPOSURE_CONFIG not in c.client.calls


async def test_exposure_table_is_fetched_once_for_select_and_number():
    c = _coordinator()
    c._supports_exposure_anti_flicker = True
    c._supports_exposure_mode = True
    c._supports_exposure_compensation = True

    await c._async_update_data()

    assert c.client.calls.count(GET_EXPOSURE_CONFIG) == 1


async def test_exposure_table_is_fetched_once_for_antiflicker_and_mode():
    c = _coordinator()
    c._supports_exposure_anti_flicker = True
    c._supports_exposure_mode = True

    await c._async_update_data()

    assert c.client.calls.count(GET_EXPOSURE_CONFIG) == 1


async def test_failed_profile_read_keeps_config_ex_for_anti_flicker():
    c = _coordinator()
    c._supports_exposure_anti_flicker = True
    c.data = {
        "table.VideoInMode[0].Config[0]": "0",
        "table.VideoInMode[0].ConfigEx": "Night",
        "table.VideoInMode[1].ConfigEx": "Day",
        "table.VideoInExposure[0][0].AntiFlicker": "1",
        "table.VideoInExposure[0][0].Mode": "0",
        "table.VideoInExposure[0][0].Compensation": "45",
        "table.VideoInExposure[0][1].AntiFlicker": "2",
    }

    async def failed_mode():
        raise TimeoutError("profile read timed out")

    async def exposure():
        return {
            key: value
            for key, value in c.data.items()
            if key.startswith("table.VideoInExposure[")
        }

    c.client.async_get_video_in_mode = failed_mode
    c.client.async_get_exposure_anti_flicker_config = exposure
    c.data = await c._async_update_data()

    assert c.get_exposure_anti_flicker() == "60_hz"
    assert c.data["table.VideoInMode[0].ConfigEx"] == "Night"
    assert "table.VideoInMode[1].ConfigEx" not in c.data


async def test_failed_profile_read_keeps_config_ex_for_video_color_style():
    c = _coordinator()
    c._video_color_fields = frozenset({"Style"})
    c.data = {
        "table.VideoInMode[0].Config[0]": "0",
        "table.VideoInMode[0].ConfigEx": "Night",
        "table.VideoInMode[1].ConfigEx": "Day",
        "table.VideoColor[0][0].Style": "Flamboyant",
        "table.VideoColor[0][1].Style": "Gentle",
    }

    async def failed_mode():
        raise TimeoutError("profile read timed out")

    async def video_color():
        return {
            key: value
            for key, value in c.data.items()
            if key.startswith("table.VideoColor[")
        }

    c.client.async_get_video_in_mode = failed_mode
    c.client.async_get_video_color = video_color

    c.data = await c._async_update_data()

    assert c.get_video_color_style() == "Soft"
    assert c.data["table.VideoInMode[0].ConfigEx"] == "Night"
    assert "table.VideoInMode[1].ConfigEx" not in c.data


# --- a request with two readers survives losing one of them ------------------


async def test_coaxial_status_survives_either_reader():
    """The siren switch and the security light both read this."""
    assert COAXIAL in await _poll(light=False), "the siren switch still needs it"
    assert COAXIAL in await _poll(switch=False), "the security light still needs it"
    assert COAXIAL not in await _poll(light=False, switch=False)


async def test_motion_detection_survives_any_of_its_three_readers():
    """The camera entity and the motion switch read this, and since #1115 so do
    the motion region sliders on `number`. Three readers, so losing any two of
    the platforms must not stop the table being fetched for the third."""
    assert MOTION in await _poll(switch=False, number=False), "the camera needs it"
    assert MOTION in await _poll(camera=False, number=False), "the switch needs it"
    assert MOTION in await _poll(camera=False, switch=False), "the sliders need it"
    assert MOTION not in await _poll(camera=False, switch=False, number=False)


async def test_lighting_v2_survives_losing_the_light_platform_on_a_doorbell():
    """The Amcrest doorbell's "Security Light" is a *select*, not a light.

    Its current_option reads table.Lighting_V2[0][0][1].Mode and .State, so
    gating that table on the light platform alone left the entity reading an
    absent table and reporting "Off" forever.
    """
    c = _coordinator(light=False)
    c.model = "AD410"

    await c._async_update_data()

    assert LIGHTING_V2 in c.client.calls, "the Security Light select still reads it"


async def test_the_doorbell_keeps_it_only_while_something_reads_it():
    c = _coordinator(light=False, select=False)
    c.model = "AD410"

    await c._async_update_data()

    assert LIGHTING_V2 not in c.client.calls


async def test_a_doorbell_with_no_security_light_does_not_start_fetching_it():
    """The gate mirrors the condition select.py creates that entity under, so
    nothing that never had the select begins paying for the read."""
    c = _coordinator(light=False)
    c.model = "DB600"  # an Amcrest doorbell, but no security light
    # The shared fake grants this so the coaxial reads above have a reader. Here the
    # model's own answer is the point, so it goes back.
    c.supports_security_light = lambda: False

    await c._async_update_data()

    assert LIGHTING_V2 not in c.client.calls


# --- turning one platform off must not take another's reads with it ----------


@pytest.mark.parametrize(
    "disabled,still_wanted",
    [
        ("select", [COAXIAL, MOTION, LIGHTING_V2, DISARMING, PRIVACY]),
        ("light", [PTZ, COAXIAL, MOTION, DISARMING, SMART_MOTION, PRIVACY]),
        ("switch", [PTZ, COAXIAL, MOTION, LIGHTING_V2, INFRARED]),
        ("binary_sensor", [PTZ, COAXIAL, MOTION, LIGHTING_V2, DISARMING, PRIVACY]),
    ],
)
async def test_disabling_one_platform_leaves_the_others_alone(disabled, still_wanted):
    calls = await _poll(**{disabled: False})

    for api in still_wanted:
        assert api in calls, f"disabling {disabled} wrongly dropped {api}"


# --- and it is not fetched for a device with nothing that reads it ------------


async def test_a_device_with_nothing_that_reads_the_coaxial_status_is_not_asked():
    """`_supports_coaxial_control` means the endpoint answers, not that this device has a
    siren or a light.

    Measured on a DHI-NVR5464: eleven entries, no siren and no security light entity
    anywhere, and the endpoint asked on every poll. At a 120 second interval that is on
    the order of 7,900 requests a day for a value nothing displays.
    """
    c = _coordinator()
    c.supports_siren = lambda: False
    c.supports_security_light = lambda: False

    await c._async_update_data()

    assert COAXIAL not in c.client.calls


async def test_a_flood_light_still_gets_the_coaxial_status():
    """The reader that is easy to forget. `is_flood_light_on` reads WhiteLight out of this
    same status when the camera reports floodlightmode, so a flood light camera has to keep
    being asked even with no siren and no security light."""
    c = _coordinator()
    c.supports_siren = lambda: False
    c.supports_security_light = lambda: False
    c.is_flood_light = lambda: True
    c.supports_floodlightmode = lambda: True

    await c._async_update_data()

    assert COAXIAL in c.client.calls


async def test_a_flood_light_without_floodlightmode_is_not_asked():
    """On that firmware the same entity reads Lighting_V2 instead."""
    c = _coordinator()
    c.supports_siren = lambda: False
    c.supports_security_light = lambda: False
    c.is_flood_light = lambda: True
    c.supports_floodlightmode = lambda: False

    await c._async_update_data()

    assert COAXIAL not in c.client.calls


# --- the cloud upgrade record belongs to the update platform -----------------


async def test_the_cloud_upgrade_record_is_not_read_without_the_update_platform():
    """It feeds only the informational update entity."""
    c = _coordinator(update=False)
    c._supports_cloud_upgrade = True

    await c._async_update_data()

    assert CLOUD_UPGRADE not in c.client.calls


async def test_the_cloud_upgrade_record_is_read_once_and_reused():
    """The device rewrites it only after its own OTA check, so re-reading it
    every poll would be thousands of requests for a value that has not moved."""
    c = _coordinator()
    c._supports_cloud_upgrade = True

    await c._async_update_data()
    await c._async_update_data()

    assert c.client.calls.count(CLOUD_UPGRADE) == 1


async def test_profile_schedule_reuses_video_in_mode_when_time_platform_reads_it():
    coordinator = _coordinator(time=True)
    coordinator._profile_schedule_times = object()

    await coordinator._async_update_data()

    assert coordinator.client.calls.count(VIDEO_IN_MODE) == 1


async def test_profile_schedule_does_not_fetch_when_time_platform_is_off():
    coordinator = _coordinator(time=False)
    coordinator._profile_schedule_times = object()

    await coordinator._async_update_data()

    assert VIDEO_IN_MODE not in coordinator.client.calls


CHIME = "async_get_external_doorbell"


async def test_the_doorbell_chime_polls_only_for_its_select():
    """#1258. Read where the probe found the table and the select platform is
    on, and nowhere else."""
    c = _coordinator()
    c._supports_doorbell_chime = True
    await c._async_update_data()
    assert CHIME in c.client.calls

    c = _coordinator(select=False)
    c._supports_doorbell_chime = True
    await c._async_update_data()
    assert CHIME not in c.client.calls

    c = _coordinator()
    await c._async_update_data()
    assert CHIME not in c.client.calls
