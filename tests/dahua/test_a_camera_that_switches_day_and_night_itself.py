"""An infrared write has to reach the profile the camera is running (#1230).

A camera whose web page has Profile Management on Day/Night moves between its
Day and Night profiles on the light it sees. `VideoInMode` reports that as
`Mode=2` and never says which of the two is live:

    @sdrapha, IP8M-T2599E, 2.820 (#1230)
        Mode=2  Config=[0, 1]              at night, infrared followed profile 1
    @roby-esc, HFW3449T-ZS-IL, 3.140 (#647)
        Mode=2  Config[0]=0  ConfigEx=Day  the same with the page showing Night
                                           as showing Day; at night, the lights
                                           followed profile 1

Both were read as Day for ever. On the first, turning the infrared off at night
set `Lighting_V2[0][0][0]` to Off, read that row back, and reported a success,
while `Lighting_V2[0][1][0]` stayed on Manual and the light stayed on.

There is no known reading of the live profile, so the write goes to both rows
and the Night one is shown. `_IP8M` below is the first camera's own tables,
including the older `Lighting` table sitting one row out of step: its row 0 has
no partner in `Lighting_V2`, so a write there moves nothing.
"""

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua.infrared import async_write_infrared_mode
from custom_components.dahua.light import DahuaInfraredLight
from custom_components.dahua.profile import profile_switches_by_itself
from custom_components.dahua.select import DahuaInfraredModeSelect

from .test_light import _light
from .test_the_camera_services import _camera
from .test_the_v1_lighting_table_can_be_a_decoy import (
    _Device,
    _coordinator as _device_coordinator,
    _rows,
    _v1_refused,
    _v2_refused,
)
from .test_what_a_failed_poll_costs import _coordinator as _polling_coordinator

DAY = "table.Lighting_V2[0][0][0]."
NIGHT = "table.Lighting_V2[0][1][0]."
LEVEL = "MiddleLight[0].Light"


def _mode(mode, *config, channel=0, config_ex=None):
    base = f"table.VideoInMode[{channel}]."
    table = {base + "Mode": str(mode)}
    for index, value in enumerate(config):
        table[base + f"Config[{index}]"] = str(value)
    if config_ex is not None:
        table[base + "ConfigEx"] = config_ex
    return table


# --- which cameras ------------------------------------------------------------


@pytest.mark.parametrize(
    "table",
    [_mode(2, 0, 1), _mode(2, 0, config_ex="Day"), _mode(2, 1, 0)],
    ids=["IP8M-T2599E", "HFW3449T-ZS-IL", "night named first"],
)
def test_day_night_is_recognised(table):
    assert profile_switches_by_itself(table, 0) is True


@pytest.mark.parametrize(
    "table",
    [
        _mode(0, 0),
        _mode(0, 1),
        _mode(0, 2),
        _mode(1, 0, 1),
        _mode(2, 2),
        _mode(3, 0, config_ex="Day"),
        {},
    ],
    ids=[
        "full time day",
        "full time night",
        "general",
        "schedule",
        "general whatever the mode",
        "Mode=3, measured to stay on profile 0",
        "nothing read",
    ],
)
def test_nothing_else_is(table):
    assert profile_switches_by_itself(table, 0) is False


def test_another_channels_mode_is_not_borrowed():
    assert profile_switches_by_itself(_mode(2, 0, 1, channel=0), 3) is False


async def test_the_poll_learns_it_and_keeps_it_when_the_read_fails(hass):
    """A poll that could not read the table must not turn the light back into a
    Day light for one cycle; `_profile_mode` is kept the same way."""
    coordinator = _polling_coordinator(hass)
    coordinator._supports_profile_mode = True
    answer = _mode(2, 0, 1)

    async def read():
        if isinstance(answer, Exception):
            raise answer
        return answer

    coordinator.client.async_get_video_in_mode = read

    assert coordinator._profile_switches_by_itself is False
    await coordinator._async_update_data()
    assert coordinator._profile_switches_by_itself is True

    answer = TimeoutError()
    await coordinator._async_update_data()
    assert coordinator._profile_switches_by_itself is True

    answer = _mode(0, 0)
    await coordinator._async_update_data()
    assert coordinator._profile_switches_by_itself is False


# --- what a press writes --------------------------------------------------------


class _IP8M(_Device):
    """@sdrapha's camera with the light on at night, before the press."""

    def __init__(self, day="Manual", night="Manual", stuck=None, **kwargs):
        data = _rows(
            v1_modes=("Manual", day, night, "Auto"), v2_modes=(day, night, "Auto")
        )
        data[DAY + LEVEL] = "100"
        data[NIGHT + LEVEL] = "1"
        super().__init__(data, **kwargs)
        self.stuck = stuck

    async def async_set_lighting_v2_mode(
        self, channel, mode, brightness, profile, index, bank
    ):
        before = self.data.get(NIGHT + "Mode"), self.data.get(DAY + "Mode")
        await super().async_set_lighting_v2_mode(
            channel, mode, brightness, profile, index, bank
        )
        row = f"table.Lighting_V2[{channel}][{profile}][{index}]."
        self.data[row + bank + "[0].Light"] = str(brightness)
        if profile == self.stuck:
            self.data[NIGHT + "Mode"], self.data[DAY + "Mode"] = before


