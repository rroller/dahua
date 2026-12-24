"""What each camera service actually sends, and which channel it sends it to.

Every service the camera platform registers is a thin method on `DahuaCamera`: read a
channel, call one client method, usually refresh. Twenty-six of them, and none was
executed by the suite, which accounted for most of `camera.py`'s uncovered lines.

Thin does not mean safe, because of the channel. The entity holds two:

    _logical_channel   0-based index, what the CGI config tables are keyed by
    _channel_number    1-based number, what the media and PTZ paths use

Most services take the first. `async_ptz_move` and `async_goto_preset_position` take the
second. Nothing enforces that, the two are equal for nobody, and they differ by one for
everybody, so passing the wrong one moves a different camera on a recorder and silently
targets channel 0 or 2 instead of 1 on a single camera. It is exactly the shape of the
offset bugs this integration keeps finding, and it cannot be seen by reading either
method on its own. So every test below names the channel it expects.

The fake client records calls through `__getattr__`, which would otherwise let a
production call to a method the real client does not have pass quietly. It does not:
every recorded name is checked against `DahuaClient` as it is recorded. An invented
method name has reached CI here before.
"""

import asyncio

from types import SimpleNamespace

import pytest
from aiohttp import ClientResponseError

from homeassistant.exceptions import HomeAssistantError

from custom_components.dahua.camera import DahuaCamera, PTZ_MOVE_CODES
from custom_components.dahua.client import DahuaClient

# Deliberately different from each other and from zero, so a test cannot pass on
# either being a default.
LOGICAL = 2
NUMBER = 3


class _Client:
    """Records what was called. Every name is checked against the real client."""

    def __init__(self, raises=None):
        self.calls = []
        self._raises = raises or {}

    def __getattr__(self, name):
        if name.startswith("_"):
            # Dunder lookups from the test machinery are not client calls, and
            # answering them with a recorder would make this object pretend to
            # be iterable, awaitable and whatever else was asked for.
            raise AttributeError(name)
        assert hasattr(DahuaClient, name), (
            "camera.py called client.%s, which DahuaClient does not have" % name
        )

        async def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if name in self._raises:
                raise self._raises[name]

        return record

    def only(self):
        """The single call, or a readable failure naming what really happened."""
        assert len(self.calls) == 1, self.calls
        return self.calls[0]


class _Coordinator:
    def __init__(self, model="IPC-HDW1234", vto_client=None, profile_is_writable=True):
        self.client = _Client()
        self.refreshed = 0
        self.position_reads = []
        self.last_update_success = True
        self.model = model
        self.profile_is_writable = profile_is_writable
        self.vto_client = vto_client
        # What the poll holds. The infrared write reads this channel's
        # illumination mode from it before sending anything (#1094); none
        # here, which is a camera that reports no such table.
        self.data = {}

    # The service follows the Day/Night write to whichever table took it,
    # so the double has to record that the way the real one does (#1194).
    _reads_video_in_day_night = False

    def note_day_night_write_table(self, table):
        self.day_night_write_table = table

    def get_model(self):
        return self.model

    def video_profile_mode_is_writable(self):
        """Whether writing Config[0] selects the profile on this channel.

        Overridden per test where the point is the warning; True here so the
        existing assertions stay about which call the service makes.
        """
        return self.profile_is_writable

    def describe_video_profile_shape(self):
        return "ordinary" if self.profile_is_writable else "general"

    def get_channel(self):
        """The same as the camera entity's logical channel, which is what an
        ordinary camera or recorder channel looks like. They differ only on the
        SDT4E425, whose second sensor is another camera entity on one
        coordinator, and the infrared service branches on exactly that."""
        return LOGICAL

    def get_address(self):
        """refusals.key_for reads it, and the infrared write path asks the
        refusal store before sending anything."""
        return "10.0.0.5"

    def get_infrared_mode(self):
        """What the device reports after the write. Empty here, which
        async_write_infrared_mode treats as "this channel has no Lighting row to
        compare against" and skips the check -- so the tests below stay about
        which call the service makes. The test that is about the check sets it."""
        return ""

    def get_infrared_profile(self):
        return "0"

    def get_infrared_bank(self):
        """The service passes it through, the same as the light entity does."""
        return "MiddleLight"

    def get_infrared_v2_row(self):
        """None: this file's camera is a single camera on the v1 path."""
        return None

    def get_profile_mode(self):
        return "1"

    def illuminator_lock(self, channel=None):
        """One for the double: each of these drives a single channel."""
        if not hasattr(self, "_illuminator_lock"):
            self._illuminator_lock = asyncio.Lock()
        return self._illuminator_lock

    def get_illuminator_other_row(self):
        """None: these cameras do not switch profiles by themselves. The ones
        that do are in test_the_white_light_on_a_day_night_camera.py."""
        return None

    def get_illuminator_index(self):
        return 1

    def get_illuminator_bank(self):
        return "NearLight"

    def get_vto_client(self):
        return self.vto_client

    def get_device_name(self):
        return "Front Door"

    def is_motion_detection_enabled(self):
        return True

    def get_infrared_other_v2_rows(self):
        """None: these cameras do not switch profiles by themselves. The ones
        that do are in test_a_camera_that_switches_day_and_night_itself.py."""
        return []

    def infrared_reads_lighting_v2(self):
        """Whether the mode is read from Lighting_V2, which is wherever a row
        exists. Calls `get_infrared_v2_row` rather than reading a stored value,
        so a test that swaps that method in still gets a consistent answer."""
        return self.get_infrared_v2_row() is not None

    def lighting_v2_samples(self):
        """How many real Lighting_V2 readings the poll has taken. Every refresh
        here is one, because this double's device always answers; the case
        where a failed read carries the previous table forward is covered
        against the real coordinator in
        test_the_v1_lighting_table_can_be_a_decoy.py."""
        return self.refreshed

    def lighting_scheme_is_current(self):
        """Whether the modes held came from the last refresh. Always, here: the
        read that fails is covered against the real coordinator in
        test_smart_dual_light_holds_the_infrared.py."""
        return True

    async def async_refresh(self):
        self.refreshed += 1

    async def async_read_ptz_position(self):
        self.position_reads.append("now")

    def async_read_ptz_position_soon(self):
        self.position_reads.append("soon")


