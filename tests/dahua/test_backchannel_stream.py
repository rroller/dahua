"""Choose which RTSP stream carries the two-way audio backchannel (#1253).

Dahua cameras accept only one RTSP backchannel at a time across all streams,
so watching the Main stream live on a dashboard holds the single backchannel
and silences talking on the Sub stream. Restricting `backchannel_stream` to
one stream adds `#backchannel=0` and hides the talk button on the others.
"""

from dataclasses import dataclass
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigSubentry, SOURCE_RECONFIGURE
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua import camera as camera_module
from custom_components.dahua.camera import DahuaCamera, stream_disables_backchannel
from custom_components.dahua.config_flow import (
    DahuaChannelSubentryFlow,
    DahuaOptionsFlowHandler,
)
from custom_components.dahua.const import (
    BACKCHANNEL_STREAMS,
    BACKCHANNEL_STREAM_ALL,
    BACKCHANNEL_STREAM_MAIN,
    BACKCHANNEL_STREAM_SUB,
    BACKCHANNEL_STREAM_SUB_2,
    CONF_BACKCHANNEL_STREAM,
    CONF_CHANNEL,
    CONF_DISABLE_BACKCHANNEL,
    CONF_NAME,
    DOMAIN,
)
from custom_components.dahua.migrate import CHANNEL_SUBENTRY

TRANSLATIONS_EN = (
    Path(__file__).resolve().parents[2]
    / "custom_components"
    / "dahua"
    / "translations"
    / "en.json"
)


@dataclass(frozen=True, kw_only=True)
class _Capabilities:
    two_way_audio: bool = False


class _Client:
    @staticmethod
    def to_stream_name(subtype):
        if subtype == 0:
            return "Main"
        if subtype == 1:
            return "Sub"
        return f"Sub_{subtype}"

    @staticmethod
    def get_rtsp_stream_url(channel, subtype):
        return "rtsp://host/cam?channel=%s&subtype=%s" % (channel, subtype)


class _Coordinator:
    client = _Client()
    channel_option = DahuaDataUpdateCoordinator.channel_option

    def __init__(self, talks=True, channel_config=None, **options):
        self.config_entry = SimpleNamespace(
            title="Front Gate", data={}, options=dict(options)
        )
        self._channel_config = dict(channel_config or {})
        self._talks = talks

    def supports_talking(self):
        return self._talks

    def get_channel(self):
        return 0

    def get_channel_number(self):
        return 1

    def get_serial_number(self):
        return "SERIAL"


@pytest.fixture
def capabilities(monkeypatch):
    monkeypatch.setattr(camera_module, "CameraEntityCapabilities", _Capabilities)


# --- pure helper ------------------------------------------------------------


@pytest.mark.parametrize(
    "backchannel_stream,stream_index,expected",
    [
        (BACKCHANNEL_STREAM_ALL, 0, False),
        (BACKCHANNEL_STREAM_ALL, 1, False),
        (BACKCHANNEL_STREAM_ALL, 2, False),
        (BACKCHANNEL_STREAM_MAIN, 0, False),
        (BACKCHANNEL_STREAM_MAIN, 1, True),
        (BACKCHANNEL_STREAM_MAIN, 2, True),
        (BACKCHANNEL_STREAM_SUB, 0, True),
        (BACKCHANNEL_STREAM_SUB, 1, False),
        (BACKCHANNEL_STREAM_SUB, 2, True),
        (BACKCHANNEL_STREAM_SUB_2, 0, True),
        (BACKCHANNEL_STREAM_SUB_2, 1, True),
        (BACKCHANNEL_STREAM_SUB_2, 2, False),
        ("unexpected", 0, False),
        ("", 1, False),
    ],
)
def test_stream_disables_backchannel(backchannel_stream, stream_index, expected):
    assert (
        stream_disables_backchannel(False, backchannel_stream, stream_index) is expected
    )


@pytest.mark.parametrize("stream_choice", [*BACKCHANNEL_STREAMS, "unexpected"])
@pytest.mark.parametrize("stream_index", [0, 1, 2])
def test_disable_backchannel_overrides_any_stream_choice(stream_choice, stream_index):
    assert stream_disables_backchannel(True, stream_choice, stream_index) is True


# --- DahuaCamera stream source and capability -------------------------------