def _coordinator(device, switches=True):
    coordinator = _device_coordinator(device)
    coordinator._profile_switches_by_itself = switches
    return coordinator


async def test_off_turns_off_the_row_the_camera_is_on_at_night():
    """The report: Off from Home Assistant, and the light stayed on."""
    device = _IP8M()
    coordinator = _coordinator(device)
    assert coordinator.is_infrared_light_on() is True

    await async_write_infrared_mode(coordinator, "Off", 100)

    assert device.data[NIGHT + "Mode"] == "Off"
    assert device.data[DAY + "Mode"] == "Off"
    assert device.v2_writes == [
        (0, "Off", 100, "1", 0, "MiddleLight"),
        (0, "Off", 100, "0", 0, "MiddleLight"),
    ]
    assert coordinator.is_infrared_light_on() is False


async def test_the_old_table_is_not_written():
    """It is one row, and cannot reach both profiles."""
    device = _IP8M()
    coordinator = _coordinator(device)

    await async_write_infrared_mode(coordinator, "Off", 100)

    assert device.v1_writes == []
    assert not _v1_refused(coordinator)


async def test_a_new_level_on_a_light_already_on_reaches_the_light():
    """The mode does not change, so a check on the mode cannot tell that a write
    to the old table went nowhere."""
    device = _IP8M()
    coordinator = _coordinator(device)
    assert coordinator.is_infrared_light_on() is True

    await _light(DahuaInfraredLight, coordinator).async_turn_on(brightness=102)

    assert _levels(device) == ("40", "40")


async def test_a_camera_that_does_not_switch_writes_one_row():
    """The control: every other camera sends exactly what it always did."""
    device = _IP8M()
    coordinator = _coordinator(device, switches=False)

    await async_write_infrared_mode(coordinator, "Off", 100)

    assert device.v2_writes == [(0, "Off", 100, "0", 0, "MiddleLight")]


def _levels(device):
    return device.data[DAY + LEVEL], device.data[NIGHT + LEVEL]


# Through the entities, because what is at stake is whether the press named a
# level, and only they know. Comparing the number with Night's was wrong both
# ways: Off arrives as 100, and a level asked for can equal Night's (review of
# #1279).


@pytest.mark.parametrize("press", ["on", "off", "auto"])
async def test_a_press_that_names_no_level_leaves_each_profile_its_own(press):
    device = _IP8M()
    if press == "on":
        device = _IP8M(day="Off", night="Off")
    coordinator = _coordinator(device)

    if press == "auto":
        await _light(DahuaInfraredModeSelect, coordinator).async_select_option("auto")
    elif press == "on":
        await _light(DahuaInfraredLight, coordinator).async_turn_on()
    else:
        await _light(DahuaInfraredLight, coordinator).async_turn_off()

    wanted = {"on": "Manual", "off": "Off", "auto": "Auto"}[press]
    assert device.data[DAY + "Mode"] == device.data[NIGHT + "Mode"] == wanted
    assert _levels(device) == ("100", "1")


@pytest.mark.parametrize("asked,level", [(3, "1"), (102, "40"), (255, "100")])
async def test_a_level_asked_for_is_set_on_both(asked, level):
    """Including 1, which Night already holds, and 100, which Day does."""
    device = _IP8M(day="Off", night="Off")
    light = _light(DahuaInfraredLight, _coordinator(device))

    await light.async_turn_on(brightness=asked)

    assert _levels(device) == (level, level)


@pytest.mark.parametrize(
    "fields,levels",
    [({}, ("100", "1")), ({"brightness": 40}, ("40", "40"))],
    ids=["no brightness", "brightness 40"],
)
async def test_the_service_sets_a_level_only_when_given_one(fields, levels):
    """Handing the light back with `mode: Auto` alone used to arrive as 100."""
    device = _IP8M()
    camera = _camera(_coordinator(device))
    camera._logical_channel = 0

    await camera.async_set_infrared_mode(mode="Auto", **fields)

    assert device.data[NIGHT + "Mode"] == "Auto"
    assert _levels(device) == levels


async def test_the_service_without_a_level_still_sends_full_elsewhere():
    device = _IP8M(linked=True)
    camera = _camera(_coordinator(device, switches=False))
    camera._logical_channel = 0

    await camera.async_set_infrared_mode(mode="Auto")

    assert device.v1_writes == [(0, "Auto", 100, "0", "MiddleLight")]


async def test_a_row_that_reports_no_level_takes_the_one_offered():
    """The bank is there and says nothing. A row without the bank is a stub, and
    is not written: see test_infrared_needs_an_infrared_emitter.py."""
    device = _IP8M()
    device.data[NIGHT + LEVEL] = ""
    coordinator = _coordinator(device)

    await async_write_infrared_mode(coordinator, "Off", 70, level_given=False)

    assert _levels(device) == ("100", "70")