def _camera(coordinator=None, **kwargs):
    """Only what the service methods read. `Camera.__init__` is not run: it wants
    Home Assistant's entity plumbing, and none of these methods touch it."""
    coordinator = coordinator or _Coordinator(**kwargs)
    camera = object.__new__(DahuaCamera)
    camera._coordinator = coordinator
    camera._logical_channel = LOGICAL
    camera._channel_number = NUMBER
    camera._name = "Main"
    return camera


# --- motion detection, which the camera platform offers as a standard service ---


async def test_enabling_motion_detection_uses_the_logical_channel():
    camera = _camera()

    await camera.async_enable_motion_detection()

    assert camera._coordinator.client.only() == (
        "enable_motion_detection",
        (LOGICAL, True),
        {},
    )
    assert camera._coordinator.refreshed == 1


async def test_disabling_motion_detection_sends_False():
    """The only difference between the two methods, and they are separate methods
    rather than one with an argument, so the pair has to be checked together."""
    camera = _camera()

    await camera.async_disable_motion_detection()

    assert camera._coordinator.client.only() == (
        "enable_motion_detection",
        (LOGICAL, False),
        {},
    )
    assert camera._coordinator.refreshed == 1


async def test_a_device_that_cannot_do_motion_detection_does_not_raise():
    """A TypeError here means the device answered in a shape the client could not
    use. Home Assistant calls this from the standard camera service, so raising
    would surface as a failed service call on a camera that simply lacks the
    feature."""
    coordinator = _Coordinator()
    coordinator.client = _Client(raises={"enable_motion_detection": TypeError()})
    camera = _camera(coordinator)

    await camera.async_enable_motion_detection()

    assert coordinator.refreshed == 0, "the refresh should not have been reached"


async def test_the_same_guard_is_on_the_disable_path():
    """Written out twice in the source, so tested twice. The first one having a
    guard says nothing about the second."""
    coordinator = _Coordinator()
    coordinator.client = _Client(raises={"enable_motion_detection": TypeError()})

    await _camera(coordinator).async_disable_motion_detection()


# --- the two lights ---------------------------------------------------------


async def test_the_infrared_service_sends_the_infrared_profile():
    """`get_infrared_profile` rather than `get_profile_mode`: the infrared light
    does not always live in the same profile as everything else."""
    camera = _camera()

    await camera.async_set_infrared_mode("Manual", 50)

    assert camera._coordinator.client.only() == (
        "async_set_lighting_v1_mode",
        (LOGICAL, "Manual", 50, "0", "MiddleLight"),
        {},
    )
    assert camera._coordinator.refreshed == 1


async def test_the_illuminator_service_addresses_the_same_light_as_the_toggle():
    """Index and bank come from the coordinator, not from constants. A camera
    whose white light is index 1 on NearLight would otherwise have the service and
    the light entity driving two different lights."""
    camera = _camera()

    await camera.async_set_illuminator_mode("Manual", 80)

    assert camera._coordinator.client.only() == (
        "async_set_lighting_v2_mode",
        (LOGICAL, "Manual", 80, "1", 1, "NearLight"),
        {},
    )
    assert camera._coordinator.refreshed == 1


