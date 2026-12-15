"""Under Smart Dual Light the infrared row is a stored value, not a control.

A dual-light camera has a setting, `LightingScheme`, that says which emitter it
may use. `AIMode` is what its web page calls Smart Dual Light, and it is what
these cameras ship on: the camera runs the infrared emitter itself and brings
the white one in when it recognises something.

Measured by @kmich in #1094, in the dark, on an IPC-HDW2549TM-S-IL-0280B
(2.880) and a DH-IPC-HDW3549H-AS-PV (3.140), judged on the sensor's gain and
the brightness of a snapshot rather than on anything the camera reported
about its lights:

    LightingScheme=InfraredMode
        Lighting_V2[0][0][0] Off          gain 96   luma  41.86
        Lighting_V2[0][0][0] Manual/100   gain 30   luma 106.36     <- driven

    LightingScheme=AIMode
        baseline (Auto/50)                gain 38   luma 102.26
        Off, Manual/20, Manual/100        each 200 'OK'
                                          each read back exactly as written
                                          gain 38, luma 102.12 to 102.26

So the write is accepted, stored and read back, and the emitter does not move.
That defeats the check `async_write_infrared_mode` makes after a write, which
compares the mode read back against the mode asked for and finds them equal.
What a press did before this file existed, on that camera:

    Lighting[0][0].Mode=Manual        OK, and Lighting_V2 does not follow
        -> v1 remembered as "accepted and ignored"
    Lighting_V2[0][0][0].Mode=Manual  OK, reads back Manual
        -> reported as a success, entity on, nothing lit

There is no reading to catch that afterwards, so it is asked about first, from
the scenes the poll already holds.

**What is not claimed.** Only `AIMode` was measured. `WhiteMode` very probably
holds the infrared emitter off too, and it is deliberately not treated as
holding until somebody measures it. And a channel whose scenes are not in the
poll (the Illumination mode select is what reads them) behaves as it did.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.dahua import refusals
from custom_components.dahua.coordinator import DahuaDataUpdateCoordinator
from custom_components.dahua.infrared import (
    SCHEMES_HOLDING_INFRARED,
    async_write_infrared_mode,
    scheme_holding_infrared,
)
from custom_components.dahua.light import DahuaInfraredLight
from custom_components.dahua.select import DahuaInfraredModeSelect

from .test_light import _Coordinator, _light
from .test_the_v1_lighting_table_can_be_a_decoy import (
    _Device,
    _coordinator,
    _response_error,
    _rows,
    _v1_refused,
    _v2_refused,
)

TRANSLATIONS = Path("custom_components/dahua/translations")
KEY = "infrared_held_by_lighting_scheme"
TAKEN = "infrared_taken_by_lighting_scheme"


def _scheme(channel, profile, mode):
    return {
        "table.LightingScheme[{0}][{1}].LightingMode".format(channel, profile): mode
    }


# --- which modes hold the emitter ------------------------------------------------


def test_smart_dual_light_holds_it():
    assert scheme_holding_infrared(_scheme(0, 0, "AIMode"), 0, 0) == "AIMode"


def test_infrared_mode_does_not():
    """The mode in which the same write was measured to drive the emitter."""
    assert scheme_holding_infrared(_scheme(0, 0, "InfraredMode"), 0, 0) is None


@pytest.mark.parametrize("mode", ["WhiteMode", "SomeFutureMode", ""])
def test_a_mode_nobody_measured_is_not_assumed_to(mode):
    """The opposite default to the white light's, on purpose.

    Withdrawing a control on a guess is how a camera that works today stops
    working, and the only mode with a measurement behind it is `AIMode`.
    """
    assert scheme_holding_infrared(_scheme(0, 0, mode), 0, 0) is None
    assert SCHEMES_HOLDING_INFRARED == ("AIMode",)


@pytest.mark.parametrize("data", [{}, None])
def test_a_camera_with_no_scheme_is_not_held(data):
    """Every camera older than the table, and every channel not polled for it."""
    assert scheme_holding_infrared(data, 0, 0) is None


def test_another_channels_scheme_is_not_borrowed():
    assert scheme_holding_infrared(_scheme(0, 0, "AIMode"), 4, 0) is None


def test_another_profiles_scheme_is_not_borrowed():
    """Each profile carries its own mode, and the write addresses one of them."""
    assert scheme_holding_infrared(_scheme(0, 0, "AIMode"), 0, 1) is None


# --- the press ------------------------------------------------------------------


def _held(channel=0, profile="0", polled="AIMode", fresh="AIMode"):
    """A dual-light channel: an infrared row in Lighting_V2, and its scenes polled.

    `fresh` is what the camera answers when it is asked again. An exception
    models a read that fails.
    """
    coordinator = _Coordinator(channel=channel, profile_mode=profile)
    coordinator.infrared_v2_row = (profile, 0, "MiddleLight")
    if polled is not None:
        coordinator.data.update(_scheme(channel, profile, polled))
    read = AsyncMock()
    if isinstance(fresh, Exception):
        read.side_effect = fresh
    else:
        read.return_value = _scheme(channel, profile, fresh)
    coordinator.client.async_get_channel_lighting_scheme = read

    async def refresh():
        """The poll after a write publishes what the camera says now."""
        coordinator.refreshed += 1
        if polled is not None and not isinstance(fresh, Exception):
            coordinator.data.update(_scheme(channel, profile, fresh))

    coordinator.async_refresh = refresh
    return coordinator


def _nothing_was_sent(coordinator):
    return coordinator.client.v1 == [] and coordinator.client.v2_modes == []


@pytest.mark.parametrize("enabled,wanted", [(True, "Manual"), (False, "Off")])
async def test_a_press_under_smart_dual_light_sends_nothing_and_says_why(
    enabled, wanted
):
    """Both directions were measured to do nothing, so both are refused."""
    coordinator = _held()
    light = _light(DahuaInfraredLight, coordinator)

    with pytest.raises(HomeAssistantError) as caught:
        if enabled:
            await light.async_turn_on()
        else:
            await light.async_turn_off()

    assert caught.value.translation_key == KEY
    assert caught.value.translation_placeholders == {
        "device": "Front Door",
        "wanted": wanted,
        "scheme": "AIMode",
    }
    assert _nothing_was_sent(coordinator)
    assert coordinator.refreshed == 0


async def test_neither_table_is_condemned_for_it():
    """The tables work, under another mode. A refusal learnt here would outlive
    its cause: it lasts until reload, and the mode can be changed in a click.

    This is also the proof that the old sequence no longer runs. It condemned
    v1 on every such press, because the v1 write really is ignored there.
    """
    coordinator = _held()

    with pytest.raises(HomeAssistantError):
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert not refusals.is_refused(coordinator, refusals.INFRARED_V1)
    assert not refusals.is_refused(coordinator, refusals.INFRARED_V2)


async def test_the_mode_select_is_refused_the_same_way():
    """One function writes for the light, the select and the service."""
    coordinator = _held()
    select = _light(DahuaInfraredModeSelect, coordinator)

    with pytest.raises(HomeAssistantError) as caught:
        await select.async_select_option("off")

    assert caught.value.translation_key == KEY
    assert _nothing_was_sent(coordinator)


async def test_handing_the_light_back_to_the_camera_is_still_sent():
    """`Auto` asks for what the camera is already doing, so it claims nothing
    false, and it is how a stored `Manual` is cleared without leaving the mode."""
    coordinator = _held()

    await async_write_infrared_mode(coordinator, "Auto", 50)

    assert [sent[1] for sent in coordinator.client.v1] == ["Auto"]
    coordinator.client.async_get_channel_lighting_scheme.assert_not_awaited()


# --- a refusal is not given on the poll's word alone -------------------------------


async def test_a_mode_changed_since_the_poll_lets_the_press_through():
    """The poll is up to two minutes old and the mode can be changed in the
    camera's own page. Somebody who has just switched to Infrared and pressed
    again must not be told the camera is still where they left it."""
    coordinator = _held(polled="AIMode", fresh="InfraredMode")

    await async_write_infrared_mode(coordinator, "Manual", 100)

    coordinator.client.async_get_channel_lighting_scheme.assert_awaited_once_with(0)
    assert [sent[1] for sent in coordinator.client.v1] == ["Manual"]


async def test_a_second_read_that_fails_leaves_the_polled_answer_standing():
    """It is the only evidence there is, and it says the write would do nothing."""
    coordinator = _held(fresh=TimeoutError())

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert caught.value.translation_key == KEY
    assert _nothing_was_sent(coordinator)


@pytest.mark.parametrize("polled", ["InfraredMode", "WhiteMode", None])
async def test_a_press_that_is_not_held_costs_no_extra_request(polled):
    """Every camera that works today sends exactly what it always did."""
    coordinator = _held(polled=polled, fresh=polled)

    await async_write_infrared_mode(coordinator, "Manual", 100)

    coordinator.client.async_get_channel_lighting_scheme.assert_not_awaited()
    assert [sent[1] for sent in coordinator.client.v1] == ["Manual"]


async def test_a_channel_with_no_lighting_v2_row_is_never_asked():
    """The measurement is of the Lighting_V2 row. A channel that has only the
    v1 table keeps its old path whatever a scheme table says beside it."""
    coordinator = _held()
    coordinator.infrared_v2_row = None

    await async_write_infrared_mode(coordinator, "Manual", 100)

    coordinator.client.async_get_channel_lighting_scheme.assert_not_awaited()
    assert [sent[1] for sent in coordinator.client.v1] == ["Manual"]


async def test_the_profile_asked_about_is_the_row_being_written():
    """Smart Dual Light on the day profile says nothing about a night row."""
    coordinator = _held(profile="1", polled=None)
    coordinator.data.update(_scheme(0, 0, "AIMode"))
    coordinator.data.update(_scheme(0, 1, "InfraredMode"))

    await async_write_infrared_mode(coordinator, "Manual", 100)

    coordinator.client.async_get_channel_lighting_scheme.assert_not_awaited()
    assert [sent[1] for sent in coordinator.client.v1] == ["Manual"]


async def test_a_row_on_a_later_profile_is_held_by_that_profiles_mode():
    """The other direction, and the shape @kmich's DH-IPC-HDW3549H-AS-PV has:
    profile 2 is the live one, and `LightingScheme[0][2]` is what was set."""
    coordinator = _held(profile="2")
    coordinator.data.update(_scheme(0, 0, "InfraredMode"))

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Off", 100)

    assert caught.value.translation_key == KEY
    assert _nothing_was_sent(coordinator)


# --- the mode changed after the poll ------------------------------------------------
#
# Found by @rroller in review: the gate above is answered from the last poll, so
# a camera put into Smart Dual Light since then passes it. These run the real
# coordinator's reads against a device that stores writes and drives nothing.


class _DualLight(_Device):
    """`_Device` with a `LightingScheme`, whose read may fail."""

    def __init__(self, scheme, **kwargs):
        super().__init__(_rows(v1_modes=("Off",), v2_modes=("Off",)), **kwargs)
        self.data.update(_scheme(0, 0, scheme))
        self.scheme_reads = 0
        self.scheme_raises = None
        self.scheme_omits = set()
        self.v1_raises = None

    def switch_to(self, scheme):
        """Somebody changes it in the camera's own web page."""
        self.data.update(_scheme(0, 0, scheme))

    async def async_set_lighting_v1_mode(self, *args):
        if self.v1_raises is not None:
            self.v1_writes.append(args)
            raise self.v1_raises
        await super().async_set_lighting_v1_mode(*args)

    async def async_get_channel_lighting_scheme(self, channel):
        self.scheme_reads += 1
        if self.scheme_raises is not None:
            raise self.scheme_raises
        return {
            key: value
            for key, value in self.data.items()
            if key.startswith("table.LightingScheme[%d][" % channel)
            and not any(
                key.startswith("table.LightingScheme[%d][%s]" % (channel, profile))
                for profile in self.scheme_omits
            )
        }


