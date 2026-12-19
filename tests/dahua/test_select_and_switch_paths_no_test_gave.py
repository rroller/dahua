"""Select and switch paths no test ran: which entities setup creates, and what they do.

Measured as uncovered on main. Three kinds:

- setup branches that add an entity (profile management, illumination mode, the
  per-format audio source and audio enable controls, the noise filter, a relay
  that turned up after setup) and the rule that files a box's switch under the
  box;
- what an entity sends when it is used, and what it sends nothing for;
- the siren once the device has refused it, which must send nothing at all.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.dahua import refusals
from custom_components.dahua import switch as switch_module
from custom_components.dahua.audio import audio_config_key
from custom_components.dahua.entity import DahuaHostEntity
from custom_components.dahua.profile import PROFILE_MANAGEMENT_OPTIONS
from custom_components.dahua.select import (
    DahuaDoorbellChimeSelect,
    DahuaEncodeAudioSourceSelect,
    DahuaExposureModeSelect,
    DahuaLightingSchemeSelect,
    DahuaProfileManagementSelect,
)
from custom_components.dahua.switch import (
    DahuaAlarmOutputSwitch,
    DahuaAudioNoiseFilterSwitch,
    DahuaEncodeAudioSwitch,
    DahuaIVSRuleSwitch,
    DahuaMonitorSilenceSwitch,
    DahuaNamedAlarmOutputSwitch,
    DahuaSirenBinarySwitch,
)
from tests.dahua.test_select_entities import _SetupCoordinator
from tests.dahua.test_select_entities import _added_for as _selects_for
from tests.dahua.test_switch import _Coordinator as _SwitchCoordinator
from tests.dahua.test_switch import _added_for as _switches_for

EN = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "custom_components"
        / "dahua"
        / "translations"
        / "en.json"
    ).read_text(encoding="utf-8")
)


def _source_key(channel, half, index):
    return f"table.Encode[{channel}].{half}[{index}].Audio.AudioSource"


def _enable_key(channel, half, index):
    return f"table.Encode[{channel}].{half}[{index}].AudioEnable"


# --- what select setup creates ----------------------------------------------------


async def test_profile_management_gets_its_select_only_where_supported():
    without = await _selects_for(_SetupCoordinator())
    with_it = await _selects_for(_SetupCoordinator(profile_management_supported=True))

    assert not [e for e in without if isinstance(e, DahuaProfileManagementSelect)]
    assert len([e for e in with_it if isinstance(e, DahuaProfileManagementSelect)]) == 1


class _SchemesCoordinator(_SetupCoordinator):
    def supports_lighting_schemes(self):
        return True

    def get_lighting_schemes(self):
        return ["WhiteMode", "AIMode"]


async def test_a_camera_that_named_its_lighting_schemes_gets_the_select():
    added = await _selects_for(_SchemesCoordinator())

    selects = [e for e in added if isinstance(e, DahuaLightingSchemeSelect)]
    assert len(selects) == 1
    assert len(selects[0].options) == 2


async def test_an_audio_source_select_per_format_of_this_channel_only():
    coordinator = _SetupCoordinator()
    coordinator._encode_audio_keys = [
        _source_key(0, "MainFormat", 0),
        _source_key(0, "ExtraFormat", 1),
        _source_key(1, "MainFormat", 0),
        _enable_key(0, "MainFormat", 0),
        "table.Encode[0].MainFormat[0].Audio.AudioSource.Extra",
        "table.Encode[x].MainFormat[0].Audio.AudioSource",
    ]

    added = await _selects_for(coordinator)

    selects = [e for e in added if isinstance(e, DahuaEncodeAudioSourceSelect)]
    assert [(s._format_type, s._format_index, s._key) for s in selects] == [
        ("MainFormat", 0, _source_key(0, "MainFormat", 0)),
        ("ExtraFormat", 1, _source_key(0, "ExtraFormat", 1)),
    ]


# --- what switch setup creates ------------------------------------------------------


async def test_an_audio_switch_per_format_of_this_channel_only():
    coordinator = _SwitchCoordinator(channel=4)
    coordinator._encode_audio_keys = [
        _enable_key(4, "MainFormat", 0),
        _enable_key(4, "ExtraFormat", 2),
        _enable_key(3, "MainFormat", 0),
        _source_key(4, "MainFormat", 0),
        "table.Encode[4].MainFormat[0].AudioEnable2",
    ]

    added = await _switches_for(coordinator)

    switches = [e for e in added if isinstance(e, DahuaEncodeAudioSwitch)]
    assert [(s._format_type, s._format_index, s._key) for s in switches] == [
        ("MainFormat", 0, _enable_key(4, "MainFormat", 0)),
        ("ExtraFormat", 2, _enable_key(4, "ExtraFormat", 2)),
    ]


async def test_the_noise_filter_switch_needs_the_noise_filter():
    without = await _switches_for(_SwitchCoordinator())

    coordinator = _SwitchCoordinator()
    coordinator.supports_audio_in_denoise = lambda: True
    coordinator.audio_control_owner = lambda name: 1 if name == "noise_filter" else None
    with_it = await _switches_for(coordinator)

    assert not [e for e in without if isinstance(e, DahuaAudioNoiseFilterSwitch)]
    assert [
        e._owner for e in with_it if isinstance(e, DahuaAudioNoiseFilterSwitch)
    ] == [1]


async def test_a_relay_that_turns_up_after_setup_still_gets_its_switch():
    """Setup picks the channel that carries the relays from what each channel
    says then. One that said no at that moment and yes when its entities are
    built (a read that answered late) is taken as the carrier."""
    coordinator = _SwitchCoordinator()
    coordinator.supports_smart_motion_detection = lambda: False
    answers = iter([False])
    coordinator.supports_alarm_output = lambda: next(answers, True)

    assert "alarm_output" in await _switches_for(coordinator)


class _HostSwitch(DahuaHostEntity):
    def __init__(self):
        pass


class _ChannelSwitch:
    pass


@pytest.mark.parametrize(
    "entity, separate, filed",
    [
        (_HostSwitch(), True, None),
        (_HostSwitch(), False, "channel-subentry"),
        (_ChannelSwitch(), True, "channel-subentry"),
        (_ChannelSwitch(), False, "channel-subentry"),
    ],
)
def test_only_a_box_switch_on_a_box_with_its_own_device_leaves_the_channel(
    entity, separate, filed
):
    coordinator = SimpleNamespace(
        subentry_id="channel-subentry", uses_separate_host_device=lambda: separate
    )

    assert switch_module._filed_under(entity, coordinator) == filed


# --- entity doubles ---------------------------------------------------------------


class _Client:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __getattr__(self, name):
        if not name.startswith("async_"):
            raise AttributeError(name)

        async def call(*args):
            self.calls.append((name,) + args)
            if self.error is not None:
                raise self.error

        return call


class _EntityCoordinator:
    def __init__(self, data=None, channel=2, error=None):
        self.data = data or {}
        self.client = _Client(error)
        self.refreshed = 0
        self.last_update_success = True
        self._channel = channel

    def get_channel(self):
        return self._channel

    def get_address(self):
        return "10.0.0.5"

    def get_device_name(self):
        return "Porch"

    async def async_refresh(self):
        self.refreshed += 1


def _entity(cls, coordinator, **attributes):
    entity = object.__new__(cls)
    entity._coordinator = entity.coordinator = coordinator
    for name, value in attributes.items():
        setattr(entity, name, value)
    return entity


# --- the audio source select --------------------------------------------------------


def _source_select(coordinator):
    return _entity(
        DahuaEncodeAudioSourceSelect,
        coordinator,
        _format_type="ExtraFormat",
        _format_index=1,
        _key=_source_key(2, "ExtraFormat", 1),
    )


@pytest.mark.parametrize(
    "value, shown",
    [("Coaxial", "Coaxial"), ("BNC", "BNC"), ("Mic", None), (None, None)],
)
def test_the_audio_source_shows_only_a_source_it_offers(value, shown):
    data = {} if value is None else {_source_key(2, "ExtraFormat", 1): value}

    assert _source_select(_EntityCoordinator(data)).current_option == shown


async def test_choosing_a_source_writes_that_format_and_refreshes():
    coordinator = _EntityCoordinator()

    await _source_select(coordinator).async_select_option("BNC")

    assert coordinator.client.calls == [
        (
            "async_set_encode_audio_value",
            2,
            "ExtraFormat",
            1,
            "Audio.AudioSource",
            "BNC",
        )
    ]
    assert coordinator.refreshed == 1


async def test_a_source_it_does_not_offer_is_refused_and_nothing_is_sent():
    coordinator = _EntityCoordinator()

    with pytest.raises(ValueError, match="Unsupported audio source"):
        await _source_select(coordinator).async_select_option("Mic")

    assert coordinator.client.calls == []
    assert coordinator.refreshed == 0


# --- profile management ------------------------------------------------------------


class _ProfileCoordinator(_EntityCoordinator):
    def __init__(self, mode=None, error=None):
        super().__init__()
        self.mode = mode
        self.error = error
        self.written = []

    def get_profile_management_mode(self):
        return self.mode

    async def async_set_profile_management_mode(self, option):
        self.written.append(option)
        if self.error is not None:
            raise self.error


@pytest.mark.parametrize("mode", PROFILE_MANAGEMENT_OPTIONS)
def test_the_profile_select_shows_a_mode_it_knows(mode):
    select = _entity(DahuaProfileManagementSelect, _ProfileCoordinator(mode))
    assert select.current_option == mode


@pytest.mark.parametrize("mode", [None, "", "custom", "Normal"])
def test_the_profile_select_shows_nothing_for_a_mode_it_does_not_know(mode):
    select = _entity(DahuaProfileManagementSelect, _ProfileCoordinator(mode))
    assert select.current_option is None


async def test_an_unknown_profile_option_writes_nothing():
    coordinator = _ProfileCoordinator()

    await _entity(DahuaProfileManagementSelect, coordinator).async_select_option(
        "custom"
    )

    assert coordinator.written == []
    assert coordinator.refreshed == 0


async def test_a_profile_option_is_written_and_then_read_back():
    coordinator = _ProfileCoordinator()
    option = PROFILE_MANAGEMENT_OPTIONS[0]

    await _entity(DahuaProfileManagementSelect, coordinator).async_select_option(option)

    assert coordinator.written == [option]
    assert coordinator.refreshed == 1


@pytest.mark.parametrize(
    "error",
    [ConnectionError("no table"), RuntimeError("did not apply"), ValueError("bad")],
)
async def test_a_failed_profile_write_is_reported_and_not_refreshed(error):
    coordinator = _ProfileCoordinator(error=error)
    option = PROFILE_MANAGEMENT_OPTIONS[0]

    with pytest.raises(HomeAssistantError) as raised:
        await _entity(DahuaProfileManagementSelect, coordinator).async_select_option(
            option
        )

    assert raised.value.translation_key == "profile_management_write_failed"
    assert raised.value.translation_key in EN["exceptions"]
    assert raised.value.translation_placeholders == {"reason": str(error)}
    assert raised.value.__cause__ is error
    assert coordinator.refreshed == 0


# --- doorbell chime and exposure mode ------------------------------------------------


async def test_a_chime_option_it_cannot_write_sends_nothing():
    coordinator = _EntityCoordinator()

    await _entity(DahuaDoorbellChimeSelect, coordinator).async_select_option("Loud")

    assert coordinator.client.calls == []
    assert coordinator.refreshed == 0


class _ExposureCoordinator(_EntityCoordinator):
    def __init__(self, supported, current, options=("Auto", "Manual")):
        super().__init__()
        self._supported = supported
        self._current = current
        self._options = options

    def supports_exposure_mode(self):
        return self._supported

    def get_exposure_mode_option(self):
        return self._current

    def get_exposure_mode_options(self):
        return self._options


@pytest.mark.parametrize(
    "supported, current, available",
    [
        (True, "Auto", True),
        (True, "Manual", True),
        (True, None, False),
        (True, "Shutter", False),
        (False, "Auto", False),
    ],
)
def test_exposure_mode_is_available_only_with_a_current_mode_it_offers(
    supported, current, available
):
    select = _entity(DahuaExposureModeSelect, _ExposureCoordinator(supported, current))
    assert select.available is available


# --- switches ---------------------------------------------------------------------


def _noise(data, owner=1):
    return _entity(DahuaAudioNoiseFilterSwitch, _EntityCoordinator(data), _owner=owner)


@pytest.mark.parametrize(
    "value, is_on, available",
    [("true", True, True), ("false", False, True), ("maybe", None, False)],
)
def test_the_noise_filter_reads_its_own_row(value, is_on, available):
    switch = _noise({audio_config_key("noise_filter", 1): value})

    assert switch.is_on is is_on
    assert switch.available is available


def test_the_noise_filter_is_unavailable_without_a_row_or_an_owner():
    assert _noise({}).available is False
    assert _noise(
        {audio_config_key("noise_filter", 1): "true"}, owner=None
    ).available is (False)


@pytest.mark.parametrize("on", [True, False])
async def test_the_noise_filter_writes_its_own_row(on):
    switch = _noise({}, owner=3)

    await (switch.async_turn_on() if on else switch.async_turn_off())

    assert switch._coordinator.client.calls == [
        ("async_set_audio_config", "noise_filter", 3, on)
    ]
    assert switch._coordinator.refreshed == 1


@pytest.mark.parametrize("on", [True, False])
async def test_an_audio_switch_writes_its_own_format(on):
    coordinator = _EntityCoordinator(channel=5)
    switch = _entity(
        DahuaEncodeAudioSwitch, coordinator, _format_type="MainFormat", _format_index=2
    )

    await (switch.async_turn_on() if on else switch.async_turn_off())

    assert coordinator.client.calls == [
        ("async_set_encode_audio_value", 5, "MainFormat", 2, "AudioEnable", on)
    ]
    assert coordinator.refreshed == 1


class _MonitorCoordinator(_EntityCoordinator):
    def __init__(self, flag):
        super().__init__()
        self.flag = flag

    def get_vth_phone_flag(self, field):
        return self.flag


@pytest.mark.parametrize(
    "flag, available", [(True, True), (False, True), (None, False)]
)
def test_the_monitor_silence_is_available_only_once_the_poll_has_the_flag(
    flag, available
):
    switch = _entity(DahuaMonitorSilenceSwitch, _MonitorCoordinator(flag))

    assert switch.available is available
    assert switch.is_on is flag


@pytest.mark.parametrize("on", [True, False])
async def test_the_monitor_silence_writes_its_one_field(on):
    coordinator = _MonitorCoordinator(None)
    switch = _entity(DahuaMonitorSilenceSwitch, coordinator)

    await (switch.async_turn_on() if on else switch.async_turn_off())

    assert coordinator.client.calls == [
        ("async_set_video_talk_phone_field", switch_module.VTH_SILENCE_FIELD, on)
    ]
    assert coordinator.refreshed == 1


def test_a_relay_names_both_its_index_and_its_number():
    switch = _entity(DahuaAlarmOutputSwitch, _EntityCoordinator(), _output=3)

    attributes = switch.extra_state_attributes

    assert attributes["alarm_output_index"] == 3
    assert attributes["alarm_output_number"] == 4


def test_one_relay_of_several_is_named_by_the_device(monkeypatch):
    monkeypatch.setattr(
        DahuaAlarmOutputSwitch,
        "__init__",
        lambda self, coordinator, entry, output: setattr(self, "_output", output),
    )
    coordinator = SimpleNamespace(
        get_alarm_output_name=lambda output: {2: "Gate"}.get(output, "?")
    )

    switch = DahuaNamedAlarmOutputSwitch(coordinator, None, 2)

    assert switch._attr_name == "Gate"
    assert switch._attr_translation_key is None


def test_an_ivs_rule_switch_is_named_by_the_rule():
    switch = _entity(DahuaIVSRuleSwitch, _EntityCoordinator(), _rule_name="Gate line")
    assert switch.name == "Gate line"


# --- a siren the device has refused --------------------------------------------------


@pytest.fixture
def _refused_siren():
    coordinator = _EntityCoordinator()
    refusals.recall(coordinator, switch_module.SIREN_CONTROL)
    yield coordinator
    refusals.forget()


@pytest.mark.parametrize("on", [True, False])
async def test_a_refused_siren_sends_nothing_and_says_why(_refused_siren, on):
    switch = _entity(DahuaSirenBinarySwitch, _refused_siren)

    with pytest.raises(HomeAssistantError) as raised:
        await (switch.async_turn_on() if on else switch.async_turn_off())

    assert raised.value.translation_key == "siren_already_refused"
    assert raised.value.translation_key in EN["exceptions"]
    assert raised.value.translation_placeholders == {"device": "Porch"}
    assert _refused_siren.client.calls == []
    assert _refused_siren.refreshed == 0


def test_a_refused_siren_is_unavailable(_refused_siren):
    assert _entity(DahuaSirenBinarySwitch, _refused_siren).available is False


async def test_a_siren_refused_on_another_channel_is_still_asked():
    refused = _EntityCoordinator(channel=1)
    refusals.recall(refused, switch_module.SIREN_CONTROL)
    try:
        coordinator = _EntityCoordinator(channel=2)
        coordinator.uses_recorder_deterrence = lambda: False
        coordinator.uses_rpc2_deterrence = lambda kind: False
        switch = _entity(DahuaSirenBinarySwitch, coordinator)

        await switch.async_turn_on()

        assert coordinator.client.calls == [
            ("async_set_coaxial_control_state", 2, switch_module.SIREN_TYPE, True)
        ]
    finally:
        refusals.forget()
