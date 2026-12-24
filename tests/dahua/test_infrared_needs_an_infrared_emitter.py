"""An Infrared light on a camera that has no infrared emitter.

The infrared half of #1094. rroller's IPC-Color4K-X is a full-colour camera
with one white emitter and no infrared at all, matches none of the model
strings `supports_infrared_light` excludes, and so got an Infrared light and an
Infrared Mode select that drive nothing. Its own Lighting_V2 table says so, on
two firmwares (2.840.0000000.28.R and 35.R):

    light[0]  LightType=WhiteLight   7 fields  banks=['NearLight', 'FarLight']

and `devVideoInput.getCapsEx` agrees: `LightTypeComplex: ["WhiteLight"]`.

A row is believed only when it is a physical emitter type and carries a
brightness bank: measured on a DHI-NVR5464-16P-EI, that agreed with
`LightTypeComplex` on all 36 InfraredLight and WhiteLight rows, while a bare
`LightType` names stubs for emitters that are not fitted.
"""

from datetime import timedelta
import logging
from types import SimpleNamespace

from aiohttp import ClientResponseError
import pytest

from homeassistant.components.light import ColorMode
from homeassistant.exceptions import HomeAssistantError

from custom_components.dahua import (
    DahuaDataUpdateCoordinator,
    refusals,
    select as select_module,
)
from custom_components.dahua.camera import DahuaCamera
from custom_components.dahua.client import DahuaClient, DahuaWriteDeclined
from custom_components.dahua.const import CONF_AUTO_DETECT_CHANNEL
from custom_components.dahua.coordinator import infrared_v2_row
from custom_components.dahua.infrared import infrared_transports
from custom_components.dahua.light import DahuaInfraredLight
from custom_components.dahua.select import DahuaInfraredModeSelect


def _coordinator(data, model="IPC-Color4K-X", channel=0):
    c = object.__new__(DahuaDataUpdateCoordinator)
    c.data = data
    c._channel = channel
    c.model = model
    c._supports_lighting = True
    c.is_indoor_monitor_without_video = lambda: False
    return c


def _row(data, index, light, banks=("NearLight", "FarLight"), channel=0, profile=0):
    prefix = "table.Lighting_V2[{0}][{1}][{2}]".format(channel, profile, index)
    data["{0}.LightType".format(prefix)] = light
    data["{0}.Mode".format(prefix)] = "Auto"
    for bank in banks:
        data["{0}.{1}[0].Light".format(prefix, bank)] = "50"
    return data


# --- the #1094 camera -------------------------------------------------------


def test_a_camera_that_lists_only_a_white_emitter_has_no_infrared():
    """rroller's IPC-Color4K-X, the row exactly as it reports it."""
    coordinator = _coordinator(_row({}, 0, "WhiteLight"))

    assert coordinator.supports_infrared_light() is False


def test_a_white_emitter_beside_a_smart_dual_light_composite_still_has_none():
    """AIMixLight is the composite of the other two, not an emitter."""
    data = _row({}, 0, "WhiteLight")
    _row(data, 1, "AIMixLight", banks=())

    assert _coordinator(data).supports_infrared_light() is False


# --- what must keep its infrared --------------------------------------------


def test_a_camera_that_lists_a_banked_infrared_emitter_keeps_it():
    assert (
        _coordinator(
            _row({}, 0, "InfraredLight", banks=("MiddleLight",))
        ).supports_infrared_light()
        is True
    )


def test_a_dual_light_camera_keeps_it():
    data = _row({}, 0, "InfraredLight", banks=("FarLight", "NearLight"))
    _row(data, 1, "WhiteLight")
    _row(data, 2, "AIMixLight", banks=())

    assert _coordinator(data).supports_infrared_light() is True


def test_a_camera_that_names_no_lights_keeps_the_old_answer():
    """Older firmware names no LightType. Silence is not absence."""
    data = {"table.Lighting_V2[0][0][0].Mode": "Auto"}

    assert _coordinator(data).supports_infrared_light() is True


def test_no_lighting_v2_at_all_keeps_the_old_answer():
    assert _coordinator({}).supports_infrared_light() is True
    assert _coordinator(None).supports_infrared_light() is True


def test_a_stub_white_row_is_not_evidence_that_infrared_is_absent():
    """The NVR's channel 1: a bankless WhiteLight row for an emitter that is
    not fitted. A table naming only stubs has not listed its emitters."""
    data = _row({}, 0, "WhiteLight", banks=())

    assert _coordinator(data).supports_infrared_light() is True


def test_only_a_composite_row_is_not_evidence_either():
    data = _row({}, 0, "AIMixLight", banks=())

    assert _coordinator(data).supports_infrared_light() is True


def test_another_channels_rows_do_not_decide_this_one():
    """Lighting_V2 is indexed by channel, and a recorder answers for all of
    them in one table."""
    data = _row({}, 0, "WhiteLight", channel=3)

    assert _coordinator(data, channel=0).supports_infrared_light() is True
    assert _coordinator(data, channel=3).supports_infrared_light() is False


# --- a profile lists the lights it uses, the channel has them all -------------


def test_infrared_in_another_profile_of_the_channel_keeps_it():
    """rroller's case on #1240: white at [0][0][0], infrared at [0][1][0].
    `infrared_v2_row` reads the Night row, so the controls must stay."""
    data = _row({}, 0, "WhiteLight", profile=0)
    _row(data, 0, "InfraredLight", banks=("MiddleLight",), profile=1)

    coordinator = _coordinator(data)

    assert infrared_v2_row(data, 0, "1") == ("1", 0, "MiddleLight")
    assert coordinator.supports_infrared_light() is True


def test_infrared_in_a_high_profile_and_index_keeps_it():
    """The recorder here serves profiles 0 through 8; nothing is assumed
    about how many there are or which slot a light takes."""
    data = _row({}, 0, "WhiteLight", profile=0)
    _row(data, 3, "InfraredLight", profile=8)

    assert _coordinator(data).supports_infrared_light() is True


def test_white_in_every_profile_and_infrared_in_none_has_none():
    """The #1094 camera again, with its one row repeated per profile."""
    data = {}
    for profile in range(3):
        _row(data, 0, "WhiteLight", profile=profile)

    assert _coordinator(data).supports_infrared_light() is False


def test_a_white_emitter_found_only_in_a_later_profile_still_counts():
    """Evidence of what is fitted is taken from every profile too."""
    data = {"table.Lighting_V2[0][0][0].Mode": "Auto"}
    _row(data, 0, "WhiteLight", profile=2)

    assert _coordinator(data).supports_infrared_light() is False