async def test_all_streams_keep_backchannel_and_talk_button_by_default(capabilities):
    coordinator = _Coordinator()
    for stream_index in (0, 1, 2):
        cam = DahuaCamera(coordinator, stream_index, coordinator.config_entry)
        assert await cam.stream_source() == (
            f"rtsp://host/cam?channel=1&subtype={stream_index}"
        )
        assert cam._attr_camera_entity_capabilities == _Capabilities(two_way_audio=True)


async def test_main_only_closes_backchannel_on_sub_streams(capabilities):
    coordinator = _Coordinator(**{CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_MAIN})
    main_cam = DahuaCamera(coordinator, 0, coordinator.config_entry)
    sub_cam = DahuaCamera(coordinator, 1, coordinator.config_entry)
    sub2_cam = DahuaCamera(coordinator, 2, coordinator.config_entry)

    assert await main_cam.stream_source() == "rtsp://host/cam?channel=1&subtype=0"
    assert await sub_cam.stream_source() == (
        "rtsp://host/cam?channel=1&subtype=1#backchannel=0"
    )
    assert await sub2_cam.stream_source() == (
        "rtsp://host/cam?channel=1&subtype=2#backchannel=0"
    )
    assert main_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=True
    )
    assert sub_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )
    assert sub2_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )


async def test_sub_only_closes_backchannel_on_main_and_sub2(capabilities, monkeypatch):
    coordinator = _Coordinator(**{CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB})
    main_cam = DahuaCamera(coordinator, 0, coordinator.config_entry)
    sub_cam = DahuaCamera(coordinator, 1, coordinator.config_entry)
    sub2_cam = DahuaCamera(coordinator, 2, coordinator.config_entry)

    assert await main_cam.stream_source() == (
        "rtsp://host/cam?channel=1&subtype=0#backchannel=0"
    )
    assert await sub_cam.stream_source() == "rtsp://host/cam?channel=1&subtype=1"
    assert await sub2_cam.stream_source() == (
        "rtsp://host/cam?channel=1&subtype=2#backchannel=0"
    )
    assert main_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )
    assert sub_cam._attr_camera_entity_capabilities == _Capabilities(two_way_audio=True)
    assert sub2_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )

    # A coordinator poll update must keep the talk button disabled on Main.
    monkeypatch.setattr(main_cam, "async_write_ha_state", lambda: None)
    main_cam._handle_coordinator_update()
    assert main_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )


async def test_sub2_only_keeps_backchannel_only_on_stream_2(capabilities):
    coordinator = _Coordinator(**{CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB_2})
    main_cam = DahuaCamera(coordinator, 0, coordinator.config_entry)
    sub_cam = DahuaCamera(coordinator, 1, coordinator.config_entry)
    sub2_cam = DahuaCamera(coordinator, 2, coordinator.config_entry)

    assert await main_cam.stream_source() == (
        "rtsp://host/cam?channel=1&subtype=0#backchannel=0"
    )
    assert await sub_cam.stream_source() == (
        "rtsp://host/cam?channel=1&subtype=1#backchannel=0"
    )
    assert await sub2_cam.stream_source() == "rtsp://host/cam?channel=1&subtype=2"
    assert main_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )
    assert sub_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )
    assert sub2_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=True
    )


async def test_disable_backchannel_still_wins_over_stream_choice(capabilities):
    coordinator = _Coordinator(
        **{
            CONF_DISABLE_BACKCHANNEL: True,
            CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB,
        }
    )
    for stream_index in (0, 1, 2):
        cam = DahuaCamera(coordinator, stream_index, coordinator.config_entry)
        assert await cam.stream_source() == (
            f"rtsp://host/cam?channel=1&subtype={stream_index}#backchannel=0"
        )
        assert cam._attr_camera_entity_capabilities == _Capabilities(
            two_way_audio=False
        )


