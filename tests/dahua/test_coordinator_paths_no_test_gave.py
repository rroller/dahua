"""Coordinator paths no test ran, measured with branch coverage on main.

Most are refusals: a setter that must not write when it cannot establish what the
device holds now, a getter that must say "unknown" rather than guess, and a late
capability retry that must report a capability only the first time it appears.
The rest are a recorder's alarm input reaching its own sensor, and the handlers
that keep one failing read or listener from taking the others with it.
"""

import logging
from datetime import time as datetime_time
from types import SimpleNamespace

import pytest

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua import coordinator as coordinator_module
from custom_components.dahua.const import (
    EXPOSURE_COMPENSATION_MAX,
    EXPOSURE_COMPENSATION_MIN,
)
from custom_components.dahua.coordinator import (
    ExposureModeTransport,
    active_profile_index,
    alarm_input_event_code,
    exposure_mode_options,
    image_option_fields,
    legacy_exposure_mode_option,
    video_color_style_option,
    video_color_style_supported,
    video_widget_fields,
)
from custom_components.dahua.client import VTH_PHONE_TABLE
from custom_components.dahua.profile import PROFILE_MANAGEMENT_OPTIONS
from tests.dahua.test_a_recognised_face import MARK
from tests.dahua.test_a_recognised_face import _coordinator as _face_coordinator

CHANNEL = 3
# What VideoInMode answers when channel 3 is on profile 1 (Night).
MODE = {f"table.VideoInMode[{CHANNEL}].Config[0]": "1"}