def test_a_stub_infrared_row_in_another_profile_is_not_an_emitter():
    """Bankless, like the recorder's stub rows: it names a light that is
    not fitted, in whichever profile it sits."""
    data = _row({}, 0, "WhiteLight", profile=0)
    _row(data, 0, "InfraredLight", banks=(), profile=1)

    assert _coordinator(data).supports_infrared_light() is False


def test_another_channels_other_profile_does_not_decide_this_one():
    """The unrelated-channel control, with differing profiles: channel 1's
    Night infrared is not channel 0's, and channel 10 is not channel 1."""
    data = _row({}, 0, "WhiteLight", channel=0, profile=0)
    _row(data, 0, "WhiteLight", channel=1, profile=0)
    _row(data, 0, "InfraredLight", channel=1, profile=1)
    _row(data, 0, "InfraredLight", channel=10, profile=1)

    assert _coordinator(data, channel=0).supports_infrared_light() is False
    assert _coordinator(data, channel=1).supports_infrared_light() is True


def test_channel_ten_is_not_channel_one():
    """The keys share a prefix as text, so the channel is matched whole."""
    data = _row({}, 0, "WhiteLight", channel=1, profile=0)
    _row(data, 0, "InfraredLight", channel=10, profile=1)
    _row(data, 0, "InfraredLight", channel=11, profile=0)

    assert _coordinator(data, channel=1).supports_infrared_light() is False


# The model list still applies when no banked emitters are declared.


def test_excluded_models_without_declared_emitters_stay_excluded():
    """Older full-colour -AS-PV / -AS-NI / LED-S2 models without LightType
    (or with no banked emitters at all) still stay excluded by model name."""
    for model in (
        "IPC-HDW3849HP-AS-PV",
        "DH-IPC-HDW3849H-AS-NI",
        "IPC-HFW2439SP-SA-LED-S2",
    ):
        assert _coordinator({}, model=model).supports_infrared_light() is False
        assert _coordinator(None, model=model).supports_infrared_light() is False
        assert (
            _coordinator(
                {"table.Lighting_V2[0][0][0].Mode": "Auto"}, model=model
            ).supports_infrared_light()
            is False
        )
        assert (
            _coordinator(
                _row({}, 0, "InfraredLight", banks=()), model=model
            ).supports_infrared_light()
            is False
        )
        assert (
            _coordinator(
                _row({}, 0, "AIMixLight", banks=()), model=model
            ).supports_infrared_light()
            is False
        )
        assert (
            _coordinator(
                _row({}, 0, "WhiteLight"), model=model
            ).supports_infrared_light()
            is False
        )


def test_smart_dual_light_as_pv_cameras_with_declared_infrared_keep_it():
    """Measured on DH-IPC-HDW3549H-AS-PV and DH-IPC-HFW3549T1-AS-PV (fw 3.140):
    Lighting_V2 declares banked InfraredLight + WhiteLight + AIMixLight."""
    for model in ("DH-IPC-HDW3549H-AS-PV", "DH-IPC-HFW3549T1-AS-PV"):
        data = _row({}, 0, "InfraredLight", banks=("MiddleLight",))
        _row(data, 1, "WhiteLight", banks=("NearLight",))
        _row(data, 2, "AIMixLight", banks=())

        assert _coordinator(data, model=model).supports_infrared_light() is True


def test_excluded_models_with_banked_infrared_in_any_profile_keep_it():
    """-AS-NI and LED-S2 models declaring banked InfraredLight in profile 1
    also keep infrared controls."""
    for model in ("DH-IPC-HDW3849H-AS-NI", "IPC-HFW2439SP-SA-LED-S2"):
        data = _row({}, 0, "WhiteLight", profile=0)
        _row(data, 0, "InfraredLight", banks=("MiddleLight",), profile=1)

        assert _coordinator(data, model=model).supports_infrared_light() is True


def test_excluded_model_does_not_inherit_infrared_from_another_channel():
    """Channel 1 or 10 having banked InfraredLight must not leak to channel 0 or 1."""
    data = _row({}, 0, "WhiteLight", channel=0, profile=0)
    _row(data, 0, "InfraredLight", channel=1, profile=0)
    _row(data, 0, "InfraredLight", channel=10, profile=0)

    assert (
        _coordinator(
            data, model="IPC-HDW3849HP-AS-PV", channel=0
        ).supports_infrared_light()
        is False
    )
    assert (
        _coordinator(
            data, model="IPC-HDW3849HP-AS-PV", channel=1
        ).supports_infrared_light()
        is True
    )

    data_ten_only = _row({}, 0, "WhiteLight", channel=1, profile=0)
    _row(data_ten_only, 0, "InfraredLight", channel=10, profile=0)
    assert (
        _coordinator(
            data_ten_only, model="IPC-HDW3849HP-AS-PV", channel=1
        ).supports_infrared_light()
        is False
    )


def test_lighting_disabled_or_vth_without_video_overrides_declared_infrared():
    data = _row({}, 0, "InfraredLight", banks=("MiddleLight",))
    no_lighting = _coordinator(data, model="DH-IPC-HDW3549H-AS-PV")
    no_lighting._supports_lighting = False
    assert no_lighting.supports_infrared_light() is False

    vth = _coordinator(data, model="VTH5221D")
    vth.is_indoor_monitor_without_video = lambda: True
    assert vth.supports_infrared_light() is False