async def test_channel_subentry_backchannel_stream_wins_over_entry(capabilities):
    ch0 = _Coordinator(
        channel_config={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB},
        **{CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_MAIN},
    )
    ch1 = _Coordinator(
        channel_config={},
        **{CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_MAIN},
    )

    ch0_main = DahuaCamera(ch0, 0, ch0.config_entry)
    ch0_sub = DahuaCamera(ch0, 1, ch0.config_entry)
    ch1_main = DahuaCamera(ch1, 0, ch1.config_entry)

    assert await ch0_main.stream_source() == (
        "rtsp://host/cam?channel=1&subtype=0#backchannel=0"
    )
    assert await ch0_sub.stream_source() == "rtsp://host/cam?channel=1&subtype=1"
    assert await ch1_main.stream_source() == "rtsp://host/cam?channel=1&subtype=0"
    assert ch0_main._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )
    assert ch0_sub._attr_camera_entity_capabilities == _Capabilities(two_way_audio=True)
    assert ch1_main._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=True
    )


def test_speakerless_camera_gets_no_talk_button_even_on_selected_stream(capabilities):
    coordinator = _Coordinator(
        talks=False, **{CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB}
    )
    sub_cam = DahuaCamera(coordinator, 1, coordinator.config_entry)
    assert sub_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )


# --- Options flow, subentry flow, and selector translations -----------------


def _schema_defaults_and_validators(result):
    defaults = {}
    validators = {}
    for marker, validator in result["data_schema"].schema.items():
        key = str(marker.schema)
        default = getattr(marker, "default", None)
        defaults[key] = default() if callable(default) else default
        validators[key] = validator
    return defaults, validators


