"""What setup asks a device, and what it concludes when the device refuses.

The one-time initialisation asks a camera separate questions about what it can
do, each in its own handler, each turning one capability on or off. That block
is the largest single piece of the integration.

The property that matters is the same for all: **a refusal is an answer, not a
failure.** A camera without a siren, without PTZ, without an illuminator is a perfectly
good camera, and a probe that took setup down with it would make one missing feature into
no integration at all. #854 was exactly that, reported by three people: an RPC2 refusal of
the coaxial status stopped their AD410s ever finishing setup.

So each probe is driven twice over, once refusing and once not, and the refusal case
asserts three things: setup finished, that capability is off, and **the other capabilities
are untouched**. The last is the one a per-probe test would miss. These share a try block
and a sequence, so a handler that swallows too much turns one refusal into several
features quietly disappearing.

The client and coordinator surfaces the block touches were taken from it by walking its
AST rather than by reading it, so nothing it asks for is missing from the fake by
oversight.
"""

from types import SimpleNamespace

import pytest
from aiohttp import ClientResponseError

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua.client import DahuaClient
from custom_components.dahua.const import NUMBER, SELECT, UPDATE

# Every question setup asks, and the capability it decides. Taken from the source:
# each of these is one try block whose handler sets exactly this attribute.
PROBES = [
    ("async_get_coaxial_control_io_status", "_supports_coaxial_control", None),
    ("async_get_disarming_linkage", "_supports_disarming_linkage", None),
    ("async_get_event_notifications", "_supports_event_notifications", None),
    ("async_get_ptz_position", "_supports_ptz_position", None),
    ("async_probe_smart_motion_detection", "_supports_smart_motion_detection", None),
    ("async_probe_video_in_options", "_supports_day_night_color", None),
    ("async_get_video_widget", "_video_widget_fields", None),
    ("async_get_channel_title", "_supports_channel_title", None),
    ("async_get_lighting_v2", "_supports_lighting_v2", None),
    # Gated on a model name whitelist, which is the bug class #570, #676 and
    # #690 were all instances of. Named here so the probe actually runs.
    (
        "async_get_lighting_scheme",
        "_supports_lighting_scheme_illuminator",
        "IPC-COLOR4M-TZ",
    ),
    ("async_get_privacy_mode", "_supports_privacy_mode", None),
    # The device's cloud connection, which a VTO2000A refuses with a 500
    # while serving four other tables on the same request (#591).
    ("async_get_cloud_connection", "_supports_cloud_connection", None),
    ("async_get_cloud_upgrade_info", "_supports_cloud_upgrade", None),
    # A PTZ camera's AI tour plan (#1051). Judged on this channel's own row,
    # since the table is indexed by channel and one row of it can be null.
    ("async_get_intelli_tour", "_supports_intelli_tour", None),
    # The picture adjustments (#1006). This one was added without a probe at
    # all: the read sat in the poll's fan-out gated on nothing but the platform,
    # so a device that refuses the table failed every refresh. Listed here so it
    # inherits the three properties this file is about, which is exactly what it
    # did not have.
    ("async_get_video_color", "_video_color_fields", None),
    ("async_probe_video_in_options", "_image_option_fields", None),
    # The device's own processor and memory. Both are RPC2 only with no CGI
    # form, so a device with RPC2 switched off refuses them in a way none of the
    # others do -- with a RuntimeError, not a ClientResponseError -- which is
    # why that handler is broader than PROBE_FAILED. Listed here for the three
    # properties this file is about.
    ("async_get_system_load", "_supports_system_load", None),
    ("async_get_video_in_mode", "_supports_exposure_anti_flicker", None),
    (
        "async_get_exposure_anti_flicker_config",
        "_supports_exposure_anti_flicker",
        None,
    ),
    ("async_get_video_in_mode", "_supports_exposure_mode", None),
    ("async_get_exposure_anti_flicker_config", "_supports_exposure_mode", None),
    ("async_get_video_in_mode", "_supports_exposure_compensation", None),
    (
        "async_get_exposure_anti_flicker_config",
        "_supports_exposure_compensation",
        None,
    ),
]