class _FakeDeviceClient:
    """Simulated camera client for end-to-end coordinator and entity tests."""

    use_rpc2 = False
    device_key = "10.0.0.5:80"

    def __init__(
        self,
        model,
        *,
        lighting_v1=None,
        lighting_v2=None,
        video_in_mode=None,
    ):
        self.model = model
        self.lighting_v1 = dict(lighting_v1 or {})
        self.lighting_v2 = dict(lighting_v2 or {})
        self.video_in_mode = dict(video_in_mode or {})
        self.lighting_v1_reads = []
        self.lighting_v2_reads = 0
        self.video_in_mode_reads = 0
        self.v1_writes = []
        self.v2_writes = []
        self._shaped = {
            "get_max_extra_streams": 1,
            "async_get_machine_name": {"table.General.MachineName": "Driveway"},
            "async_get_system_info": {
                "serialNumber": "SERIAL1",
                "deviceType": model,
            },
            "get_software_version": {"version": "3.140.0000000.39.R"},
            "async_get_device_class": "IPC",
            "async_get_ptz_presets": "",
        }

    def to_stream_name(self, stream_index: int) -> str:
        return "Main" if stream_index == 0 else f"Sub_{stream_index}"

    def get_rtsp_stream_url(self, channel_number: int, stream_index: int) -> str:
        return f"rtsp://10.0.0.5:554/cam/realmonitor?channel={channel_number}&subtype={stream_index}"

    async def async_get_config_lighting(self, channel: int, profile_mode) -> dict:
        profile = str(profile_mode)
        self.lighting_v1_reads.append((channel, profile))
        prefix = f"table.Lighting[{channel}][{profile}]."
        return {k: v for k, v in self.lighting_v1.items() if k.startswith(prefix)}

    async def async_get_lighting_v2(self) -> dict:
        self.lighting_v2_reads += 1
        return dict(self.lighting_v2)

    async def async_get_video_in_mode(self) -> dict:
        self.video_in_mode_reads += 1
        return dict(self.video_in_mode)

    async def async_set_lighting_v1_mode(
        self, channel, mode, brightness, profile_mode="0", bank="MiddleLight"
    ):
        self.v1_writes.append((channel, mode, brightness, str(profile_mode), bank))
        prefix = f"table.Lighting[{channel}][{profile_mode}]."
        self.lighting_v1[f"{prefix}Mode"] = mode
        if bank is not None:
            self.lighting_v1[f"{prefix}{bank}[0].Light"] = str(brightness)

    async def async_set_lighting_v2_mode(
        self,
        channel,
        mode,
        brightness,
        profile_mode="0",
        light_index=0,
        bank="MiddleLight",
    ):
        self.v2_writes.append(
            (channel, mode, brightness, str(profile_mode), light_index, bank)
        )
        prefix = f"table.Lighting_V2[{channel}][{profile_mode}][{light_index}]."
        if f"{prefix}{bank}[0].Light" not in self.lighting_v2:
            # What a device answers a write naming a field the row does not have.
            raise DahuaWriteDeclined("10.0.0.5 declined the write: Error")
        self.lighting_v2[f"{prefix}Mode"] = mode
        if bank is not None:
            self.lighting_v2[f"{prefix}{bank}[0].Light"] = str(brightness)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        assert hasattr(DahuaClient, name), (
            "coordinator called client.%s, which DahuaClient does not have" % name
        )

        async def call(*args, **kwargs):
            return self._shaped.get(name, {})

        return call


def _real_coordinator(hass, client, *, channel=0, options=None):
    """Build a real coordinator ready to run _async_update_data from cold start."""
    entry_options = {CONF_AUTO_DETECT_CHANNEL: False}
    if options:
        entry_options.update(options)

    c = object.__new__(DahuaDataUpdateCoordinator)
    c.hass = hass
    c.client = client
    c.config_entry = SimpleNamespace(
        entry_id="e1",
        data={},
        options=entry_options,
        async_on_unload=lambda unsub: None,
    )
    c._channel_config = {}
    c.subentry_id = None
    c.initialized = False
    c._address = "10.0.0.5"
    c._name = None
    c._channel = channel
    c._channel_number = channel + 1
    c._serial_number = "SERIAL1"
    c._firmware_version = ""
    c._device_class = ""
    c._device_class_unanswered = False
    c._channel_model = None
    c._channel_protocol = None
    c._max_streams = 1
    c._alarm_output_slots = 0
    c._ivs_rules = []
    c._profile_mode = "0"
    c._profile_switches_by_itself = False
    c._lighting_v2_profiles = frozenset()
    c._lighting_v2_declared_infrared = None
    c._lighting_v2_samples = 0
    c._lighting_scheme_carried = False
    c._preset_position = "0"
    c._camera_reboot_generation = 0
    c._storage_disks = []
    c._storage_last_refresh = 0.0
    c._probe_refusals = {}
    c._siren_detection_sources = []
    c._security_light_detection_sources = []
    c._siren_detection_failures = []
    c._security_light_detection_failures = []
    c._manual_siren = False
    c._manual_security_light = False
    c._nvr_active_deterrence = False
    c._supports_coaxial_control = None
    c._supports_rpc2_siren = False
    c._supports_rpc2_security_light = False
    c._supports_lighting = False
    c._supports_lighting_v2 = False
    c._supports_lighting_scheme_illuminator = False
    c._supports_channel_scoped_illuminator = False
    c._supports_profile_mode = False
    c._supports_profile_management = False
    c._profile_management_mode = None
    c._profile_schedule_times = None
    c._supports_day_night_color = False
    c._reads_video_in_day_night = False
    c._supports_exposure_anti_flicker = False
    c._supports_exposure_mode = False
    c._supports_exposure_compensation = False
    c._supports_ptz_position = False
    c._supports_smart_motion_detection = False
    c._supports_disarming_linkage = False
    c._supports_event_notifications = False
    c._supports_cloud_connection = False
    c._supports_doorbell_chime = False
    c._supports_audio_output = False
    c._supports_intelli_tour = False
    c._supports_cloud_upgrade = False
    c._supports_privacy_mode = False
    c._supports_floodlightmode = False
    c._supports_channel_title = False
    c._supports_system_load = False
    c._video_color_fields = frozenset()
    c._video_image_control_fields = frozenset()
    c._image_option_fields = frozenset()
    c._video_widget_fields = frozenset()
    c._lighting_schemes = None
    c._encode_audio_keys = ()
    c._encode_audio_last_values = {}
    c._stream_codecs = {}
    c.last_update_success = True
    c.data = None
    c.machine_name = ""
    c.model = ""
    c.update_interval = timedelta(seconds=30)
    c._back_off_poll_interval = lambda n: None
    c._restore_poll_interval = lambda: None

    async def _nothing(*a, **k):
        return None

    c.async_start_event_listener = _nothing
    c.async_start_vto_event_listener = _nothing
    c._async_check_video_motion_is_pushed = _nothing

    async def _refresh():
        c.data = await c._async_update_data()
        c.last_update_success = True

    c.async_refresh = _refresh
    c.config_entry.runtime_data = {channel: c}
    return c


def _v1_lighting_row(channel=0, profile=0, mode="Auto", bank="MiddleLight", level="50"):
    base = f"table.Lighting[{channel}][{profile}]."
    data = {f"{base}Mode": mode}
    if bank is not None:
        data[f"{base}{bank}[0].Light"] = level
    return data