def _polled(device, **kwargs):
    """The real coordinator, holding what `device` says now, whose refresh also
    runs the real read of the illumination modes, as the poll does."""
    coordinator = _coordinator(device, **kwargs)
    lighting = coordinator.async_refresh

    async def refresh():
        await lighting()
        if coordinator.last_update_success:
            scenes = await coordinator._async_fetch_channel_lighting_scheme()
            # Replaced, as the poll does, so a profile left out is gone.
            for key in [k for k in coordinator.data if "LightingScheme[" in k]:
                del coordinator.data[key]
            coordinator.data.update(scenes)

    coordinator.async_refresh = refresh
    return coordinator


@pytest.mark.parametrize("linked", [False, True])
async def test_smart_dual_light_set_since_the_poll_is_not_a_success(linked):
    """Both shapes: a v1 write the v2 row does not follow, and one it does, where
    the first readback already agrees."""
    device = _DualLight("InfraredMode", linked=linked)
    coordinator = _polled(device)
    device.switch_to("AIMode")

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert caught.value.translation_key == TAKEN
    assert caught.value.translation_placeholders == {
        "device": "Driveway",
        "wanted": "Manual",
        "scheme": "AIMode",
    }
    assert len(device.v1_writes) == 1
    assert device.v2_writes == [], "the second table would be ignored as well"
    assert not _v1_refused(coordinator)
    assert not _v2_refused(coordinator)
    assert device.scheme_reads == 1, "the poll's own read, and no other"