# The probes whose capability is a set of field names rather than a bool, so
# "off" for them is an empty set. Only the picture controls: a device can
# serve any subset, and a single yes could not say which.
PROBE_SETS = {
    "_video_color_fields",
    "_image_option_fields",
    "_video_widget_fields",
}


# What setup asks the coordinator about itself. Off, so the fan-out afterwards is
# empty and each test is about the probe it names.
SELF_METHODS = (
    "is_doorbell",
    "is_flood_light",
    "is_nvr_channel",
    "supports_floodlightmode",
    "supports_infrared_light",
    "uses_rpc2_deterrence",
)

FLAGS = (
    "_supports_cloud_upgrade",
    "_supports_coaxial_control",
    "_supports_day_night_color",
    "_supports_disarming_linkage",
    "_supports_event_notifications",
    "_supports_intelli_tour",
    "_supports_floodlightmode",
    "_supports_lighting",
    "_supports_lighting_scheme_illuminator",
    "_supports_lighting_v2",
    "_supports_privacy_mode",
    "_supports_profile_mode",
    "_supports_ptz_position",
    "_supports_smart_motion_detection",
    "_supports_system_load",
    "_supports_exposure_compensation",
    "_supports_exposure_mode",
    "_video_color_fields",
    "_image_option_fields",
    "_video_widget_fields",
    "_supports_channel_title",
    "_supports_exposure_anti_flicker",
)


def _refused():
    """What a device that does not serve an endpoint answers with.

    An HTTP error response, which is what the handlers catch: they are typed
    `PROBE_REFUSED = (ClientResponseError, TimeoutError)` and
    `PROBE_FAILED = (ClientError, TimeoutError)`, not bare `Exception`. Raising
    something else here would escape to the outer handler and make every one of
    these report that a refusal stops setup, which is not what the code does.
    """
    return ClientResponseError(
        request_info=SimpleNamespace(real_url="http://10.0.0.5/cgi-bin/x.cgi"),
        history=(),
        status=400,
    )


class _Client:
    """Answers anything the initialisation asks, and refuses one thing.

    Generic rather than a list of methods, because a scan for `self.client.x()`
    call sites misses attributes that are read rather than called and methods
    reached any other way. Two CI runs went on finding one more of those, and the
    list was never going to be provably complete.

    Every name is still checked against the real `DahuaClient`, so a fake that
    answers something the client does not have fails here rather than passing.
    """

    use_rpc2 = False
    device_key = "10.0.0.5:80"

    # The few answers that have to be a particular shape rather than empty.
    SHAPED = {
        "get_max_extra_streams": 1,
        "get_software_version": {"version": "1.0"},
        "async_get_video_in_mode": {
            "table.VideoInMode[0].Config[0]": "0",
        },
        "async_get_exposure_anti_flicker_config": {
            "table.VideoInExposure[0][0].AntiFlicker": "0",
            "table.VideoInExposure[0][0].Mode": "0",
            "table.VideoInExposure[0][0].Compensation": "50",
        },
    }

    def __init__(self, refusing=None, model="IPC-HFW1234", refuse_on_call=None):
        self._refusing = refusing
        self._refuse_on_call = refuse_on_call
        self._calls_by_name = {}
        self.asked = []
        self.SHAPED = dict(self.SHAPED, get_device_type={"type": model})

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        assert hasattr(DahuaClient, name), (
            "setup asked the client for %s, which DahuaClient does not have" % name
        )

        async def call(*args, **kwargs):
            self.asked.append(name)
            call_number = self._calls_by_name.get(name, 0) + 1
            self._calls_by_name[name] = call_number
            if name == self._refusing and (
                self._refuse_on_call is None or call_number == self._refuse_on_call
            ):
                raise _refused()
            return self.SHAPED.get(name, {})

        return call