def _profile_one_infrared_client(model="DH-IPC-HDW3849H-AS-NI", *, video_in_mode=None):
    lighting_v1 = _v1_lighting_row(channel=0, profile=0, mode="Manual", level="100")
    lighting_v2 = _row({}, 0, "WhiteLight", banks=("NearLight",), profile=0)
    _row(lighting_v2, 0, "InfraredLight", banks=("MiddleLight",), profile=1)
    return _FakeDeviceClient(
        model,
        lighting_v1=lighting_v1,
        lighting_v2=lighting_v2,
        video_in_mode=video_in_mode or {"table.VideoInMode[0].Config[0]": "0"},
    )


def _entities(coordinator):
    entry = coordinator.config_entry
    light = DahuaInfraredLight(coordinator, entry)
    light.hass = coordinator.hass
    select = DahuaInfraredModeSelect(coordinator, entry)
    select.hass = coordinator.hass
    camera = DahuaCamera(coordinator, 0, entry)
    camera.hass = coordinator.hass
    return light, select, camera


# First-poll brightness slider and setup logging on declared -AS-PV models.


async def test_first_refresh_on_as_pv_with_declared_infrared_has_brightness_slider(
    hass, caplog
):
    """On poll 1 self.data holds no Lighting_V2 yet; v1 Lighting must still be
    read so get_infrared_bank() provides ColorMode.BRIGHTNESS immediately."""
    lighting_v1 = _v1_lighting_row(channel=0, profile=0, mode="Auto")
    lighting_v2 = _row({}, 0, "InfraredLight", banks=("MiddleLight",))
    _row(lighting_v2, 1, "WhiteLight", banks=("NearLight",))
    _row(lighting_v2, 2, "AIMixLight", banks=())
    client = _FakeDeviceClient(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=lighting_v1,
        lighting_v2=lighting_v2,
    )
    coordinator = _real_coordinator(hass, client)

    with caplog.at_level(logging.DEBUG, logger="custom_components.dahua.coordinator"):
        await coordinator.async_refresh()

    assert "Device supports infrared lighting=True" in caplog.text
    assert coordinator.supports_infrared_light() is True
    assert client.lighting_v1_reads == [(0, "0"), (0, "2"), (0, "0")]

    light, _select, _camera = _entities(coordinator)
    assert light.color_mode == ColorMode.BRIGHTNESS
    assert light.supported_color_modes == {ColorMode.BRIGHTNESS}
    assert light.available is True


async def test_excluded_white_only_model_stops_polling_v1_after_first_refresh(
    hass, caplog
):
    """An excluded model whose Lighting_V2 declares only WhiteLight logs
    False at setup and does not keep polling v1 Lighting."""
    client = _FakeDeviceClient(
        "IPC-HDW3849HP-AS-PV",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=_row({}, 0, "WhiteLight", banks=("NearLight",)),
    )
    coordinator = _real_coordinator(hass, client)

    with caplog.at_level(logging.DEBUG, logger="custom_components.dahua.coordinator"):
        await coordinator.async_refresh()

    assert "Device supports infrared lighting=False" in caplog.text
    assert coordinator.supports_infrared_light() is False
    reads_after_first = len(client.lighting_v1_reads)

    await coordinator.async_refresh()
    assert len(client.lighting_v1_reads) == reads_after_first


async def test_first_refresh_skips_v1_and_v2_poll_when_light_and_select_are_disabled(
    hass,
):
    """With both light and select disabled, setup probes run once and poll reads
    are skipped."""
    lighting_v2 = _row({}, 0, "InfraredLight", banks=("MiddleLight",))
    client = _FakeDeviceClient(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=lighting_v2,
    )
    coordinator = _real_coordinator(
        hass, client, options={"light": False, "select": False}
    )

    await coordinator.async_refresh()

    # Only the two setup probes (live profile + profile 2), no poll read.
    assert client.lighting_v1_reads == [(0, "0"), (0, "2")]
    # Only the setup probe, no poll read.
    assert client.lighting_v2_reads == 1


async def test_select_only_setup_exposes_and_drives_infrared_mode_select(hass):
    """With light=False and select=True, setup and subsequent polls keep
    Lighting_V2 populated so DahuaInfraredModeSelect is created and works."""
    lighting_v2 = _row({}, 0, "InfraredLight", banks=("MiddleLight",))
    _row(lighting_v2, 1, "WhiteLight", banks=("NearLight",))
    client = _FakeDeviceClient(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=lighting_v2,
    )
    coordinator = _real_coordinator(
        hass, client, options={"light": False, "select": True}
    )

    await coordinator.async_refresh()
    assert coordinator.supports_infrared_light() is True
    assert client.lighting_v2_reads >= 2

    unsubs = []
    coordinator.config_entry.async_on_unload = unsubs.append
    added = []
    try:
        await select_module.async_setup_entry(
            hass,
            coordinator.config_entry,
            lambda entities, **_kwargs: added.extend(entities),
        )
    finally:
        for unsub in unsubs:
            unsub()
    infrared_selects = [
        entity for entity in added if isinstance(entity, DahuaInfraredModeSelect)
    ]
    assert len(infrared_selects) == 1
    infrared_select = infrared_selects[0]
    infrared_select.hass = hass
    assert infrared_select.available is True
    assert infrared_select.current_option == "auto"

    await infrared_select.async_select_option("manual")
    assert client.lighting_v2["table.Lighting_V2[0][0][0].Mode"] == "Manual"
    assert infrared_select.current_option == "manual"


async def test_select_only_setup_recovers_from_an_empty_lighting_v2_answer(hass):
    """A 200 with no body must not end the reads the select depends on."""
    rows = _row({}, 0, "InfraredLight", banks=("MiddleLight",))
    client = _FakeDeviceClient(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=rows,
    )
    coordinator = _real_coordinator(
        hass, client, options={"light": False, "select": True}
    )
    await coordinator.async_refresh()
    _light, select, _camera = _entities(coordinator)
    assert select.available is True

    client.lighting_v2 = {}
    await coordinator.async_refresh()
    assert select.available is False

    client.lighting_v2 = dict(rows)
    reads = client.lighting_v2_reads
    await coordinator.async_refresh()

    assert client.lighting_v2_reads == reads + 1
    assert select.available is True
    assert select.current_option == "auto"