async def test_options_form_defaults_preserves_and_validates_backchannel_stream(hass):
    entry_default = MockConfigEntry(
        domain=DOMAIN, data={"address": "10.0.0.1"}, options={}
    )
    entry_default.add_to_hass(hass)

    handler = DahuaOptionsFlowHandler()
    handler.hass = hass
    handler.handler = entry_default.entry_id
    handler.options = {}
    res_default = await handler.async_step_user()
    defaults, validators = _schema_defaults_and_validators(res_default)
    assert defaults[CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_ALL
    for valid in BACKCHANNEL_STREAMS:
        assert validators[CONF_BACKCHANNEL_STREAM](valid) == valid
    with pytest.raises(vol.Invalid):
        validators[CONF_BACKCHANNEL_STREAM]("bogus")

    entry_sub = MockConfigEntry(
        domain=DOMAIN,
        data={"address": "10.0.0.1"},
        options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB},
    )
    entry_sub.add_to_hass(hass)
    handler2 = DahuaOptionsFlowHandler()
    handler2.hass = hass
    handler2.handler = entry_sub.entry_id
    handler2.options = dict(entry_sub.options)
    res_sub = await handler2.async_step_user()
    defaults_sub, _ = _schema_defaults_and_validators(res_sub)
    assert defaults_sub[CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_SUB


async def test_subentry_reconfigure_defaults_and_preserves_backchannel_stream():
    flow = DahuaChannelSubentryFlow()
    flow._get_reconfigure_subentry = lambda: SimpleNamespace(
        data={CONF_CHANNEL: 2}, title="Channel 3"
    )
    res_default = await flow.async_step_reconfigure()
    defaults, validators = _schema_defaults_and_validators(res_default)
    assert defaults[CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_ALL
    with pytest.raises(vol.Invalid):
        validators[CONF_BACKCHANNEL_STREAM]("bogus")

    flow._get_reconfigure_subentry = lambda: SimpleNamespace(
        data={CONF_CHANNEL: 2, CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB},
        title="Channel 3",
    )
    res_sub = await flow.async_step_reconfigure()
    defaults_sub, _ = _schema_defaults_and_validators(res_sub)
    assert defaults_sub[CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_SUB


def test_every_backchannel_stream_option_has_an_english_selector_label():
    en = json.loads(TRANSLATIONS_EN.read_text(encoding="utf-8"))
    options = en["selector"][CONF_BACKCHANNEL_STREAM]["options"]
    assert set(options) == set(BACKCHANNEL_STREAMS)
    for key, label in options.items():
        assert isinstance(label, str) and label.strip(), key


# --- a chosen stream the channel does not have ---------------------------------


@pytest.mark.parametrize("stream_index", [0, 1])
def test_a_stream_the_channel_lacks_is_treated_as_all_streams(stream_index):
    """Sub stream 2 on a channel with two streams would close the backchannel on
    every stream it has: `disable_backchannel` by another name."""
    assert (
        stream_disables_backchannel(
            False, BACKCHANNEL_STREAM_SUB_2, stream_index, max_streams=2
        )
        is False
    )


def test_a_stream_the_channel_has_still_selects():
    assert stream_disables_backchannel(False, BACKCHANNEL_STREAM_SUB, 0, max_streams=2)
    assert not stream_disables_backchannel(
        False, BACKCHANNEL_STREAM_SUB, 1, max_streams=2
    )
    assert stream_disables_backchannel(
        False, BACKCHANNEL_STREAM_SUB_2, 0, max_streams=3
    )


def test_disable_backchannel_still_wins_when_the_stream_is_missing():
    assert stream_disables_backchannel(True, BACKCHANNEL_STREAM_SUB_2, 0, max_streams=2)


async def test_a_two_stream_camera_keeps_talking_when_sub_2_is_chosen(capabilities):
    class _TwoStreams(_Coordinator):
        def get_max_streams(self):
            return 2

    coordinator = _TwoStreams(**{CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB_2})
    for stream_index in (0, 1):
        cam = DahuaCamera(coordinator, stream_index, coordinator.config_entry)
        assert await cam.stream_source() == (
            f"rtsp://host/cam?channel=1&subtype={stream_index}"
        )
        assert cam._attr_camera_entity_capabilities == _Capabilities(two_way_audio=True)


async def test_a_bare_coordinator_double_without_max_streams_still_builds(capabilities):
    """Tests built with object.__new__(DahuaDataUpdateCoordinator) inherit
    get_max_streams without setting _max_streams."""
    coordinator = object.__new__(DahuaDataUpdateCoordinator)
    coordinator.client = _Client()
    coordinator._channel = 0
    coordinator._device_class = "IPC"
    coordinator.model = "DH-IPC-HDW3549H-AS-PV"
    coordinator._nvr_active_deterrence = False
    coordinator._channel_config = {}
    coordinator.config_entry = SimpleNamespace(
        title="Front Gate",
        data={},
        options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_MAIN},
    )
    coordinator.get_channel_number = lambda: 1
    coordinator.get_serial_number = lambda: "SERIAL"
    coordinator._supports_audio_output = True

    main_cam = DahuaCamera(coordinator, 0, coordinator.config_entry)
    sub_cam = DahuaCamera(coordinator, 1, coordinator.config_entry)

    assert await main_cam.stream_source() == "rtsp://host/cam?channel=1&subtype=0"
    assert await sub_cam.stream_source() == (
        "rtsp://host/cam?channel=1&subtype=1#backchannel=0"
    )
    assert main_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=True
    )
    assert sub_cam._attr_camera_entity_capabilities == _Capabilities(
        two_way_audio=False
    )


def _reconfigure_flow(subentry_data, parent_options=None, title="Channel 3"):
    subentry = SimpleNamespace(data=dict(subentry_data), title=title)
    parent = SimpleNamespace(options=dict(parent_options or {}))
    saved = {}

    flow = DahuaChannelSubentryFlow()
    flow._get_reconfigure_subentry = lambda: subentry
    flow._get_entry = lambda: parent

    def update_and_abort(entry, target_subentry, *, data, title):
        saved["entry"] = entry
        saved["subentry"] = target_subentry
        saved["data"] = data
        saved["title"] = title
        return {"type": "abort", "reason": "reconfigure_successful"}

    flow.async_update_and_abort = update_and_abort
    return flow, saved


async def test_reconfigure_defaults_to_parent_inherited_backchannel_stream():
    flow, _ = _reconfigure_flow(
        {CONF_CHANNEL: 2},
        parent_options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB},
    )
    res = await flow.async_step_reconfigure()
    defaults, _ = _schema_defaults_and_validators(res)
    assert defaults[CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_SUB


async def test_reconfigure_unrelated_edit_preserves_parent_inheritance():
    flow, saved = _reconfigure_flow(
        {CONF_CHANNEL: 2, "name": "Old Name"},
        parent_options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB},
        title="Old Name",
    )
    res = await flow.async_step_reconfigure(
        {
            "name": "New Name",
            CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB,
        }
    )
    assert res["reason"] == "reconfigure_successful"
    assert saved["title"] == "New Name"
    assert CONF_BACKCHANNEL_STREAM not in saved["data"]