async def test_it_is_caught_on_the_last_path_too():
    """With v1 already known to be ignored, v2 stores the write and agrees."""
    device = _DualLight("InfraredMode")
    coordinator = _polled(device)
    refusals.remember(coordinator, refusals.INFRARED_V1, "ignored")
    device.switch_to("AIMode")

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert caught.value.translation_key == TAKEN
    assert len(device.v2_writes) == 1
    assert not _v2_refused(coordinator)


async def test_a_camera_still_in_infrared_mode_learns_and_falls_back():
    """The control for the two above: the same press, with nothing switched."""
    device = _DualLight("InfraredMode")
    coordinator = _polled(device)

    await async_write_infrared_mode(coordinator, "Manual", 100)

    assert len(device.v2_writes) == 1
    assert _v1_refused(coordinator)


async def test_handing_it_back_after_the_switch_is_sent_and_teaches_nothing():
    """`Auto` is still sent, and v1 ignoring it there is not held against v1."""
    device = _DualLight("InfraredMode")
    coordinator = _polled(device)
    device.switch_to("AIMode")

    await async_write_infrared_mode(coordinator, "Auto", 50)

    assert device.data["table.Lighting_V2[0][0][0].Mode"] == "Auto"
    assert not _v1_refused(coordinator)


async def test_a_refresh_that_could_not_read_the_mode_teaches_nothing():
    """The poll carries the previous modes when that read fails, so they say
    Infrared whatever the camera is in now. The write goes on to the next table,
    and v1 is not condemned until reload on a mode nobody read."""
    device = _DualLight("InfraredMode")
    coordinator = _polled(device)
    device.switch_to("AIMode")
    device.scheme_raises = TimeoutError()

    await async_write_infrared_mode(coordinator, "Manual", 100)

    assert len(device.v2_writes) == 1
    assert not _v1_refused(coordinator)

    device.scheme_raises = None
    await coordinator.async_refresh()
    assert coordinator.lighting_scheme_is_current(), "one bad read does not stick"