async def test_a_camera_that_does_not_switch_still_turns_off_at_full():
    """What every other camera has always been sent."""
    device = _IP8M(linked=True)
    light = _light(DahuaInfraredLight, _coordinator(device, switches=False))

    await light.async_turn_off()

    assert device.v1_writes == [(0, "Off", 100, "0", "MiddleLight")]


@pytest.mark.parametrize("stuck", ["0", "1"])
async def test_a_row_that_did_not_take_it_is_reported(stuck):
    """Either row may be the live one, so one left on Manual may be a light left
    on. Reading back the row that moved would call this a success."""
    device = _IP8M(stuck=stuck)
    coordinator = _coordinator(device)

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Off", 100)

    assert caught.value.translation_key == "infrared_write_ignored"
    assert caught.value.translation_placeholders["reported"] == "Manual"
    assert not _v2_refused(coordinator)


def _leaves_out(device, prefix):
    """The device's replies lack these keys from its first write onwards."""
    whole = device.async_get_lighting_v2

    async def read():
        reply = await whole()
        if not device.v2_writes:
            return reply
        return {key: v for key, v in reply.items() if not key.startswith(prefix)}

    device.async_get_lighting_v2 = read


@pytest.mark.parametrize("row", [DAY, NIGHT], ids=["day", "night"])
@pytest.mark.parametrize("what", ["", "Mode"], ids=["row gone", "mode gone"])
@pytest.mark.parametrize("ignored", [True, False])
async def test_a_row_left_out_of_the_reply_is_not_a_success(row, what, ignored):
    """@rroller's reproduction in review of #1279: both writes acknowledged, the
    Day one ignored, and Day missing from the reply that should have shown it."""
    device = _IP8M(stuck={DAY: "0", NIGHT: "1"}[row] if ignored else None)
    _leaves_out(device, row + what)
    coordinator = _coordinator(device)

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(coordinator, "Off", 100)

    assert caught.value.translation_key == "infrared_write_unconfirmed"
    assert caught.value.translation_placeholders == {
        "device": "Driveway",
        "wanted": "Off",
    }
    assert not _v2_refused(coordinator)


@pytest.mark.parametrize("stuck,gone", [("0", NIGHT), ("1", DAY)])
async def test_a_row_that_disagrees_is_said_before_one_that_is_missing(stuck, gone):
    device = _IP8M(stuck=stuck)
    _leaves_out(device, gone)

    with pytest.raises(HomeAssistantError) as caught:
        await async_write_infrared_mode(_coordinator(device), "Off", 100)

    assert caught.value.translation_key == "infrared_write_ignored"
    assert caught.value.translation_placeholders["reported"] == "Manual"


async def test_a_read_that_failed_is_still_no_verdict():
    """The old table is carried, so it says nothing about the write."""
    device = _IP8M()
    coordinator = _coordinator(device)
    device.v2_read_raises = TimeoutError()

    await async_write_infrared_mode(coordinator, "Off", 100)

    assert not _v2_refused(coordinator)


async def test_a_mode_missing_from_the_old_table_is_no_verdict_either():
    """Nothing fresh arrived, so nothing was left out of a reply."""
    device = _IP8M(day="Off")
    del device.data[NIGHT + "Mode"]
    coordinator = _coordinator(device)
    device.v2_read_raises = TimeoutError()

    await async_write_infrared_mode(coordinator, "Off", 100)


async def test_night_already_right_does_not_hide_a_wrong_day_row():
    """The state @sdrapha's camera would be left in by one row alone."""
    device = _IP8M(day="Manual", night="Off")
    coordinator = _coordinator(device)

    await async_write_infrared_mode(coordinator, "Off", 100)

    assert device.data[DAY + "Mode"] == "Off"


# --- what is shown --------------------------------------------------------------


def test_the_night_row_is_the_one_shown():
    """His second reading: Day Off, Night Manual, and the light on."""
    coordinator = _coordinator(_IP8M(day="Off", night="Manual"))

    assert coordinator.get_infrared_mode() == "Manual"
    assert coordinator.is_infrared_light_on() is True
    assert coordinator.get_infrared_level() == 1


def test_a_camera_that_does_not_switch_shows_its_own_profile():
    coordinator = _coordinator(_IP8M(day="Off", night="Manual"), switches=False)

    assert coordinator.get_infrared_mode() == "Off"
    assert coordinator.get_infrared_other_v2_rows() == []


def test_one_row_is_not_written_twice():
    """A camera serving only the Day row falls back to it for Night."""
    device = _Device(_rows(v2_modes=("Auto",)))
    coordinator = _coordinator(device)

    assert coordinator.get_infrared_v2_row() == ("0", 0, "MiddleLight")
    assert coordinator.get_infrared_other_v2_rows() == []


def test_a_channel_with_no_lighting_v2_is_left_on_the_old_table():
    coordinator = _coordinator(_Device(_rows(v2_modes=())))

    assert coordinator.get_infrared_v2_row() is None
    assert coordinator.get_infrared_other_v2_rows() == []


def test_a_half_built_coordinator_does_not_switch():
    """Many tests build one with object.__new__ and set only what they need."""
    assert (
        object.__new__(DahuaDataUpdateCoordinator)._profile_switches_by_itself is False
    )