def _coordinator(
    hass,
    refusing=None,
    model="IPC-HFW1234",
    refuse_on_call=None,
):
    """A coordinator about to run its one-time initialisation.

    `refusing` names the one client call that fails. Everything else answers
    emptily, which is what a device that serves an endpoint and has nothing to
    report looks like.
    """
    client = _Client(refusing, model, refuse_on_call)

    c = object.__new__(DahuaDataUpdateCoordinator)
    c.hass = hass
    c.client = client
    c.initialized = False
    c._address = "10.0.0.5"
    c._channel = 0
    c._channel_number = 1
    c._serial_number = "SERIAL1"
    c._firmware_version = ""
    c._device_class = ""
    c._channel_model = None
    c._max_streams = 1
    c._alarm_output_slots = 0
    c._ivs_rules = []
    c._profile_mode = "0"
    c._preset_position = "0"
    c._camera_reboot_generation = 0
    c.machine_name = ""
    c.model = ""
    c.config_entry = SimpleNamespace(entry_id="e1")
    for flag in FLAGS:
        setattr(c, flag, frozenset() if flag in PROBE_SETS else False)
    for name in SELF_METHODS:
        setattr(c, name, lambda *a, **k: False)
    # True, or the probes gated on it never run and every assertion about them
    # passes because nothing happened. The coaxial one is gated this way and was
    # doing exactly that until a test asserted it had been asked.
    c._wanted_by = lambda *a, **k: True
    # The coaxial probe is gated on this too, and the model above has no siren,
    # security light or flood light that would make it True on its own.
    c.reads_coaxial_status = lambda: True
    c.channel_option = lambda key, default=None: default
    c.get_coaxial_status_channel = lambda: 0
    c.get_rpc2_coaxial_status_channel = lambda: 1
    c.read_profile_mode = lambda data: "0"
    c._note_probe_refusal = lambda *a, **k: None
    c._back_off_poll_interval = lambda n: None
    c._restore_poll_interval = lambda: None

    async def _nothing(*a, **k):
        return None

    c.async_start_event_listener = _nothing
    c.async_start_vto_event_listener = _nothing
    c.async_detect_lighting_support = _nothing
    c._async_probe_direct_deterrence = _nothing
    c._async_coaxial_status = _nothing
    c._async_fetch_privacy_mode = _nothing
    return c


# --- a device that answers everything ---------------------------------------


async def test_setup_finishes(hass):
    """The control. Every assertion below is about a run that completed, so a
    setup that fell over for its own reasons would make all of them vacuous."""
    coordinator = _coordinator(hass)

    await coordinator._async_update_data()

    assert coordinator.initialized is True


async def test_setup_only_runs_its_probes_once(hass):
    """`initialized` is what stops the whole block running on every poll. Asking a
    camera every capability question every thirty seconds is most of a poll
    budget spent on answers that do not change."""
    coordinator = _coordinator(hass)
    await coordinator._async_update_data()

    asked = []

    async def _record(*args, **kwargs):
        asked.append(1)
        return {}

    coordinator.client.async_get_privacy_mode = _record

    await coordinator._async_update_data()

    assert asked == [], "the capability probes ran again on the second poll"


async def test_exposure_compensation_probe_runs_for_number(hass):
    coordinator = _coordinator(hass)
    coordinator.client.SHAPED["async_get_exposure_anti_flicker_config"] = {
        "table.VideoInExposure[0][0].Compensation": "50",
    }

    await coordinator._async_update_data()

    assert coordinator.supports_exposure_compensation() is True
    assert "async_get_video_in_mode" in coordinator.client.asked
    assert "async_get_exposure_anti_flicker_config" in coordinator.client.asked