@pytest.mark.parametrize("refresh_fails", [False, True])
async def test_an_old_smart_dual_light_is_not_held_after_a_write(refresh_fails):
    """The other direction. The poll says Smart Dual Light, the camera has left
    it, and the read before the write says so. If the refresh afterwards cannot
    read the mode again, `data` still holds the old one, and refusing on that
    would name a mode the camera was just seen not to be in."""
    device = _DualLight("AIMode", linked=True)
    coordinator = _polled(device, refresh_fails=refresh_fails)
    device.switch_to("InfraredMode")
    read = device.async_get_channel_lighting_scheme

    async def once(channel):
        answer = await read(channel)
        device.scheme_raises = TimeoutError()
        return answer

    device.async_get_channel_lighting_scheme = once

    await async_write_infrared_mode(coordinator, "Manual", 100)

    assert len(device.v1_writes) == 1
    assert device.data["table.Lighting_V2[0][0][0].Mode"] == "Manual"


# --- a write refused outright ------------------------------------------------------
#
# The second half of @rroller's finding. A 403 never reaches the refresh above,
# so v1 was remembered as refused before anyone had asked which mode the camera
# was in, and stayed refused after it was put back.


@pytest.mark.parametrize("wanted", ["Manual", "Off"])
async def test_a_refusal_under_smart_dual_light_is_not_held_against_the_path(wanted):
    device = _DualLight("InfraredMode")
    coordinator = _polled(device)
    device.switch_to("AIMode")
    device.v1_raises = _response_error(403, "Forbidden")

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, wanted, 100)

    assert caught.value.translation_key == TAKEN
    assert caught.value.translation_placeholders["scheme"] == "AIMode"
    assert device.v2_writes == []
    assert not _v1_refused(coordinator)
    assert not _v2_refused(coordinator)

    device.switch_to("InfraredMode")
    device.v1_raises = None
    device.linked = True
    device.v1_writes.clear()
    await coordinator.async_refresh()
    await async_write_infrared_mode(coordinator, wanted, 100)

    assert len(device.v1_writes) == 1, "the path is tried again once the mode is back"