@pytest.mark.parametrize(
    "partial",
    [
        pytest.param(
            _row({}, 0, "WhiteLight", banks=("NearLight",), channel=1),
            id="only another channel",
        ),
        pytest.param(
            _row({}, 0, "InfraredLight", banks=("MiddleLight",), channel=1),
            id="only another channel's infrared",
        ),
        pytest.param(
            _row({}, 0, "InfraredLight", banks=()),
            id="this channel without its banks",
        ),
        pytest.param(
            _row({}, 1, "WhiteLight", banks=("NearLight",)),
            id="this channel without its infrared row",
        ),
    ],
)
async def test_select_only_setup_recovers_from_a_partial_lighting_v2_answer(
    hass, partial
):
    """The table is host-wide, so an answer with rows in it may still leave this
    channel's emitter out. That is not the emitter going away, and forgetting it
    ended the reads that would have found it again (review of #1291)."""
    rows = _row({}, 0, "InfraredLight", banks=("MiddleLight",))
    _row(rows, 1, "WhiteLight", banks=("NearLight",))
    client = _FakeDeviceClient(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=rows,
    )
    coordinator = _real_coordinator(
        hass, client, options={"light": False, "select": True}
    )
    await coordinator.async_refresh()
    _light, select, _camera = _entities(coordinator)
    assert select.available is True

    client.lighting_v2 = dict(partial)
    await coordinator.async_refresh()
    assert select.available is False
    with pytest.raises(HomeAssistantError) as caught:
        await select.async_select_option("manual")
    assert caught.value.translation_key == "infrared_not_in_active_profile"
    assert client.v1_writes == []
    assert client.v2_writes == []

    client.lighting_v2 = dict(rows)
    reads = client.lighting_v2_reads
    await coordinator.async_refresh()

    assert client.lighting_v2_reads == reads + 1
    assert select.available is True
    assert select.current_option == "auto"


async def test_another_channels_infrared_declares_nothing_for_this_one(hass):
    """Remembering an emitter must not start from a neighbour's row."""
    client = _FakeDeviceClient(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=_row({}, 0, "InfraredLight", banks=("MiddleLight",), channel=1),
    )
    coordinator = _real_coordinator(
        hass, client, options={"light": False, "select": True}
    )
    await coordinator.async_refresh()

    assert coordinator.supports_infrared_light() is False
    assert client.lighting_v2_reads == 1


async def test_white_only_profiles_do_not_start_a_video_in_mode_read(hass):
    """The live profile is asked for on infrared's account only.

    Reading it moves the profile the white light writes to, so a camera with
    several white-only profiles must be left as it was.
    """
    for emitter, reads in (("WhiteLight", False), ("InfraredLight", True)):
        lighting_v2 = _row({}, 0, "WhiteLight", banks=("NearLight",), profile=0)
        _row(lighting_v2, 0, emitter, banks=("MiddleLight",), profile=1)
        client = _FakeDeviceClient(
            "IPC-HFW2439SP-SA-LED-S2",
            lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
            lighting_v2=lighting_v2,
            video_in_mode={"table.VideoInMode[0].Config[0]": "1"},
        )
        coordinator = _real_coordinator(hass, client, options={"select": False})
        await coordinator.async_refresh()
        before = client.video_in_mode_reads

        await coordinator.async_refresh()

        assert (client.video_in_mode_reads > before) is reads, emitter
        assert coordinator.get_profile_mode() == ("1" if reads else "0"), emitter


# Profile-1 infrared layout: profile 0 has WhiteLight only, profile 1 has InfraredLight.