class _Client:
    """Records every call, answers reads from `answers`."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def __getattr__(self, name):
        if not name.startswith("async_"):
            raise AttributeError(name)

        async def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return self.answers.get(name)

        return call


def _coordinator(data=None, **answers):
    c = object.__new__(DahuaDataUpdateCoordinator)
    c._channel = CHANNEL
    c._address = "10.0.0.5"
    c.data = dict(data or {})
    c.client = _Client(**answers)
    return c


def _writes(c):
    return [call for call in c.client.calls if "set" in call[0]]


def test_the_fixture_mode_names_a_profile():
    """Everything below that expects a write relies on this."""
    assert active_profile_index(MODE, CHANNEL) is not None


# --- pure helpers given something that is not a table ------------------------------


@pytest.mark.parametrize("data", [None, [], "table", 3])
def test_a_helper_given_no_table_reports_nothing(data):
    assert legacy_exposure_mode_option(data, 0) is None
    assert video_color_style_option(data, 0, 0) is None
    assert video_color_style_supported(data, 0) is False
    assert image_option_fields(data, 0) == frozenset()
    assert video_widget_fields(data, 0) == frozenset()


def test_no_current_exposure_mode_means_no_options():
    assert exposure_mode_options({}, 0, 0) == ()


# --- exposure: nothing is written that cannot be checked first -----------------------


async def test_an_unknown_anti_flicker_option_reads_and_writes_nothing():
    c = _coordinator()

    await c.async_set_exposure_anti_flicker("120_hz")

    assert c.client.calls == []


async def test_exposure_mode_with_no_transport_is_refused():
    c = _coordinator()

    with pytest.raises(ValueError, match="Exposure Mode is not supported"):
        await c.async_set_exposure_mode("Auto")
    assert c.client.calls == []


def _profile_exposure(data=None, **answers):
    c = _coordinator(data, **answers)
    c._supports_exposure_mode = True
    return c


async def test_an_unknown_exposure_mode_is_refused_before_anything_is_read():
    c = _profile_exposure()

    with pytest.raises(ValueError, match="Unsupported Exposure Mode option"):
        await c.async_set_exposure_mode("Sideways")
    assert c.client.calls == []


async def test_exposure_mode_is_not_written_without_a_known_profile():
    c = _profile_exposure(async_get_video_in_mode={})

    with pytest.raises(ConnectionError, match="VideoInMode profile"):
        await c.async_set_exposure_mode("Auto")
    assert _writes(c) == []


@pytest.mark.parametrize("held", [None, "99", "auto"])
async def test_exposure_mode_is_not_written_over_a_mode_it_cannot_read(held):
    exposure = {} if held is None else {f"table.VideoInExposure[3][1].Mode": held}
    c = _profile_exposure(
        async_get_video_in_mode=MODE,
        async_get_exposure_anti_flicker_config=exposure,
    )

    with pytest.raises(ConnectionError, match="VideoInExposure Mode value"):
        await c.async_set_exposure_mode("Auto")
    assert _writes(c) == []


@pytest.mark.parametrize("value", [50.0, "50", True, None])
async def test_compensation_must_be_a_whole_number(value):
    c = _coordinator()

    with pytest.raises(ValueError, match="must be an integer"):
        await c.async_set_exposure_compensation(value)
    assert c.client.calls == []


@pytest.mark.parametrize(
    "value", [EXPOSURE_COMPENSATION_MIN - 1, EXPOSURE_COMPENSATION_MAX + 1]
)
async def test_compensation_out_of_range_is_refused(value):
    c = _coordinator()

    with pytest.raises(ValueError, match="out of range"):
        await c.async_set_exposure_compensation(value)
    assert c.client.calls == []


async def test_compensation_is_not_written_without_a_known_profile():
    c = _coordinator(async_get_video_in_mode={})

    with pytest.raises(ConnectionError, match="VideoInMode profile"):
        await c.async_set_exposure_compensation(50)
    assert _writes(c) == []


async def test_compensation_is_not_written_over_a_value_it_cannot_read():
    c = _coordinator(
        async_get_video_in_mode=MODE, async_get_exposure_anti_flicker_config={}
    )

    with pytest.raises(ConnectionError, match="Compensation value"):
        await c.async_set_exposure_compensation(50)
    assert _writes(c) == []


# --- exposure getters ------------------------------------------------------------


def test_with_no_known_profile_the_exposure_getters_say_nothing():
    """Not profile 0 by default: a value held there is not this channel's
    unless VideoInMode says profile 0 is the one in use."""
    c = _coordinator(
        {
            f"table.VideoInExposure[{CHANNEL}][0].AntiFlicker": "1",
            f"table.VideoInExposure[{CHANNEL}][0].Mode": "0",
        }
    )
    assert c.get_exposure_anti_flicker() is None

    c._supports_exposure_mode = True
    assert c.get_exposure_mode_transport() is ExposureModeTransport.PROFILE
    assert c.get_exposure_mode_option() is None
    assert c.get_exposure_mode_options() == ()


def test_with_no_exposure_transport_there_is_no_mode_and_no_options():
    """Even with a readable Mode on the active profile: without a transport
    there is nothing that could write it."""
    c = _coordinator({**MODE, f"table.VideoInExposure[{CHANNEL}][1].Mode": "0"})

    assert c.get_exposure_mode_transport() is None
    assert c.get_exposure_mode_option() is None
    assert c.get_exposure_mode_options() == ()


# --- video colour style --------------------------------------------------------------


async def test_an_unknown_style_reads_and_writes_nothing():
    c = _coordinator()

    await c.async_set_video_color_style("Neon")

    assert c.client.calls == []


async def test_a_style_is_not_written_without_a_known_profile():
    c = _coordinator(async_get_video_in_mode={})

    with pytest.raises(ConnectionError, match="VideoInMode profile"):
        await c.async_set_video_color_style("Vivid")
    assert _writes(c) == []


def test_with_no_known_profile_there_is_no_style():
    c = _coordinator({f"table.VideoColor[{CHANNEL}][0].Style": "Standard"})
    assert c.get_video_color_style() is None


# --- profile management -------------------------------------------------------------


def _profiles(supported=True, read_back=None):
    c = _coordinator()
    c.supports_profile_management = lambda: supported
    c.client.answers["async_set_profile_management"] = read_back
    return c


async def test_profile_management_is_not_written_on_a_channel_without_it():
    c = _profiles(supported=False)

    with pytest.raises(ConnectionError, match="not supported on this channel"):
        await c.async_set_profile_management_mode(PROFILE_MANAGEMENT_OPTIONS[0])
    assert c.client.calls == []


async def test_an_unknown_profile_option_is_not_written():
    c = _profiles()

    with pytest.raises(ValueError, match="Unknown profile management option"):
        await c.async_set_profile_management_mode("sometimes")
    assert c.client.calls == []


async def test_a_profile_mode_that_reads_back_differently_is_not_remembered():
    held, wanted, other = PROFILE_MANAGEMENT_OPTIONS[:3]
    c = _profiles(read_back=other)
    c._profile_management_mode = held

    with pytest.raises(ConnectionError, match="read back"):
        await c.async_set_profile_management_mode(wanted)

    assert c.client.calls == [("async_set_profile_management", (CHANNEL, wanted), {})]
    assert c.get_profile_management_mode() == held


async def test_a_profile_mode_that_reads_back_is_remembered():
    wanted = PROFILE_MANAGEMENT_OPTIONS[1]
    c = _profiles(read_back=wanted)

    await c.async_set_profile_management_mode(wanted)

    assert c.get_profile_management_mode() == wanted


def test_nothing_is_reported_before_the_profile_is_read():
    c = _coordinator()
    assert c.get_profile_management_mode() is None
    assert c.get_profile_schedule_times() is None


async def test_the_schedule_the_device_kept_is_the_one_remembered():
    kept = object()
    c = _coordinator(async_set_profile_schedule_times=kept)

    await c.async_set_profile_schedule_times(day_start=datetime_time(6, 30))

    assert c.client.calls == [
        (
            "async_set_profile_schedule_times",
            (CHANNEL, datetime_time(6, 30), None),
            {},
        )
    ]
    assert c.get_profile_schedule_times() is kept


# --- titles --------------------------------------------------------------------------


async def test_the_channel_title_is_written_on_this_channel():
    c = _coordinator()

    await c.async_set_channel_title("Gate")

    assert c.client.calls == [
        ("async_set_service_set_channel_title", (CHANNEL, "Gate", ""), {})
    ]


async def test_the_custom_title_is_the_first_custom_row_on_this_channel():
    c = _coordinator()

    await c.async_set_custom_title("Back lane")

    assert c.client.calls == [
        ("async_set_service_set_text_overlay", (CHANNEL, 1, "Back lane"), {})
    ]


# --- getters that must say "unknown" --------------------------------------------------


@pytest.mark.parametrize("raw, value", [("40", 40), ("forty", None), ("", None)])
def test_a_picture_number_that_is_not_a_number_is_unknown(raw, value):
    c = _coordinator({f"table.VideoColor[{CHANNEL}][0].Brightness": raw})
    assert c.get_video_color("Brightness") == value
    assert _coordinator({}).get_video_color("Brightness") is None


@pytest.mark.parametrize(
    "field, raw, value",
    [
        ("Rotate90", "1", 1),
        ("Rotate90", "sideways", None),
        ("Flip", "true", True),
        ("Flip", "yes", None),
        ("Freeze", "true", None),
    ],
)
def test_an_image_control_reads_only_what_it_understands(field, raw, value):
    c = _coordinator({f"table.VideoImageControl[{CHANNEL}].{field}": raw})
    assert c.get_video_image_control(field) == value


@pytest.mark.parametrize("raw, value", [("80", 80), ("loud", None), (None, None)])
def test_a_monitor_volume_that_is_not_a_number_is_unknown(raw, value):
    data = {} if raw is None else {f"table.{VTH_PHONE_TABLE}.RingVolume": raw}
    assert _coordinator(data).get_vth_phone_number("RingVolume") == value


@pytest.mark.parametrize(
    "raw, value",
    [("0", "Off"), (" 1 ", "On"), ("2", "Mode 2"), ("7", None), (None, None)],
)
def test_the_wdr_word_is_one_it_maps_or_nothing(raw, value):
    key = f"table.VideoInOptions[{CHANNEL}].WideDynamicRangeMode"
    data = {} if raw is None else {key: raw}
    assert _coordinator(data).get_wide_dynamic_range_option() == value


@pytest.mark.parametrize(
    "modes, shown",
    [
        (["WhiteMode", "WhiteMode"], "WhiteMode"),
        (["WhiteMode", "AIMode"], None),
        ([], None),
    ],
)
def test_the_lighting_scheme_is_the_one_every_scene_agrees_on(modes, shown):
    data = {
        f"table.LightingScheme[{CHANNEL}][{i}].LightingMode": mode
        for i, mode in enumerate(modes)
    }
    data["table.LightingScheme[4][0].LightingMode"] = "AIMode"
    assert _coordinator(data).get_lighting_scheme() == shown


# --- the box and its channels ------------------------------------------------------


@pytest.mark.parametrize(
    "channel_serial, separate, stands_in",
    [("SN", False, True), ("SN", True, False), ("SN_2", False, False)],
)
def test_only_the_bare_serial_with_no_host_device_stands_in_for_the_box(
    channel_serial, separate, stands_in
):
    c = _coordinator()
    c.get_serial_number = lambda: channel_serial
    c.get_device_serial_number = lambda: "SN"
    c.uses_separate_host_device = lambda: separate

    assert c.stands_in_for_the_host() is stands_in


def test_removing_a_plate_listener_twice_is_harmless():
    c = _coordinator()
    c._plate_listeners = []
    keep = lambda: None  # noqa: E731
    c._plate_listeners.append(keep)
    remove = c.add_plate_listener(lambda: None)

    remove()
    remove()

    assert c._plate_listeners == [keep]


# --- a recorder's alarm input reaches its own sensor --------------------------------


def _dispatcher(alarm_inputs):
    c = object.__new__(DahuaDataUpdateCoordinator)
    c._channel = 0
    c._dahua_event_timestamp = {}
    c._dahua_event_listeners = {}
    c._recent_events = None
    c._alarm_inputs = alarm_inputs
    fired = {}
    for code in ("AlarmLocal",) + tuple(alarm_input_event_code(i) for i in range(16)):
        key = c.get_event_key(code)
        c._dahua_event_listeners[key] = [
            lambda code=code: fired.setdefault(code, []).append(1)
        ]
    return c, fired


def _stamp(c, code):
    return c._dahua_event_timestamp.get(c.get_event_key(code), 0)


def test_an_alarm_input_event_moves_that_inputs_sensor_and_no_other():
    inputs = [{"index": 3, "name": "Alarm-in Port4", "enabled": True}]
    c, fired = _dispatcher(inputs)

    c._dispatch_event({"Code": "AlarmLocal", "action": "Start", "index": "3"}, "Start")

    assert _stamp(c, alarm_input_event_code(3)) > 0
    assert _stamp(c, alarm_input_event_code(4)) == 0
    assert alarm_input_event_code(3) in fired
    assert alarm_input_event_code(4) not in fired
    # The shared code still moves too.
    assert "AlarmLocal" in fired

    c._dispatch_event({"Code": "AlarmLocal", "action": "Stop", "index": "3"}, "Stop")

    assert _stamp(c, alarm_input_event_code(3)) == 0


def test_without_probed_inputs_only_the_shared_code_moves():
    c, fired = _dispatcher([])

    c._dispatch_event({"Code": "AlarmLocal", "action": "Start", "index": "3"}, "Start")

    assert list(fired) == ["AlarmLocal"]


# --- one failure must not take the rest with it -------------------------------------


def test_a_face_listener_that_fails_does_not_stop_the_next(caplog):
    c = _face_coordinator()
    heard = []

    def broken():
        raise RuntimeError("listener bug")

    c.add_face_listener(broken)
    c.add_face_listener(lambda: heard.append(True))

    with caplog.at_level(logging.WARNING, logger=coordinator_module.__name__):
        c._handle_face_recognition(MARK)

    assert heard == [True]
    assert "Error calling a face listener" in caplog.text


class _Failing:
    async def async_get_config(self, name):
        raise TimeoutError("Encode")

    async def async_get_remote_devices(self):
        raise TimeoutError("RemoteDevice")


async def test_an_unreadable_encode_table_leaves_the_codecs_as_they_were():
    c = _coordinator()
    c.client = _Failing()
    c._stream_codecs = {"Main": "H.264"}

    await c._async_read_stream_codecs()

    assert c._stream_codecs == {"Main": "H.264"}


async def test_an_unreadable_remote_device_table_leaves_the_slots_as_they_were():
    c = _coordinator()
    c.client = _Failing()
    c._remote_devices = {"kept": True}

    await c._async_refresh_remote_devices()

    assert c._remote_devices == {"kept": True}


async def test_a_failed_motion_push_check_does_not_reach_the_poll(monkeypatch):
    class _Stream:
        async def async_check_video_motion_is_pushed(self):
            raise ConnectionError("stream gone")

    monkeypatch.setattr(coordinator_module, "_host_stream", lambda hass, a: _Stream())
    c = _coordinator()
    c.hass = None

    await c._async_check_video_motion_is_pushed()


# --- late capability retries report a capability once ---------------------------------


@pytest.mark.parametrize(
    "found, already, reported",
    [(True, False, True), (True, True, False), (False, False, False)],
)
async def test_a_late_infrared_light_is_reported_only_when_new(
    found, already, reported
):
    c = _coordinator()
    c._supports_lighting = already

    async def detect():
        return found

    c.async_detect_lighting_support = detect

    assert await c._async_retry_lighting() is reported
    assert c._supports_lighting is (already or found)


@pytest.mark.parametrize(
    "method, control",
    [
        ("_async_retry_audio_output_volume", "speaker_volume"),
        ("_async_retry_audio_in_denoise", "noise_filter"),
    ],
)
@pytest.mark.parametrize(
    "found, already, reported",
    [(True, False, True), (True, True, False), (False, False, False)],
)
async def test_a_late_audio_control_is_reported_only_when_new(
    method, control, found, already, reported
):
    c = _coordinator()
    c._audio_control_owners = {control: 0} if already else {}
    asked = []

    async def probe(name):
        asked.append(name)
        return found

    c._async_probe_audio_control = probe

    assert await getattr(c, method)() is reported
    assert asked == [control]


@pytest.mark.parametrize(
    "found, already, reported",
    [(True, False, True), (True, True, False), (False, False, False)],
)
async def test_late_image_controls_are_reported_only_when_new(found, already, reported):
    c = _coordinator()
    c._video_image_control_fields = frozenset({"Flip"}) if already else frozenset()

    async def probe():
        return found

    c._async_probe_video_image_control = probe

    assert await c._async_retry_video_image_control() is reported


@pytest.mark.parametrize(
    "found, already, reported",
    [(True, False, True), (True, True, False), (False, False, False)],
)
async def test_a_late_channel_title_is_reported_only_when_new(found, already, reported):
    c = _coordinator()
    c._supports_channel_title = already

    async def probe():
        return found

    c._async_probe_channel_title = probe

    assert await c._async_retry_channel_title() is reported


async def test_a_retry_that_times_out_again_spends_its_attempt_and_nothing_else(
    monkeypatch,
):
    name = "lighting"
    c = _coordinator()
    c.hass = None
    c._probe_refusals = {
        name: {"answered": False, "status": None, "error": "TimeoutError"}
    }
    asked = []

    async def still_silent(coordinator):
        asked.append(coordinator)
        raise TimeoutError("still nothing")

    monkeypatch.setitem(coordinator_module.RETRYABLE_CAPABILITIES, name, still_silent)
    notified = []
    monkeypatch.setattr(
        coordinator_module,
        "async_notify_capability_discovered",
        lambda *a: notified.append(a),
    )

    await c._async_retry_unanswered_capabilities()

    assert asked == [c]
    assert c._capability_retries == {name: 1}
    assert c._capability_probes_in_flight == set()
    assert name in c.probes_that_did_not_answer()
    assert notified == []