# --- the two that use the other channel -------------------------------------


async def test_ptz_move_uses_the_channel_number_not_the_index():
    """The PTZ path is 1-based. Sending the logical index would pan the camera one
    place along on a recorder, and on a single camera it would address channel 0,
    which some firmware accepts and acts on."""
    camera = _camera()

    await camera.async_ptz_move("up", 5, 0.4)

    name, args, _kwargs = camera._coordinator.client.only()
    assert name == "async_ptz_move"
    assert args[0] == NUMBER, "PTZ was sent the logical channel"
    assert args == (NUMBER, PTZ_MOVE_CODES["up"], 5, 0.4)
    # A full refresh here is what queued the presses of #1326.
    assert camera._coordinator.refreshed == 0
    assert camera._coordinator.position_reads == ["soon"]


async def test_every_direction_has_a_code():
    """The lookup is a bare subscript, so a direction the schema allows and the map
    does not would be a KeyError inside the service call."""
    for direction in PTZ_MOVE_CODES:
        camera = _camera()

        await camera.async_ptz_move(direction, 1, 0.1)

        assert camera._coordinator.client.only()[1][1] == PTZ_MOVE_CODES[direction]


async def test_going_to_a_preset_uses_the_channel_number():
    camera = _camera()

    await camera.async_goto_preset_position(4)

    assert camera._coordinator.client.only() == (
        "async_goto_preset_position",
        (NUMBER, 4),
        {},
    )
    assert camera._coordinator.refreshed == 0
    assert camera._coordinator.position_reads == ["now"]


async def test_the_SDT4E425_goes_over_rpc2_on_channel_one():
    """That model's ptz.cgi does not accept GotoPreset, so it is driven over RPC2
    instead, and with a literal 1: the RPC2 path numbers its own channel and does
    not take this entity's."""
    camera = _camera(model="DH-SDT4E425-4F-GB-A-PV1")

    await camera.async_goto_preset_position(7)

    assert camera._coordinator.client.only() == ("async_goto_preset_rpc2", (1, 7), {})


# --- day, night and recording ----------------------------------------------


async def test_the_day_night_service_passes_the_config_type_through():
    camera = _camera()

    await camera.async_set_video_in_day_night_mode("day", "Color")

    assert camera._coordinator.client.only() == (
        "async_set_video_in_day_night_mode",
        (LOGICAL, "day", "Color"),
        {},
    )
    assert camera._coordinator.refreshed == 1


async def test_the_record_mode_service():
    camera = _camera()

    await camera.async_set_record_mode("Manual")

    assert camera._coordinator.client.only() == (
        "async_set_record_mode",
        (LOGICAL, "Manual"),
        {},
    )
    assert camera._coordinator.refreshed == 1


async def test_an_ordinary_camera_sets_the_video_profile_directly():
    camera = _camera()

    await camera.async_set_video_profile_mode("night")

    assert camera._coordinator.client.only() == (
        "async_set_video_profile_mode",
        (LOGICAL, "night"),
        {},
    )


async def test_a_shape_that_cannot_select_the_profile_is_refused():
    """#458, which answered `Unknown error` from February 2025. VideoInMode comes in
    three shapes and this writes Config[0], which selects the profile in only one.

    This used to warn and write anyway, left as warn-not-refuse pending a device in
    each shape to justify refusing. That evidence is now in: on the general shape a
    DHI-NVR5464 accepts the write with 200 and keeps rendering the profile it was on,
    and the #458 reporter's camera threw on it. So the service refuses with a reason
    rather than sending a write that is ignored or errors -- and nothing is written.
    """
    camera = _camera(profile_is_writable=False)

    with pytest.raises(HomeAssistantError) as caught:
        await camera.async_set_video_profile_mode("night")

    assert camera._coordinator.client.calls == [], "a doomed write was sent anyway"
    assert caught.value.translation_key == "video_profile_not_switchable"
    assert caught.value.translation_placeholders == {
        "device": "Front Door",
        "shape": "general",
    }


async def test_an_ordinary_shape_says_nothing(caplog):
    """The control. A warning on every profile write would be noise, and would train
    people to ignore the one that matters."""
    camera = _camera()

    await camera.async_set_video_profile_mode("night")

    said = [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and r.name.startswith("custom_components.dahua")
    ]
    assert said == [], said