async def test_profile_one_infrared_is_unavailable_and_refuses_writes_when_profile_zero_is_active(
    hass,
):
    """When profile 0 has only WhiteLight and profile 1 has InfraredLight,
    selecting profile 0 must mark both controls unavailable and reject writes
    without falling through to the legacy v1 table."""
    client = _profile_one_infrared_client(
        video_in_mode={"table.VideoInMode[0].Config[0]": "0"}
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()

    assert coordinator.supports_infrared_light() is True
    assert coordinator.get_profile_mode() == "0"
    assert coordinator.infrared_has_usable_row() is False

    light, select, camera = _entities(coordinator)
    assert light.available is False
    assert select.available is False
    assert light.is_on is False
    assert light.extra_state_attributes["mode"] is None
    assert light.extra_state_attributes["brightness_level"] is None
    assert select.current_option is None

    for action in (
        lambda: light.async_turn_on(),
        lambda: light.async_turn_off(),
        lambda: select.async_select_option("manual"),
        lambda: select.async_select_option("auto"),
        lambda: camera.async_set_infrared_mode("On"),
    ):
        with pytest.raises(HomeAssistantError) as caught:
            await action()
        assert caught.value.translation_key == "infrared_not_in_active_profile"

    assert client.v1_writes == []
    assert client.v2_writes == []
    assert not refusals.is_refused(coordinator, refusals.INFRARED_V1)
    assert not refusals.is_refused(coordinator, refusals.INFRARED_V2)


async def test_a_bankless_infrared_stub_is_not_the_emitter_another_profile_declares(
    hass,
):
    """Profile 0 names an InfraredLight with no bank beside its white emitter and
    profile 1 holds the real one. The stub is not somewhere to write to, so
    nothing is offered or sent until profile 1 is live (review of #1291)."""
    client = _profile_one_infrared_client()
    _row(client.lighting_v2, 1, "InfraredLight", banks=(), profile=0)
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()

    light, select, camera = _entities(coordinator)
    assert light.available is False
    assert select.available is False
    assert select.current_option is None

    for action in (
        lambda: light.async_turn_on(),
        lambda: select.async_select_option("off"),
        lambda: camera.async_set_infrared_mode("On"),
    ):
        with pytest.raises(HomeAssistantError) as caught:
            await action()
        assert caught.value.translation_key == "infrared_not_in_active_profile"
    assert client.v1_writes == []
    assert client.v2_writes == []

    client.video_in_mode["table.VideoInMode[0].Config[0]"] = "1"
    await coordinator.async_refresh()

    assert light.available is True
    assert coordinator.get_infrared_v2_row() == ("1", 0, "MiddleLight")


async def test_a_bankless_stub_ahead_of_the_banked_row_is_stepped_over(hass):
    """Both in the live profile: the row that is driven is the one with a bank."""
    lighting_v2 = _row({}, 0, "InfraredLight", banks=())
    _row(lighting_v2, 1, "InfraredLight", banks=("NearLight",))
    client = _FakeDeviceClient(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=lighting_v2,
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()
    _light, select, _camera = _entities(coordinator)

    await select.async_select_option("manual")

    assert [write[3:] for write in client.v2_writes] == [("0", 1, "NearLight")]
    assert select.current_option == "manual"


@pytest.mark.parametrize("banked", ["0", "1", "2"], ids=["day", "night", "neither"])
async def test_a_day_night_switch_writes_only_the_banked_row(hass, banked):
    """Both rows are written on such a camera, but a stub is not one of them:
    it declines the write, and Night's comes first, so Day's was never reached."""
    lighting_v2 = {}
    for profile in ("0", "1", "2"):
        banks = ("MiddleLight",) if profile == banked else ()
        _row(lighting_v2, 0, "InfraredLight", banks=banks, profile=profile)
    lighting_v2[f"table.Lighting_V2[0][{banked}][0].Mode"] = "Manual"
    client = _FakeDeviceClient(
        "DH-IPC-HDW3849H-AS-NI",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=lighting_v2,
        video_in_mode={
            "table.VideoInMode[0].Mode": "2",
            "table.VideoInMode[0].Config[0]": "0",
        },
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()
    light, select, _camera = _entities(coordinator)

    if banked == "2":
        assert light.available is False
        assert select.available is False
        with pytest.raises(HomeAssistantError) as caught:
            await light.async_turn_off()
        assert caught.value.translation_key == "infrared_not_in_active_profile"
        assert client.v2_writes == []
    else:
        assert light.is_on is True
        assert select.current_option == "manual"
        await light.async_turn_off()
        assert [write[3] for write in client.v2_writes] == [banked]
        assert light.is_on is False
        assert not refusals.is_refused(coordinator, refusals.INFRARED_V2)
    assert client.v1_writes == []


async def test_a_device_that_declares_no_banks_keeps_its_bankless_row(hass):
    """The legacy fallback: no banked emitter anywhere, so nothing says the row
    is a stub, and a model the name list allows is driven as it always was."""
    client = _FakeDeviceClient(
        "DH-IPC-HDW2549TM",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=_row({}, 0, "InfraredLight", banks=()),
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()
    light, select, _camera = _entities(coordinator)

    assert light.available is True
    assert select.available is True
    assert coordinator.get_infrared_v2_row() == ("0", 0, "MiddleLight")
    assert infrared_transports(coordinator) == [
        refusals.INFRARED_V1,
        refusals.INFRARED_V2,
    ]


async def test_profile_zero_infrared_is_unavailable_when_profile_one_white_only_is_active(
    hass,
):
    """Symmetric layout: when profile 0 has InfraredLight and profile 1 has
    only WhiteLight, activating profile 1 must not borrow profile 0's row."""
    lighting_v2 = _row({}, 0, "InfraredLight", banks=("MiddleLight",), profile=0)
    _row(lighting_v2, 0, "WhiteLight", banks=("NearLight",), profile=1)
    client = _FakeDeviceClient(
        "DH-IPC-HDW3849H-AS-NI",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Manual", level="100"),
        lighting_v2=lighting_v2,
        video_in_mode={"table.VideoInMode[0].Config[0]": "1"},
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()

    assert coordinator.supports_infrared_light() is True
    assert coordinator.get_profile_mode() == "1"
    assert coordinator.get_infrared_v2_row() is None
    assert coordinator.infrared_has_usable_row() is False

    light, select, camera = _entities(coordinator)
    assert light.available is False
    assert select.available is False

    for action in (
        lambda: light.async_turn_on(),
        lambda: select.async_select_option("off"),
        lambda: camera.async_set_infrared_mode("Off"),
    ):
        with pytest.raises(HomeAssistantError) as caught:
            await action()
        assert caught.value.translation_key == "infrared_not_in_active_profile"

    assert client.v1_writes == []
    assert client.v2_writes == []


async def test_profile_one_infrared_is_usable_when_profile_one_is_active(hass):
    """A 2-profile camera without Lighting[0][2] still polls VideoInMode, sees
    profile 1 active, makes both entities available, and drives Lighting_V2[0][1][0]."""
    client = _profile_one_infrared_client(
        model="IPC-HFW2439SP-SA-LED-S2",
        video_in_mode={"table.VideoInMode[0].Config[0]": "1"},
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()

    assert client.video_in_mode_reads >= 1
    assert coordinator.get_profile_mode() == "1"
    assert coordinator.infrared_has_usable_row() is True

    light, select, _camera = _entities(coordinator)
    assert light.available is True
    assert select.available is True
    assert light.supported_color_modes == {ColorMode.BRIGHTNESS}
    assert select.current_option == "auto"

    await light.async_turn_on(brightness=204)

    assert client.v1_writes == [(0, "Manual", 80, "0", "MiddleLight")]
    assert client.v2_writes == [(0, "Manual", 80, "1", 0, "MiddleLight")]
    assert client.lighting_v2["table.Lighting_V2[0][1][0].Mode"] == "Manual"
    assert light.is_on is True

    await select.async_select_option("auto")

    assert client.v2_writes[-1] == (0, "Auto", 80, "1", 0, "MiddleLight")
    assert select.current_option == "auto"


async def test_profile_one_infrared_recovers_when_camera_switches_between_profiles(
    hass,
):
    """Switching the camera from profile 0 to profile 1 and back updates
    availability and write gating without reloading."""
    client = _profile_one_infrared_client(
        video_in_mode={"table.VideoInMode[0].Config[0]": "0"}
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()

    light, select, _camera = _entities(coordinator)
    assert light.available is False
    assert select.available is False

    with pytest.raises(HomeAssistantError) as caught:
        await light.async_turn_on()
    assert caught.value.translation_key == "infrared_not_in_active_profile"

    client.video_in_mode["table.VideoInMode[0].Config[0]"] = "1"
    await coordinator.async_refresh()

    assert light.available is True
    assert select.available is True

    await light.async_turn_on()
    assert client.lighting_v2["table.Lighting_V2[0][1][0].Mode"] == "Manual"
    assert light.is_on is True

    client.video_in_mode["table.VideoInMode[0].Config[0]"] = "0"
    await coordinator.async_refresh()

    assert light.available is False
    assert select.available is False


async def test_profile_one_infrared_on_day_night_auto_switch_drives_night_v2_directly(
    hass,
):
    """On a Mode=2 Day/Night auto-switch camera where only Night (profile 1)
    has InfraredLight, writes go straight to Lighting_V2[0][1][0] even if Night
    is already Manual and Config[0] reads 0."""
    client = _profile_one_infrared_client(
        video_in_mode={
            "table.VideoInMode[0].Mode": "2",
            "table.VideoInMode[0].Config[0]": "0",
        }
    )
    client.lighting_v2["table.Lighting_V2[0][1][0].Mode"] = "Manual"
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()

    assert coordinator._profile_switches_by_itself is True
    assert coordinator.get_infrared_v2_row() == ("1", 0, "MiddleLight")
    assert coordinator.infrared_has_usable_row() is True

    light, select, _camera = _entities(coordinator)
    assert light.available is True
    assert select.available is True

    await light.async_turn_on(brightness=153)

    assert client.v1_writes == []
    assert client.v2_writes == [(0, "Manual", 60, "1", 0, "MiddleLight")]
    assert client.lighting_v2["table.Lighting_V2[0][1][0].MiddleLight[0].Light"] == "60"


async def test_profile_zero_infrared_on_day_night_auto_switch_drives_day_v2_directly(
    hass,
):
    """When Mode=2 Day/Night auto-switch has InfraredLight only in Day (profile 0)
    and WhiteLight only in Night (profile 1), get_infrared_v2_row finds Day."""
    lighting_v2 = _row({}, 0, "InfraredLight", banks=("MiddleLight",), profile=0)
    _row(lighting_v2, 0, "WhiteLight", banks=("NearLight",), profile=1)
    client = _FakeDeviceClient(
        "DH-IPC-HDW3849H-AS-NI",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto", level="100"),
        lighting_v2=lighting_v2,
        video_in_mode={
            "table.VideoInMode[0].Mode": "2",
            "table.VideoInMode[0].Config[0]": "0",
        },
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()

    assert coordinator._profile_switches_by_itself is True
    assert coordinator.get_infrared_v2_row() == ("0", 0, "MiddleLight")
    assert coordinator.infrared_has_usable_row() is True

    light, select, _camera = _entities(coordinator)
    assert light.available is True
    assert select.available is True

    await light.async_turn_on(brightness=153)

    assert client.v1_writes == []
    assert client.v2_writes == [(0, "Manual", 60, "0", 0, "MiddleLight")]
    assert client.lighting_v2["table.Lighting_V2[0][0][0].MiddleLight[0].Light"] == "60"


# What a sweep over profile layouts, stubs and partial replies found.


_SWITCHES = {
    "table.VideoInMode[0].Mode": "2",
    "table.VideoInMode[0].Config[0]": "0",
}


class _DecoyV1Client(_FakeDeviceClient):
    """v1 accepts and drives nothing (#647), and every Lighting_V2 reply from the
    first write onwards leaves out the keys holding `left_out`."""

    left_out = None

    async def async_get_lighting_v2(self):
        rows = await super().async_get_lighting_v2()
        if self.left_out is None or not (self.v1_writes or self.v2_writes):
            return rows
        return {k: v for k, v in rows.items() if self.left_out not in k}


@pytest.mark.parametrize("left_out", ["V2[0]", "V2[0][1]", "].Mode"])
async def test_a_readback_without_the_row_is_not_a_success(hass, left_out):
    """v1 agreeing with what was just written to it says nothing about the light.
    The row is still written, and what cannot be checked is said to be so."""
    lighting_v2 = _row({}, 0, "InfraredLight", banks=("MiddleLight",), profile=0)
    _row(lighting_v2, 0, "InfraredLight", banks=("MiddleLight",), profile=1)
    client = _DecoyV1Client(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=lighting_v2,
        video_in_mode={"table.VideoInMode[0].Config[0]": "1"},
    )
    client.left_out = left_out
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()
    _light, select, _camera = _entities(coordinator)

    with pytest.raises(HomeAssistantError) as caught:
        await select.async_select_option("manual")

    assert caught.value.translation_key == "infrared_write_unconfirmed"
    assert [write[3] for write in client.v2_writes] == ["1"]
    assert client.lighting_v2["table.Lighting_V2[0][1][0].Mode"] == "Manual"
    assert not refusals.is_refused(coordinator, refusals.INFRARED_V1)
    assert not refusals.is_refused(coordinator, refusals.INFRARED_V2)


@pytest.mark.parametrize(
    "video_in_mode,left_out",
    [
        ({"table.VideoInMode[0].Config[0]": "1"}, "1"),
        (_SWITCHES, "0"),
        (_SWITCHES, "1"),
    ],
    ids=["the live profile", "day of a switching camera", "night of one"],
)
async def test_a_profile_left_out_of_a_reply_is_not_replaced_by_another(
    hass, video_in_mode, left_out
):
    rows = _row({}, 0, "InfraredLight", banks=("MiddleLight",), profile=0)
    _row(rows, 0, "InfraredLight", banks=("MiddleLight",), profile=1)
    client = _FakeDeviceClient(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=_v1_lighting_row(channel=0, profile=0, mode="Auto"),
        lighting_v2=rows,
        video_in_mode=video_in_mode,
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()
    light, _select, _camera = _entities(coordinator)
    assert light.available is True

    client.lighting_v2 = {
        k: v for k, v in rows.items() if f"V2[0][{left_out}]" not in k
    }
    await coordinator.async_refresh()

    assert light.available is False
    with pytest.raises(HomeAssistantError):
        await light.async_turn_on()
    assert client.v1_writes == client.v2_writes == []

    client.lighting_v2 = dict(rows)
    await coordinator.async_refresh()
    assert light.available is True


async def test_a_switching_camera_with_no_banked_row_keeps_the_v1_table(hass):
    """A v2 write names a bank its row does not have and is declined, so v1 is
    the only path that can work there and has to be tried."""
    client = _FakeDeviceClient(
        "DH-IPC-HDW2549TM",
        # A third profile is what has the integration read VideoInMode here.
        lighting_v1=_v1_lighting_row(profile=0) | _v1_lighting_row(profile=2),
        lighting_v2=_row({}, 0, "InfraredLight", banks=()),
        video_in_mode=_SWITCHES,
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()

    assert coordinator._profile_switches_by_itself is True
    assert infrared_transports(coordinator) == [
        refusals.INFRARED_V1,
        refusals.INFRARED_V2,
    ]


# The camera moving to another profile between a write and the reply that checks it.


_ON_PROFILE = "table.VideoInMode[0].Config[0]"


class _MovingClient(_FakeDeviceClient):
    """v1 drives nothing, and the camera changes profile on the first write."""

    moves_to = None
    v2_fails_after = False
    v1_refuses = False
    on_refusal = None
    v2_ignores = False

    async def async_set_lighting_v1_mode(self, *args, **kwargs):
        await super().async_set_lighting_v1_mode(*args, **kwargs)
        self._move()
        if self.v1_refuses:
            # Another poll finishing while the refused write is in flight.
            await self.on_refusal()
            raise ClientResponseError(None, (), status=403)

    async def async_set_lighting_v2_mode(self, *args, **kwargs):
        before = dict(self.lighting_v2)
        await super().async_set_lighting_v2_mode(*args, **kwargs)
        if self.v2_ignores:
            self.lighting_v2 = before
        self._move()

    def _move(self):
        if self.moves_to is not None:
            self.video_in_mode = dict(self.moves_to)

    async def async_get_lighting_v2(self):
        if self.v2_fails_after and (self.v1_writes or self.v2_writes):
            raise TimeoutError
        return await super().async_get_lighting_v2()


async def _on_profile_one(hass, profile_zero, *, starts=None, zero_mode="Auto"):
    """A camera on profile 1, which has infrared, and the light in profile 0."""
    rows = _row({}, 0, profile_zero, banks=("MiddleLight",), profile=0)
    _row(rows, 0, "InfraredLight", banks=("MiddleLight",), profile=1)
    rows["table.Lighting_V2[0][0][0].Mode"] = zero_mode
    rows["table.Lighting_V2[0][1][0].Mode"] = "Auto"
    client = _MovingClient(
        "DH-IPC-HDW3549H-AS-PV",
        lighting_v1=_v1_lighting_row(profile=0) | _v1_lighting_row(profile=1),
        lighting_v2=rows,
        video_in_mode=starts or {_ON_PROFILE: "1"},
    )
    coordinator = _real_coordinator(hass, client)
    await coordinator.async_refresh()
    client.on_refusal = coordinator.async_refresh
    return client, coordinator, _entities(coordinator)


@pytest.mark.parametrize(
    "setting",
    [{}, {"v2_fails_after": True}, {"v1_refuses": True}],
    ids=["a fresh readback", "a failed readback", "a poll during a refused write"],
)
async def test_a_switch_to_a_profile_without_infrared_stops_the_fallback(hass, setting):
    """The row held from before the write is for a reply that left it out, and
    not for a camera that is no longer on its profile."""
    client, coordinator, (_light, select, _camera) = await _on_profile_one(
        hass, "WhiteLight"
    )
    client.moves_to = {_ON_PROFILE: "0"}
    for name, value in setting.items():
        setattr(client, name, value)

    with pytest.raises(HomeAssistantError) as caught:
        await select.async_select_option("manual")

    assert caught.value.translation_key == "infrared_profile_changed"
    assert [write[3] for write in client.v1_writes] == ["1"]
    assert client.v2_writes == []
    assert client.lighting_v2["table.Lighting_V2[0][1][0].Mode"] == "Auto"
    assert refusals.is_refused(coordinator, refusals.INFRARED_V1) is (
        "v1_refuses" in setting
    )


@pytest.mark.parametrize("zero_mode", ["Auto", "Manual"])
async def test_a_switch_to_a_profile_with_infrared_writes_that_one(hass, zero_mode):
    """Its row says nothing about the write to the other profile: v1 is neither
    condemned because it disagrees nor believed because it agrees."""
    client, coordinator, (light, _select, _camera) = await _on_profile_one(
        hass, "InfraredLight", zero_mode=zero_mode
    )
    client.moves_to = {_ON_PROFILE: "0"}

    await light.async_turn_on(brightness=153)

    assert client.v2_writes == [(0, "Manual", 60, "0", 0, "MiddleLight")]
    assert client.lighting_v2["table.Lighting_V2[0][0][0].Mode"] == "Manual"
    assert client.lighting_v2["table.Lighting_V2[0][1][0].Mode"] == "Auto"
    assert not refusals.is_refused(coordinator, refusals.INFRARED_V1)


@pytest.mark.parametrize("v2_fails_after", [False, True])
async def test_a_switch_during_the_last_path_is_said_to_be_one(hass, v2_fails_after):
    """Not that the camera ignored the write, which is another profile's row."""
    client, coordinator, (_light, select, _camera) = await _on_profile_one(
        hass, "InfraredLight"
    )
    refusals.remember(coordinator, refusals.INFRARED_V1, "refused")
    client.moves_to = {_ON_PROFILE: "0"}
    client.v2_fails_after = v2_fails_after

    with pytest.raises(HomeAssistantError) as caught:
        await select.async_select_option("manual")

    assert caught.value.translation_key == "infrared_profile_changed"
    assert [write[3] for write in client.v2_writes] == ["1"]
    assert not refusals.is_refused(coordinator, refusals.INFRARED_V2)


async def test_starting_to_switch_day_and_night_is_a_change_of_profile(hass):
    """The profile named stays 1, and the row to write is no longer only that
    one: v1 is not condemned, and both profiles are written."""
    client, coordinator, (_light, select, _camera) = await _on_profile_one(
        hass, "InfraredLight"
    )
    client.moves_to = {"table.VideoInMode[0].Mode": "2", _ON_PROFILE: "1"}

    await select.async_select_option("manual")

    assert coordinator.get_profile_mode() == "1"
    assert sorted(write[3] for write in client.v2_writes) == ["0", "1"]
    assert not refusals.is_refused(coordinator, refusals.INFRARED_V1)


@pytest.mark.parametrize("zero_mode", ["Auto", "Manual"])
@pytest.mark.parametrize("moves_to", ["day and night", "a third profile"])
async def test_a_switch_during_the_last_path_is_judged_on_the_rows_in_use(
    hass, moves_to, zero_mode
):
    """The rows written agree, and the one now in use may never have been."""
    starts = {"table.VideoInMode[0].Mode": "2", _ON_PROFILE: "0"}
    if moves_to == "day and night":
        starts, to = None, starts
    else:
        to = {_ON_PROFILE: "2"}
    client, coordinator, (_light, select, _camera) = await _on_profile_one(
        hass, "InfraredLight", starts=starts, zero_mode=zero_mode
    )
    if moves_to == "a third profile":
        _row(client.lighting_v2, 0, "InfraredLight", ("MiddleLight",), profile=2)
        client.lighting_v2["table.Lighting_V2[0][2][0].Mode"] = zero_mode
        await coordinator.async_refresh()
    refusals.remember(coordinator, refusals.INFRARED_V1, "refused")
    client.moves_to = to

    if zero_mode == "Manual":
        await select.async_select_option("manual")
        return
    with pytest.raises(HomeAssistantError) as caught:
        await select.async_select_option("manual")
    assert caught.value.translation_key == "infrared_profile_changed"


async def test_a_switch_does_not_excuse_a_write_the_new_profile_ignores(hass):
    """The camera moved under the first write and was still for the second."""
    client, _coordinator, (_light, select, _camera) = await _on_profile_one(
        hass, "InfraredLight"
    )
    client.moves_to = {_ON_PROFILE: "0"}
    client.v2_ignores = True

    with pytest.raises(HomeAssistantError) as caught:
        await select.async_select_option("manual")

    assert caught.value.translation_key == "infrared_write_ignored"
    assert [write[3] for write in client.v2_writes] == ["0"]