async def test_exposure_compensation_probe_runs_with_number_enabled(hass):
    coordinator = _coordinator(hass)
    coordinator._wanted_by = lambda *platforms: NUMBER in platforms
    coordinator.client.SHAPED["async_get_exposure_anti_flicker_config"] = {
        "table.VideoInExposure[0][0].Compensation": "50",
    }

    await coordinator._async_update_data()

    assert coordinator.supports_exposure_compensation() is True
    assert coordinator.client.asked.count("async_get_exposure_anti_flicker_config") == 2


async def test_exposure_mode_probe_uses_the_profile_aware_field(hass):
    coordinator = _coordinator(hass)
    coordinator.client.SHAPED["async_get_exposure_anti_flicker_config"] = {
        "table.VideoInExposure[0][0].Mode": "7",
    }

    await coordinator._async_update_data()

    assert coordinator.supports_exposure_mode() is True
    assert "async_get_video_in_mode" in coordinator.client.asked
    assert "async_get_exposure_anti_flicker_config" in coordinator.client.asked


async def test_exposure_mode_probe_is_gated_by_select(hass):
    coordinator = _coordinator(hass)
    coordinator._wanted_by = lambda *platforms: SELECT in platforms

    await coordinator._async_update_data()

    assert coordinator.supports_exposure_mode() is True
    assert "async_get_video_in_mode" in coordinator.client.asked
    assert "async_get_exposure_anti_flicker_config" in coordinator.client.asked


async def test_the_cloud_upgrade_probe_is_not_asked_without_the_update_platform(hass):
    """The record feeds only the informational update entity, so setup must not
    spend a read on a device that will never show one. The poll half of the same
    gate is pinned in test_poll_skips_unused.py; this is the setup half."""
    coordinator = _coordinator(hass)
    coordinator._wanted_by = lambda *platforms: UPDATE not in platforms

    await coordinator._async_update_data()

    assert "async_get_cloud_upgrade_info" not in coordinator.client.asked


# --- a capability that worked and then stopped -------------------------------


async def test_a_ptz_read_that_starts_failing_keeps_the_last_preset(hass):
    """The preset select reads `status.PresetID`, and a camera that refuses the read on
    one poll should not reset the select to "0".

    This is the second poll, not the probe: the probe decides whether the camera has PTZ
    at all, and this is what happens afterwards when a camera that said yes stops
    answering. Some firmware drops this API intermittently, and dropping the value with
    it would make the select flicker between the real preset and nothing.
    """
    coordinator = _coordinator(hass)
    await coordinator._async_update_data()
    coordinator.data = {"status.PresetID": "3"}

    coordinator.client._refusing = "async_get_ptz_position"
    result = await coordinator._async_update_data()

    assert (
        result.get("status.PresetID") == "3"
    ), "a refused read dropped the preset the select is showing"


async def test_a_ptz_read_that_fails_with_nothing_remembered_says_nothing(hass):
    """With no previous value there is nothing to carry, and inventing one would make
    the select claim a preset the camera never reported."""
    coordinator = _coordinator(hass)
    await coordinator._async_update_data()
    coordinator.data = {}

    coordinator.client._refusing = "async_get_ptz_position"
    result = await coordinator._async_update_data()

    assert "status.PresetID" not in result, result.get("status.PresetID")


async def test_a_refused_ptz_read_does_not_fail_the_poll(hass):
    """The whole point. This runs inside the fan-out that gathers every per-poll read,
    so an exception here would take the rest of the poll with it and leave every entity
    on the channel unavailable over one optional API."""
    coordinator = _coordinator(hass)
    await coordinator._async_update_data()

    coordinator.client._refusing = "async_get_ptz_position"
    result = await coordinator._async_update_data()

    assert isinstance(result, dict), "the poll did not complete"


# --- and one that refuses ---------------------------------------------------


@pytest.mark.parametrize("method, flag, model", PROBES)
async def test_every_probe_is_actually_asked(hass, method, flag, model):
    """The guard against the rest of this file passing for the wrong reason.

    Several probes are gated on `_wanted_by`, and with that answering no they
    never run at all: setup finishes, the capability is off, and every assertion
    below holds without the code under test having been reached. That is what was
    happening to the coaxial probe until this test existed.
    """
    coordinator = _coordinator(hass, model=model or "IPC-HFW1234")

    await coordinator._async_update_data()

    assert method in coordinator.client.asked, (
        "%s was never asked, so the tests about it prove nothing" % method
    )