async def test_the_last_path_refused_is_not_held_against_it_either():
    device = _DualLight("InfraredMode", v2_write_raises=_response_error(403, "No"))
    coordinator = _polled(device)
    refusals.remember(coordinator, refusals.INFRARED_V1, "ignored")
    device.switch_to("AIMode")

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert caught.value.translation_key == TAKEN
    assert not _v2_refused(coordinator)


async def test_a_refusal_in_infrared_mode_is_still_learnt():
    """The control: the path really is refused, and is not asked again."""
    device = _DualLight("InfraredMode")
    coordinator = _polled(device)
    device.v1_raises = _response_error(403, "Forbidden")

    await async_write_infrared_mode(coordinator, "Manual", 100)

    assert _v1_refused(coordinator)
    assert len(device.v2_writes) == 1


async def test_a_refusal_with_the_mode_unreadable_moves_on_and_teaches_nothing():
    device = _DualLight("InfraredMode")
    coordinator = _polled(device)
    device.v1_raises = _response_error(403, "Forbidden")
    device.scheme_raises = TimeoutError()

    await async_write_infrared_mode(coordinator, "Manual", 100)

    assert not _v1_refused(coordinator)
    assert len(device.v2_writes) == 1


async def test_handing_it_back_is_refused_and_teaches_nothing():
    """`Auto` is not stopped by the mode, so it goes on to the next table."""
    device = _DualLight("InfraredMode")
    coordinator = _polled(device)
    device.switch_to("AIMode")
    device.v1_raises = _response_error(403, "Forbidden")

    await async_write_infrared_mode(coordinator, "Auto", 50)

    assert not _v1_refused(coordinator)
    assert device.data["table.Lighting_V2[0][0][0].Mode"] == "Auto"


async def test_a_refusal_on_a_camera_with_no_mode_costs_no_read():
    device = _DualLight("InfraredMode")
    del device.data["table.LightingScheme[0][0].LightingMode"]
    coordinator = _coordinator(device)
    device.v1_raises = _response_error(403, "Forbidden")

    await async_write_infrared_mode(coordinator, "Manual", 100)

    assert device.scheme_reads == 0
    assert _v1_refused(coordinator)


# --- a reply that leaves the profile out ---------------------------------------------
#
# Found by @rroller in review. The client accepts a list that stops short, so the
# read succeeds and says nothing about the profile being written. That was taken
# for "no mode holds it", and both paths were remembered as refused until reload.


def _night(polled="InfraredMode", **kwargs):
    """A camera on its Night profile, whose poll reported both profiles' modes."""
    device = _DualLight("InfraredMode", **kwargs)
    device.data.update(
        {
            key.replace("[0][0]", "[0][1]", 1): value
            for key, value in list(device.data.items())
            if key.startswith("table.Lighting_V2[0][0]")
        }
    )
    device.data["table.Lighting[0][1].Mode"] = "Off"
    device.data.update(_scheme(0, 1, polled))
    return device