@pytest.mark.parametrize(
    "model",
    [
        "DHI-NVR4108HS-8P-4KS2",
        "IPC-Color4K-T",
        "Lorex NVR4108HS",
    ],
)
async def test_the_models_that_switch_it_instead(model):
    """A whitelist on the model string, which is the bug class this integration
    keeps finding (#570, #676, #690). Testing it does not endorse it: it records
    which models take the other path, so that replacing the check with something
    the device reports can be shown not to change these three.
    """
    camera = _camera(model=model)

    await camera.async_set_video_profile_mode("night")

    assert camera._coordinator.client.only()[0] == "async_set_night_switch_mode"


async def test_a_model_string_that_merely_contains_a_digit_is_not_matched():
    """The check is a substring search, so the negative control is worth having."""
    camera = _camera(model="DHI-NVR4104HS-4P-4KS2")

    await camera.async_set_video_profile_mode("night")

    assert camera._coordinator.client.only()[0] == "async_set_video_profile_mode"


# --- focus, privacy and the overlays ---------------------------------------


async def test_adjusting_focus_takes_no_channel():
    """It is one of the few client calls with no channel at all, so an added one
    would be a silent argument shift."""
    camera = _camera()

    await camera.async_adjustfocus("0.5", "0.2")

    assert camera._coordinator.client.only() == (
        "async_adjustfocus_v1",
        ("0.5", "0.2"),
        {},
    )
    assert camera._coordinator.refreshed == 1


async def test_autofocus_takes_no_focus_zoom_or_channel():
    camera = _camera()

    await camera.async_autofocus()

    assert camera._coordinator.client.only() == ("async_autofocus", (), {})
    assert camera._coordinator.refreshed == 0


async def test_autofocus_does_not_hide_a_device_refusal():
    coordinator = _Coordinator()
    error = ClientResponseError(
        request_info=None, history=(), status=400, message="Unsupported"
    )
    coordinator.client = _Client(raises={"async_autofocus": error})

    with pytest.raises(ClientResponseError) as raised:
        await _camera(coordinator).async_autofocus()

    assert raised.value is error
    assert coordinator.client.only() == ("async_autofocus", (), {})
    assert coordinator.refreshed == 0


async def test_privacy_masking_takes_an_index_and_this_channel():
    """The channel goes with it as of #1184.

    One of the two tables this can write is `VideoWidget`, which is channel
    scoped, so a recorder channel's covers are not channel 0's. It used to send
    the index alone, which this test used to assert.
    """
    camera = _camera()

    await camera.async_set_privacy_masking(2, True)

    assert camera._coordinator.client.only() == (
        "async_setprivacymask",
        (2, True, LOGICAL),
        {},
    )


async def test_the_lens_privacy_mode_is_device_wide():
    """A different thing from privacy masking, and a different client call. Both
    services exist and the names are one word apart."""
    camera = _camera()

    await camera.async_set_privacy_mode(True)

    assert camera._coordinator.client.only() == ("async_set_privacy_mode", (True,), {})
    assert camera._coordinator.refreshed == 1


async def test_the_channel_title_overlay():
    camera = _camera()

    await camera.async_set_enable_channel_title(False)

    assert camera._coordinator.client.only() == (
        "async_enable_channel_title",
        (LOGICAL, False),
        {},
    )


async def test_the_time_overlay():
    camera = _camera()

    await camera.async_set_enable_time_overlay(True)

    assert camera._coordinator.client.only() == (
        "async_enable_time_overlay",
        (LOGICAL, True),
        {},
    )


async def test_the_text_overlay_carries_its_group():
    """Four overlay services, two of which take a group. Swapping the group and the
    enabled flag would be accepted by both and would do the wrong thing."""
    camera = _camera()

    await camera.async_set_enable_text_overlay(2, True)

    assert camera._coordinator.client.only() == (
        "async_enable_text_overlay",
        (LOGICAL, 2, True),
        {},
    )


async def test_the_custom_overlay_carries_its_group():
    camera = _camera()

    await camera.async_set_enable_custom_overlay(3, False)

    assert camera._coordinator.client.only() == (
        "async_enable_custom_overlay",
        (LOGICAL, 3, False),
        {},
    )


# --- IVS rules --------------------------------------------------------------


async def test_enabling_all_ivs_rules():
    camera = _camera()

    await camera.async_set_enable_all_ivs_rules(True)

    assert camera._coordinator.client.only() == (
        "async_set_all_ivs_rules",
        (LOGICAL, True),
        {},
    )


async def test_enabling_one_ivs_rule_by_index():
    camera = _camera()

    await camera.async_enable_ivs_rule(1, False)

    assert camera._coordinator.client.only() == (
        "async_set_ivs_rule",
        (LOGICAL, 1, False),
        {},
    )


