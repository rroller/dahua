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

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua.coordinator import infrared_v2_row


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