@pytest.mark.parametrize("method, flag, model", PROBES)
async def test_a_refused_probe_does_not_stop_setup(hass, method, flag, model):
    """#854, generalised. Three people had AD410s that never finished setup
    because one RPC2 call was refused, and every one of these is the same shape."""
    coordinator = _coordinator(hass, refusing=method, model=model or "IPC-HFW1234")

    await coordinator._async_update_data()

    assert coordinator.initialized is True, (
        "a refused %s stopped the device finishing setup" % method
    )


@pytest.mark.parametrize("method, flag, model", PROBES)
async def test_a_refused_probe_turns_its_own_capability_off(hass, method, flag, model):
    coordinator = _coordinator(hass, refusing=method, model=model or "IPC-HFW1234")

    await coordinator._async_update_data()

    got = getattr(coordinator, flag)
    # `is False` for the bools rather than `== False`, which would also accept a
    # 0 or an empty string from a handler that had quietly started storing
    # something else. The picture adjustments are the one capability that is a
    # set of field names, so theirs is compared as an empty set.
    if flag in PROBE_SETS:
        assert got == frozenset()
    else:
        assert got is False


@pytest.mark.parametrize("method, flag, model", PROBES)
async def test_a_refused_probe_leaves_the_others_alone(hass, method, flag, model):
    """The one a per-probe test would miss. They share a sequence, so a handler
    that reaches too far turns one refusal into several features disappearing, and
    nothing about that is visible in a log.
    """
    answering = _coordinator(hass, model=model or "IPC-HFW1234")
    await answering._async_update_data()
    expected = {name: getattr(answering, name) for name in FLAGS if name != flag}

    exposure_probe_order = {
        "_supports_exposure_anti_flicker": 1,
        "_supports_exposure_mode": 2,
        "_supports_exposure_compensation": 3,
    }
    refusal_call = (
        exposure_probe_order.get(flag)
        if method
        in {
            "async_get_video_in_mode",
            "async_get_exposure_anti_flicker_config",
        }
        else None
    )
    refusing = _coordinator(
        hass,
        refusing=method,
        model=model or "IPC-HFW1234",
        refuse_on_call=refusal_call,
    )
    await refusing._async_update_data()

    got = {name: getattr(refusing, name) for name in FLAGS if name != flag}
    assert got == expected, "refusing %s also changed another capability" % method


async def test_a_coaxial_status_nothing_reads_is_not_asked_at_setup(hass):
    """A recorder without the deterrence opt-in has no entity that reads this
    status, and the poll never fetches it. Asking anyway cost a full timeout per
    setup on an NVR whose channels never answer `coaxialControlIO.cgi`.
    `test_every_probe_is_actually_asked` is the other half: with the rule True,
    the same fake is asked."""
    coordinator = _coordinator(hass)
    coordinator.reads_coaxial_status = lambda: False

    await coordinator._async_update_data()

    assert coordinator.initialized is True
    assert "async_get_coaxial_control_io_status" not in coordinator.client.asked
    assert coordinator._supports_coaxial_control is False


async def test_profile_schedule_is_learned_from_existing_video_in_mode_probe(hass):
    coordinator = _coordinator(hass)
    coordinator.client.SHAPED["async_get_video_in_mode"] = {
        "table.VideoInMode[0].Config[0]": "0",
        "table.VideoInMode[0].Config[1]": "1",
        "table.VideoInMode[0].Mode": "1",
        "table.VideoInMode[0].TimeSection[0][0]": "1 08:23:00-17:47:00",
    }
    await coordinator._async_probe_exposure_anti_flicker()
    assert coordinator.supports_profile_schedule() is True
    assert coordinator.client.asked.count("async_get_video_in_mode") == 1