async def test_a_reply_without_the_profile_does_not_block_the_light_until_reload():
    device = _night(v2_write_raises=_response_error(403, "No"))
    coordinator = _polled(device, profile="1")
    device.v1_raises = _response_error(403, "Forbidden")
    device.scheme_omits = {1}

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert caught.value.translation_key == "infrared_write_refused"
    assert device.scheme_reads == 2, "asked about each refusal"
    assert not _v1_refused(coordinator)
    assert not _v2_refused(coordinator)

    device.scheme_omits = set()
    device.v1_raises = device.v2_write_raises = None
    await async_write_infrared_mode(coordinator, "Manual", 100)
    assert device.data["table.Lighting_V2[0][1][0].Mode"] == "Manual"


async def test_the_same_refusals_are_learnt_when_the_reply_has_the_profile():
    """The control: only the missing profile is what stopped it being learnt."""
    device = _night(v2_write_raises=_response_error(403, "No"))
    coordinator = _polled(device, profile="1")
    device.v1_raises = _response_error(403, "Forbidden")

    with pytest.raises(HomeAssistantError):
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert _v1_refused(coordinator)
    assert _v2_refused(coordinator)


async def test_a_profile_the_poll_had_already_left_out_is_asked_about_too():
    """The short reply can be the poll's, before the press."""
    device = _night()
    device.scheme_omits = {1}
    coordinator = _polled(device, profile="1")
    await coordinator.async_refresh()
    device.v1_raises = _response_error(403, "Forbidden")

    await async_write_infrared_mode(coordinator, "Manual", 100)

    assert len(device.v2_writes) == 1
    assert not _v1_refused(coordinator)


async def test_an_ignored_write_is_not_learnt_when_the_refresh_left_it_out():
    """No refusal here: v1 stores the write and moves nothing, and the refresh
    that shows it does not say whether the camera has taken the light."""
    device = _night()
    coordinator = _polled(device, profile="1")
    device.switch_to("AIMode")
    device.scheme_omits = {1}

    await async_write_infrared_mode(coordinator, "Manual", 100)

    assert len(device.v2_writes) == 1
    assert not _v1_refused(coordinator)


async def test_a_second_read_without_the_profile_leaves_the_polled_answer_standing():
    """Not "the camera has left Smart Dual Light": it did not say."""
    device = _night(polled="AIMode")
    coordinator = _polled(device, profile="1")
    device.scheme_omits = {1}

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert caught.value.translation_key == KEY
    assert device.v1_writes == device.v2_writes == []


# --- a camera that switches between Day and Night by itself (#1230) ------------------
#
# Both profiles' rows are written there, so either one's mode can be why.


def _switching(day, night, **kwargs):
    device = _night(polled=night, **kwargs)
    device.switch_to(day)
    coordinator = _polled(device, profile="0")
    coordinator._profile_switches_by_itself = True
    return device, coordinator


async def test_a_refusal_is_not_learnt_while_the_day_profile_holds_the_light():
    device, coordinator = _switching(
        "AIMode", "InfraredMode", v2_write_raises=_response_error(403, "No")
    )

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert caught.value.translation_key == TAKEN
    assert not _v2_refused(coordinator)


async def test_a_refusal_is_not_learnt_when_the_reply_leaves_out_the_day_profile():
    device, coordinator = _switching(
        "InfraredMode", "InfraredMode", v2_write_raises=_response_error(403, "No")
    )
    device.scheme_omits = {0}

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert caught.value.translation_key == "infrared_write_refused"
    assert not _v2_refused(coordinator)