async def test_reconfigure_explicit_override_is_stored():
    flow, saved = _reconfigure_flow(
        {CONF_CHANNEL: 2, "name": "Old Name"},
        parent_options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB},
        title="Old Name",
    )
    await flow.async_step_reconfigure(
        {
            "name": "Old Name",
            CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_MAIN,
        }
    )
    assert saved["data"][CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_MAIN


async def test_reconfigure_existing_explicit_override_wins_and_is_preserved():
    flow, saved = _reconfigure_flow(
        {
            CONF_CHANNEL: 2,
            "name": "Old Name",
            CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_MAIN,
        },
        parent_options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB},
        title="Old Name",
    )
    res_form = await flow.async_step_reconfigure()
    defaults, _ = _schema_defaults_and_validators(res_form)
    assert defaults[CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_MAIN

    await flow.async_step_reconfigure(
        {
            "name": "Renamed",
            CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_MAIN,
        }
    )
    assert saved["data"][CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_MAIN


async def test_reconfigure_through_flow_manager_keeps_inheritance_when_parent_changes_while_form_is_open(
    hass, enable_custom_integrations
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"address": "10.0.0.1"},
        options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB},
        title="Recorder",
    )
    entry.add_to_hass(hass)
    subentry = ConfigSubentry(
        data={CONF_CHANNEL: 2, CONF_NAME: "Old Name"},
        subentry_type=CHANNEL_SUBENTRY,
        title="Old Name",
        unique_id="10.0.0.1_2",
    )
    hass.config_entries.async_add_subentry(entry, subentry)

    init_result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, CHANNEL_SUBENTRY),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry.subentry_id},
    )
    assert init_result["type"] == "form"
    defaults, _ = _schema_defaults_and_validators(init_result)
    assert defaults[CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_SUB

    # Parent setting changes while the channel form is open in the UI.
    hass.config_entries.async_update_entry(
        entry, options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_MAIN}
    )

    configure_result = await hass.config_entries.subentries.async_configure(
        init_result["flow_id"],
        user_input={
            CONF_NAME: "Renamed Channel",
            CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB,
        },
    )
    assert configure_result["type"] == "abort"
    assert configure_result["reason"] == "reconfigure_successful"

    updated_subentry = entry.subentries[subentry.subentry_id]
    assert updated_subentry.title == "Renamed Channel"
    assert CONF_BACKCHANNEL_STREAM not in updated_subentry.data
    coord = _Coordinator(channel_config=dict(updated_subentry.data), **entry.options)
    assert (
        coord.channel_option(CONF_BACKCHANNEL_STREAM, BACKCHANNEL_STREAM_ALL)
        == BACKCHANNEL_STREAM_MAIN
    )


async def test_reconfigure_through_flow_manager_stores_explicit_override_when_user_changes_selection(
    hass, enable_custom_integrations
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"address": "10.0.0.1"},
        options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_SUB},
        title="Recorder",
    )
    entry.add_to_hass(hass)
    subentry = ConfigSubentry(
        data={CONF_CHANNEL: 2, CONF_NAME: "Old Name"},
        subentry_type=CHANNEL_SUBENTRY,
        title="Old Name",
        unique_id="10.0.0.1_2",
    )
    hass.config_entries.async_add_subentry(entry, subentry)

    init_result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, CHANNEL_SUBENTRY),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry.subentry_id},
    )
    hass.config_entries.async_update_entry(
        entry, options={CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_MAIN}
    )

    configure_result = await hass.config_entries.subentries.async_configure(
        init_result["flow_id"],
        user_input={
            CONF_NAME: "Old Name",
            CONF_BACKCHANNEL_STREAM: BACKCHANNEL_STREAM_ALL,
        },
    )
    assert configure_result["type"] == "abort"
    assert configure_result["reason"] == "reconfigure_successful"

    updated_subentry = entry.subentries[subentry.subentry_id]
    assert updated_subentry.data[CONF_BACKCHANNEL_STREAM] == BACKCHANNEL_STREAM_ALL
    coord = _Coordinator(channel_config=dict(updated_subentry.data), **entry.options)
    assert (
        coord.channel_option(CONF_BACKCHANNEL_STREAM, BACKCHANNEL_STREAM_ALL)
        == BACKCHANNEL_STREAM_ALL
    )