# --- the doorbell services --------------------------------------------------


async def test_opening_a_door_takes_the_door_id_and_no_channel():
    """A VTO's doors are numbered by the access control module, not by video
    channel, which is why no channel is sent."""
    camera = _camera()

    await camera.async_vto_open_door(1)

    assert camera._coordinator.client.only() == (
        "async_access_control_open_door",
        (1,),
        {},
    )


async def test_rebooting_does_not_refresh():
    """Refreshing a device that has just been told to reboot would poll something
    on its way down and log a failure for it."""
    camera = _camera()

    await camera.async_reboot()

    assert camera._coordinator.client.only() == ("reboot", (), {})
    assert camera._coordinator.refreshed == 0


# --- and the property the platform reads ------------------------------------


def test_motion_detection_status_comes_from_the_coordinator():
    assert _camera().motion_detection_enabled is True


# --- and the infrared service takes the same path as the light entity --------
#
# It called async_set_lighting_v1_mode directly, so it got none of what that
# path has learnt. async_write_infrared_mode, which the light entity and the
# mode select both use, falls back to Lighting_V2 when the device refuses the
# v1 table outright, remembers the refusal so the next press does not ask
# again, and compares the device's read-back against what was written. A
# DHI-NVR5464-16P-EI answers 403 `Authority:check failure.` to every Lighting
# write on every channel over both transports, so on those channels the light
# entity worked and this service failed silently.
#
# For an ordinary camera the request is byte for byte what it was, which is what
# test_the_infrared_service_sends_the_infrared_profile above still asserts.


def _refusal(status=403):
    return ClientResponseError(
        request_info=SimpleNamespace(real_url="http://10.0.0.5/cgi-bin/x.cgi"),
        history=(),
        status=status,
    )


async def test_the_service_words_reach_the_device_as_the_device_spells_them():
    """The service offers On/Off/Auto and the select offers auto/manual/off, and
    they mean the same three words. `On` is Manual, which is what the client
    method used to do for itself."""
    for given, expected in (
        ("On", "Manual"),
        ("on", "Manual"),
        ("Auto", "Auto"),
        ("auto", "Auto"),
        ("Off", "Off"),
        ("off", "Off"),
    ):
        camera = _camera()

        await camera.async_set_infrared_mode(given, 40)

        assert camera._coordinator.client.only()[1][1] == expected, given


async def test_a_refused_write_is_now_reported():
    """It used to answer the caller happily. A service that cannot say the
    device refused is one an automation cannot act on."""
    coordinator = _Coordinator()
    coordinator.client = _Client(raises={"async_set_lighting_v1_mode": _refusal()})

    with pytest.raises(HomeAssistantError):
        await _camera(coordinator).async_set_infrared_mode("On", 50)


async def test_a_refused_write_falls_back_to_the_other_table():
    """The recorder channels this exists for: v1 refused, v2 writable. The
    entity has had this since the infrared transport work; the service had not."""
    coordinator = _Coordinator()
    coordinator.get_infrared_v2_row = lambda: ("0", 1, "NearLight")
    coordinator.client = _Client(raises={"async_set_lighting_v1_mode": _refusal()})

    await _camera(coordinator).async_set_infrared_mode("On", 60)

    assert [call[0] for call in coordinator.client.calls] == [
        "async_set_lighting_v1_mode",
        "async_set_lighting_v2_mode",
    ]


async def test_a_write_the_device_accepted_and_ignored_is_reported():
    """200 and then no change is the shape this device answers with. The read
    back is what turns it into something the caller sees."""
    coordinator = _Coordinator()
    coordinator.get_infrared_mode = lambda: "Auto"

    with pytest.raises(HomeAssistantError):
        await _camera(coordinator).async_set_infrared_mode("On", 50)


async def test_a_second_sensor_on_one_coordinator_keeps_the_direct_write():
    """The SDT4E425 is two camera entities on one coordinator, so this entity's
    channel is not the coordinator's. The shared path reads the profile, the
    bank, the Lighting_V2 row and the refusal store off the coordinator's own
    channel, so it cannot address this one and its read-back would compare the
    wrong row. Unchanged, deliberately, and untested on that hardware."""
    coordinator = _Coordinator()
    camera = _camera(coordinator)
    camera._logical_channel = LOGICAL + 1

    await camera.async_set_infrared_mode("On", 50)

    assert coordinator.client.only() == (
        "async_set_lighting_v1_mode",
        (LOGICAL + 1, "On", 50, "0", "MiddleLight"),
        {},
    )