async def test_unknown_schedule_shape_does_not_disable_profile_management(hass):
    coordinator = _coordinator(hass)
    coordinator.client.SHAPED["async_get_video_in_mode"] = {
        "table.VideoInMode[0].Config[0]": "0",
        "table.VideoInMode[0].Config[1]": "1",
        "table.VideoInMode[0].Mode": "1",
        "table.VideoInMode[0].TimeSection[0][0]": "7 08:23:00-17:47:00",
    }
    await coordinator._async_probe_exposure_anti_flicker()
    assert coordinator.supports_profile_management() is True
    assert coordinator.supports_profile_schedule() is False


# --- an optional table that is slow must not cost the entry ----------------
#
# @rroller's P1 on #1201. The Day/Night source probe reads VideoInDayNight,
# which is optional. `async_get_config` only swallows a ClientResponseError, so
# a timeout or a dropped connection came out of the probe and aborted
# initialisation: a device that set up perfectly well yesterday stopped,
# because a new optional read was slow, and every probe after it never ran.


def _day_night_capable(hass):
    """A coordinator whose channel has a Day/Night select at all.

    The VideoInDayNight probe is gated on that, so without this the probe
    under test never runs and the regression would pass vacuously.
    """
    coordinator = _coordinator(hass)
    coordinator.client.SHAPED = dict(
        coordinator.client.SHAPED,
        async_probe_video_in_options={"table.VideoInOptions[0].DayNightColor": "1"},
    )
    return coordinator


async def test_a_slow_day_night_table_does_not_abort_setup(hass):
    """The exact gate: a valid VideoInOptions answer, a timeout only for
    VideoInDayNight."""
    coordinator = _day_night_capable(hass)

    async def _times_out(*args, **kwargs):
        raise TimeoutError("VideoInDayNight did not answer")

    coordinator.client.async_probe_video_in_day_night = _times_out

    await coordinator._async_update_data()

    assert coordinator.initialized is True, "one slow optional table ended setup"


async def test_the_probes_after_the_day_night_table_still_run(hass):
    """The half a per-probe test would miss. The timeout used to take every
    later question with it."""
    coordinator = _day_night_capable(hass)

    async def _times_out(*args, **kwargs):
        raise TimeoutError("VideoInDayNight did not answer")

    coordinator.client.async_probe_video_in_day_night = _times_out

    await coordinator._async_update_data()

    assert "async_get_video_widget" in coordinator.client.asked
    assert "async_get_config" in coordinator.client.asked


async def test_a_slow_day_night_table_keeps_the_existing_read_route(hass):
    """Unanswered is not the same as answered no. The channel keeps reading
    VideoInOptions, which is what worked before this probe existed."""
    coordinator = _day_night_capable(hass)

    async def _times_out(*args, **kwargs):
        raise TimeoutError("VideoInDayNight did not answer")

    coordinator.client.async_probe_video_in_day_night = _times_out

    await coordinator._async_update_data()

    assert coordinator.reads_video_in_day_night() is False


# --- a Day/Night select whose capability arrives late ----------------------
#
# @rroller's second P2 on #1201, and it is the same bug #1194 reported reached
# by another road. The question of which table the select reads was asked only
# at setup, and only where the capability was already known. A VideoInOptions
# probe that times out leaves that capability off, so the question is skipped;
# the later retry turns the capability on and builds the select without ever
# asking, and nothing asks again, because a question never put is never
# recorded as unanswered. The select then reports the stale VideoInOptions
# `1`, which is Auto, for the life of the entry.
#
# Driven through the real poll rather than by calling the retry: the retry
# running at all depends on the setup timeout having been recorded, and that
# recording is half of what went wrong.


