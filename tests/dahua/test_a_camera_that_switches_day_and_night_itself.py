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
no partner in `Lighting_V2`, which is why the v1 write moves nothing there.
"""

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua.infrared import async_write_infrared_mode
from custom_components.dahua.profile import profile_switches_by_itself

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


async def test_the_next_press_goes_straight_to_both_rows():
    device = _IP8M()
    coordinator = _coordinator(device)
    await async_write_infrared_mode(coordinator, "Off", 100)
    device.v2_writes.clear()

    await async_write_infrared_mode(coordinator, "Manual", 60)

    assert len(device.v1_writes) == 1, "only the first press tried the old table"
    assert [write[3] for write in device.v2_writes] == ["1", "0"]
    assert device.data[NIGHT + "Mode"] == device.data[DAY + "Mode"] == "Manual"


async def test_a_camera_that_does_not_switch_writes_one_row():
    """The control: every other camera sends exactly what it always did."""
    device = _IP8M()
    coordinator = _coordinator(device, switches=False)

    await async_write_infrared_mode(coordinator, "Off", 100)

    assert device.v2_writes == [(0, "Off", 100, "0", 0, "MiddleLight")]


async def test_picking_a_mode_leaves_each_profile_its_own_level():
    """The select passes the level shown, which is Night's. Day keeps its 100."""
    device = _IP8M(day="Off", night="Off")
    coordinator = _coordinator(device)

    await async_write_infrared_mode(
        coordinator, "Auto", coordinator.get_infrared_level()
    )

    assert [(write[3], int(write[2])) for write in device.v2_writes] == [
        ("1", 1),
        ("0", 100),
    ]


async def test_setting_a_level_sets_both():
    device = _IP8M(day="Off", night="Off")
    coordinator = _coordinator(device)

    await async_write_infrared_mode(coordinator, "Manual", 40)

    assert [write[2] for write in device.v2_writes] == [40, 40]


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


async def test_night_already_right_does_not_hide_a_wrong_day_row():
    """The state @sdrapha's camera would be left in by one row alone."""
    device = _IP8M(day="Manual", night="Off")
    coordinator = _coordinator(device)

    await async_write_infrared_mode(coordinator, "Off", 100)

    assert device.data[DAY + "Mode"] == "Off"
    assert _v1_refused(coordinator)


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