@pytest.mark.parametrize("scheme_changed_since_poll", [False, True])
@pytest.mark.parametrize("wanted", ["Manual", "Off"])
async def test_day_in_smart_dual_light_reports_partial_change(
    scheme_changed_since_poll, wanted
):
    """Both profiles can echo the write even though Day still holds the emitter."""
    polled_day = "InfraredMode" if scheme_changed_since_poll else "AIMode"
    device, coordinator = _switching(polled_day, "InfraredMode")
    if scheme_changed_since_poll:
        device.switch_to("AIMode")
    starting_mode = "Off" if wanted == "Manual" else "Manual"
    day = "table.Lighting_V2[0][0][0].Mode"
    night = "table.Lighting_V2[0][1][0].Mode"
    for data in (device.data, coordinator.data):
        data[day] = data[night] = starting_mode

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, wanted, 100)

    assert caught.value.translation_key == "infrared_profile_held_by_lighting_scheme"
    assert caught.value.translation_placeholders == {
        "device": "Driveway",
        "wanted": wanted,
        "scheme": "AIMode",
    }
    assert device.v2_writes == [
        (0, wanted, 100, "1", 0, "MiddleLight"),
        (0, wanted, 100, "0", 0, "MiddleLight"),
    ]
    assert device.data[day] == device.data[night] == wanted
    assert not _v2_refused(coordinator)


async def test_night_in_smart_dual_light_is_refused_before_anything_is_sent():
    device, coordinator = _switching("InfraredMode", "AIMode")

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Manual", 100)

    assert caught.value.translation_key == KEY
    assert device.v2_writes == []


# --- what the entity reports ------------------------------------------------------


def _real(channel, profile, mode, scheme, v2=True):
    """The real coordinator over the keys a device serves."""
    coordinator = object.__new__(DahuaDataUpdateCoordinator)
    coordinator._channel = channel
    coordinator._profile_mode = profile
    data = {}
    if v2:
        base = "table.Lighting_V2[{0}][{1}][0].".format(channel, profile)
        data[base + "LightType"] = "InfraredLight"
        data[base + "Mode"] = mode
        data[base + "MiddleLight[0].Light"] = "100"
    else:
        base = "table.Lighting[{0}][{1}].".format(channel, profile)
        data[base + "Mode"] = mode
        data[base + "MiddleLight[0].Light"] = "100"
    if scheme is not None:
        data.update(_scheme(channel, profile, scheme))
    coordinator.data = data
    return coordinator


def test_a_stored_manual_is_not_reported_on_under_smart_dual_light():
    """The state that read as a working light: `Manual` stored, read back, and
    the camera deciding the emitter regardless."""
    coordinator = _real(0, "0", "Manual", "AIMode")

    assert coordinator.get_infrared_mode() == "Manual", "the row is still shown"
    assert coordinator.is_infrared_light_on() is False


@pytest.mark.parametrize("scheme", ["InfraredMode", "WhiteMode", None])
def test_manual_is_on_wherever_the_emitter_is_not_held(scheme):
    assert _real(0, "0", "Manual", scheme).is_infrared_light_on() is True


@pytest.mark.parametrize("mode", ["Auto", "Off", "ZoomPrio", ""])
def test_any_other_mode_is_off_as_before(mode):
    assert _real(0, "0", mode, "InfraredMode").is_infrared_light_on() is False


def test_a_v1_only_channel_is_judged_on_its_mode_alone():
    coordinator = _real(3, "0", "Manual", "AIMode", v2=False)

    assert coordinator.get_infrared_v2_row() is None
    assert coordinator.is_infrared_light_on() is True


# --- the message ------------------------------------------------------------------


@pytest.mark.parametrize("key", [KEY, TAKEN])
@pytest.mark.parametrize("language", ["en", "es"])
def test_the_message_names_the_device_the_mode_and_what_was_asked(language, key):
    strings = json.loads((TRANSLATIONS / (language + ".json")).read_text("utf-8"))
    message = strings["exceptions"][key]["message"]

    for placeholder in ("{device}", "{wanted}", "{scheme}"):
        assert placeholder in message


@pytest.mark.parametrize("key", [KEY, TAKEN])
def test_the_english_message_names_the_control_by_its_own_label(key):
    """It tells the user to use a control, so it has to call it what the
    interface calls it, and name the option that works by its own label too."""
    strings = json.loads((TRANSLATIONS / "en.json").read_text("utf-8"))
    select = strings["entity"]["select"]["lighting_scheme"]
    message = strings["exceptions"][key]["message"]

    assert select["name"] in message
    assert select["state"]["infrared"] in message
    assert select["state"]["smart_dual"] in message