def _slow_then_answering(coordinator, answer):
    """A VideoInOptions probe that times out once and answers afterwards.

    A timeout, deliberately, not the shared `refusing` hook: that raises a
    `ClientResponseError`, which carries a status and so is the device
    answering. Only silence is asked again, which is the path under test.
    """
    calls = []

    async def probe(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("VideoInOptions did not answer")
        return answer

    coordinator.client.async_probe_video_in_options = probe
    return calls


def _recording(coordinator):
    """The real probe bookkeeping, which the shared harness stubs out.

    `_coordinator` replaces `_note_probe_refusal` with a no-op, so nothing is
    ever pending and the retry pass has nothing to do. Deleting the instance
    attribute puts the class's own method back.
    """
    del coordinator._note_probe_refusal
    return coordinator


def _late_day_night(hass, mode="BlackWhite"):
    """A channel whose Day/Night capability turns up on the second poll.

    The device has the preferred table all along and says `BlackWhite` in it.
    What it does not do is answer the VideoInOptions probe the first time.

    The poll's own VideoInOptions read answers `1` throughout, so the stale
    Auto is really in the data the select reads. Without that the regression
    would be "the select says nothing" rather than @jpeu77's "the select says
    Auto whatever I set", and the fix would be proved against an empty table.

    `mode=None` is the device answering the preferred table without this
    channel's row in it, which is the device saying no.
    """
    coordinator = _recording(_coordinator(hass))
    coordinator.client.SHAPED = dict(
        coordinator.client.SHAPED,
        async_get_video_in_options={"table.VideoInOptions[0].DayNightColor": "1"},
        async_probe_video_in_day_night=(
            {"table.VideoInDayNight[1][2].Mode": "Color"}
            if mode is None
            else {"table.VideoInDayNight[0][2].Mode": mode}
        ),
    )
    _slow_then_answering(coordinator, {"table.VideoInOptions[0].DayNightColor": "1"})
    return coordinator


async def test_a_late_day_night_capability_is_still_discovered(hass):
    """The control. Everything below is about a capability that did turn up, so
    a retry that never ran would make all of it vacuous."""
    coordinator = _late_day_night(hass)

    await coordinator._async_update_data()
    assert coordinator._supports_day_night_color is False, "the setup probe answered"
    assert coordinator.probes_that_did_not_answer() == {"day_night_color"}

    await coordinator._async_update_data()

    assert coordinator._supports_day_night_color is True


async def test_a_late_day_night_capability_learns_which_table_it_reads(hass):
    """⭐ The regression. The select exists from the second poll, and it must
    read the table the write goes to rather than the stale VideoInOptions row."""
    coordinator = _late_day_night(hass)

    await coordinator._async_update_data()
    coordinator.data = await coordinator._async_update_data()

    assert coordinator.reads_video_in_day_night() is True
    assert coordinator.get_day_night_color() == "BlackWhite", (
        "the select reports %s, which is the stale VideoInOptions value"
        % coordinator.get_day_night_color()
    )


async def test_the_late_poll_already_carries_the_table_it_just_chose(hass):
    """One poll, not two. The retry runs before the fan-out, so the table it
    chose is read on the same cycle and the select is never briefly unknown."""
    coordinator = _late_day_night(hass)

    await coordinator._async_update_data()
    result = await coordinator._async_update_data()

    assert result.get("table.VideoInDayNight[0][2].Mode") == "BlackWhite"


async def test_a_late_day_night_capability_asks_nothing_without_the_select(hass):
    """The question is only meaningful where the select exists. An entry with
    selects switched off must not pay a read for an entity it will not create."""
    coordinator = _late_day_night(hass)
    coordinator._wanted_by = lambda *platforms: SELECT not in platforms

    await coordinator._async_update_data()
    await coordinator._async_update_data()

    assert coordinator._supports_day_night_color is True, "the retry did not run"
    assert "async_probe_video_in_day_night" not in coordinator.client.asked


async def test_a_table_without_this_channel_leaves_the_late_select_alone(hass):
    """A device that answers the preferred table without this channel's row has
    answered no, and the channel keeps the route that works."""
    coordinator = _late_day_night(hass, mode=None)

    await coordinator._async_update_data()
    coordinator.data = await coordinator._async_update_data()

    assert "async_probe_video_in_day_night" in coordinator.client.asked
    assert coordinator.reads_video_in_day_night() is False
    assert coordinator.get_day_night_color() == "Auto"


async def test_a_slow_source_probe_after_a_late_capability_is_asked_again(hass):
    """Containment, kept. The chained probe is as optional as the setup one: a
    timeout must cost the poll nothing, must leave the channel on the route that
    works, and must be asked again under its own name."""
    coordinator = _late_day_night(hass)
    answers = []

    async def probe(*args, **kwargs):
        answers.append(1)
        if len(answers) == 1:
            raise TimeoutError("VideoInDayNight did not answer")
        return {"table.VideoInDayNight[0][2].Mode": "BlackWhite"}

    coordinator.client.async_probe_video_in_day_night = probe

    await coordinator._async_update_data()
    coordinator.data = await coordinator._async_update_data()

    assert coordinator.reads_video_in_day_night() is False
    assert coordinator.get_day_night_color() == "Auto"
    assert coordinator.probes_that_did_not_answer() == {"video_in_day_night"}

    coordinator.data = await coordinator._async_update_data()

    assert coordinator.reads_video_in_day_night() is True
    assert coordinator.get_day_night_color() == "BlackWhite"


# --- the doorbell chime (#1258) ---------------------------------------------
#
# Not a row in PROBES: that table drives every probe with `is_doorbell` off,
# and this one asks only a doorbell, so a row there would pass without the
# read ever being made.

CHIME_READ = "async_get_external_doorbell"


async def test_a_doorbell_is_asked_for_its_chime_at_setup(hass):
    coordinator = _coordinator(hass)
    coordinator.is_doorbell = lambda *a, **k: True
    coordinator.client.SHAPED[CHIME_READ] = {"table.ExternalDoorBell.Type": "1"}

    await coordinator._async_update_data()

    assert coordinator.initialized is True
    assert coordinator.supports_doorbell_chime() is True


async def test_a_doorbell_that_refuses_the_chime_still_finishes_setup(hass):
    coordinator = _coordinator(hass, refusing=CHIME_READ)
    coordinator.is_doorbell = lambda *a, **k: True

    await coordinator._async_update_data()

    assert coordinator.initialized is True
    assert coordinator.supports_doorbell_chime() is False
    assert CHIME_READ in coordinator.client.asked


async def test_a_camera_is_not_asked_for_a_chime_at_setup(hass):
    coordinator = _coordinator(hass)

    await coordinator._async_update_data()

    assert CHIME_READ not in coordinator.client.asked


# --- asked of a recorder and of nothing else ---------------------------------


@pytest.mark.parametrize("device_class, has_it", [("NVR", True), ("IPC", False)])
async def test_only_a_recorder_is_asked_for_its_h265_auto_switch(
    hass, device_class, has_it
):
    """Setup is what asks, so a probe nothing calls would leave every recorder
    without the switch while the probe's own tests went on passing."""
    coordinator = _coordinator(hass)
    coordinator.client.SHAPED["async_get_device_class"] = device_class
    coordinator.client.SHAPED["async_get_sync_locality"] = {
        "table.SyncLocalityConfig.H265Enable": "true"
    }

    await coordinator._async_update_data()

    assert ("async_get_sync_locality" in coordinator.client.asked) is has_it
    assert coordinator.supports_h265_auto_switch() is has_it


async def test_a_refused_h265_auto_switch_does_not_stop_setup(hass):
    coordinator = _coordinator(hass, refusing="async_get_sync_locality")
    coordinator.client.SHAPED["async_get_device_class"] = "NVR"

    await coordinator._async_update_data()

    assert "async_get_sync_locality" in coordinator.client.asked
    assert coordinator.initialized is True
    assert coordinator.supports_h265_auto_switch() is False
