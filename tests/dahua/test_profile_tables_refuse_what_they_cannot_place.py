"""profile.py's answers to tables it cannot read, which no test gave it.

Every function here reads or writes one channel's row of VideoInMode, a table
the device serves host-wide, and a write built from a misread row changes the
wrong camera's day/night behaviour. So the rule throughout is the same: what
cannot be placed exactly is refused (None, or an exception for a write), never
guessed. Each case below is paired with the nearest shape that IS read, so the
refusal is shown to be about the defect and not about the input in general.
"""

from datetime import time

import pytest

from custom_components.dahua.profile import (
    canonicalize_video_in_mode,
    parse_profile_schedule_interval,
    profile_management_table_with_option,
    profile_management_values,
    profile_schedule_table_with_times,
    resolve_profile_management_table,
    resolve_profile_schedule_table,
    resolve_video_in_mode_table_row,
    video_in_mode_channel_is_rejected,
)

# --- a structured (RPC2) row ---------------------------------------------------


@pytest.mark.parametrize(
    "mode, expected",
    [
        (0, "full_time_day"),
        ("0", "full_time_day"),
        (" 0 ", "full_time_day"),
        (True, None),  # a JSON true is not the number 1
        (False, None),
        ("day", None),
        ("", None),
        (None, None),
    ],
)
def test_the_mode_must_be_a_whole_number(mode, expected):
    table = [{"Mode": mode, "Config": [0]}]

    assert resolve_profile_management_table(table, 0) == expected


@pytest.mark.parametrize(
    "config, expected",
    [
        ([2], "normal"),
        (["2"], "normal"),
        ([0, 1], None),  # numbers, but Mode 0 with two profiles is no option
        ("2", None),  # a string is a sequence, and still not a list of rows
        (b"2", None),
        ([], None),
        (["two"], None),
        ([2, None], None),
        (2, None),
    ],
)
def test_the_config_must_be_a_list_of_whole_numbers(config, expected):
    table = [{"Mode": 0, "Config": config}]

    assert resolve_profile_management_table(table, 0) == expected


def test_a_row_with_a_string_config_is_no_row():
    assert resolve_video_in_mode_table_row([{"Mode": 0, "Config": "2"}], 0) is None
    assert resolve_video_in_mode_table_row([{"Mode": 0, "Config": [2]}], 0) == (
        {"Mode": 0, "Config": [2]},
        (0,),
    )


# --- a flattened (CGI) table ---------------------------------------------------


def _flat(channel=0, **extra):
    data = {
        f"table.VideoInMode[{channel}].Mode": "1",
        f"table.VideoInMode[{channel}].Config[0]": "0",
        f"table.VideoInMode[{channel}].Config[1]": "1",
    }
    data.update(extra)
    return data


def test_a_flat_row_is_read():
    """The control for everything below."""
    assert profile_management_values(_flat(), 0) == (1, (0, 1))


def test_a_flat_row_with_a_non_number_in_its_config_is_refused():
    assert (
        profile_management_values(_flat(**{"table.VideoInMode[0].Config[1]": "x"}), 0)
        is None
    )


@pytest.mark.parametrize(
    "stray",
    [
        "table.VideoInMode[0]",  # the channel itself, with nothing after it
        "table.VideoInMode[0]x.Mode",  # something after it that is no path
        "table.VideoInMode[0][a].Mode",
    ],
)
def test_a_key_that_cannot_be_placed_makes_the_channel_ambiguous(stray):
    data = _flat(**{stray: "0"})

    assert profile_management_values(data, 0) is None
    assert video_in_mode_channel_is_rejected(canonicalize_video_in_mode(data), 0)


def test_a_stray_key_on_another_channel_leaves_this_one_alone():
    data = _flat(**{"table.VideoInMode[1]x.Mode": "0"})

    assert profile_management_values(data, 0) == (1, (0, 1))
    canonical = canonicalize_video_in_mode(data)
    assert not video_in_mode_channel_is_rejected(canonical, 0)
    assert video_in_mode_channel_is_rejected(canonical, 1)


@pytest.mark.parametrize(
    "key",
    [
        "table.VideoInMode[0",  # no closing bracket
        "table.VideoInMode[x].Mode",  # no channel number
        "table.VideoInMode[-1].Mode",
    ],
)
def test_a_key_naming_no_channel_is_carried_and_judges_nothing(key):
    data = _flat(**{key: "9"})

    canonical = canonicalize_video_in_mode(data)

    assert canonical[key] == "9"
    assert not video_in_mode_channel_is_rejected(canonical, 0)
    assert profile_management_values(canonical, 0) == (1, (0, 1))


def test_a_channel_outside_the_resolved_set_is_left_as_read():
    """When the caller says which channels it resolved, the others are not
    rewritten, even where their own keys are wrapped."""
    data = {
        "table.VideoInMode[0][0].Mode": "1",
        "table.VideoInMode[0][0].Config[0]": "0",
    }

    canonical = canonicalize_video_in_mode(data, resolved_channels={1})

    assert canonical == data


def test_a_resolved_channel_is_unwrapped():
    """The control for the test above."""
    data = {
        "table.VideoInMode[0][0].Mode": "1",
        "table.VideoInMode[0][0].Config[0]": "0",
    }

    canonical = canonicalize_video_in_mode(data, resolved_channels={0})

    assert canonical == {
        "table.VideoInMode[0].Mode": "1",
        "table.VideoInMode[0].Config[0]": "0",
    }


def test_a_resolved_channel_with_a_key_it_cannot_place_is_left_as_read():
    """Even where the caller says it resolved the channel: one key that is no
    path makes the row's owner unknowable, and nothing is rewritten on a
    guess."""
    data = {
        "table.VideoInMode[0][0].Mode": "1",
        "table.VideoInMode[0][0].Config[0]": "0",
        "table.VideoInMode[0]Note": "kept",
    }

    canonical = canonicalize_video_in_mode(data, resolved_channels={0})

    assert canonical == data


# --- writing the management option -------------------------------------------


def test_an_unknown_option_is_refused_before_anything_is_built():
    with pytest.raises(ValueError, match="Unknown profile management option: dusk"):
        profile_management_table_with_option([{"Mode": 0, "Config": [2]}], 0, "dusk")


def test_a_known_option_is_written():
    assert profile_management_table_with_option(
        [{"Mode": 0, "Config": [2]}], 0, "schedule"
    ) == [{"Mode": 1, "Config": [0, 1]}]


# --- the schedule ------------------------------------------------------------


@pytest.mark.parametrize(
    "interval",
    [
        "1 24:00:00-18:00:00",
        "1 06:60:00-18:00:00",
        "1 06:00:60-18:00:00",
        "1 06:00:00-18:61:00",
    ],
)
def test_a_time_out_of_range_is_refused_not_rolled_over(interval):
    """datetime would not accept these either, but the point is that nothing
    normalises 06:60 into 07:00 on the way."""
    assert parse_profile_schedule_interval(interval) is None


def test_the_last_second_of_the_day_is_read():
    parsed = parse_profile_schedule_interval("1 00:00:00-23:59:59")

    assert parsed.day_start == time(0, 0, 0)
    assert parsed.night_start == time(23, 59, 59)


def _scheduled(time_section):
    return [{"Mode": 1, "Config": [0, 1], "TimeSection": time_section}]


@pytest.mark.parametrize(
    "time_section",
    [
        "1 06:00:00-18:00:00",  # a string, not rows
        "",  # an empty string, which a row-by-row check alone would not catch
        None,
        [["1 06:00:00-18:00:00"], "0 00:00:00-00:00:00"],  # one row is a string
        [["1 06:00:00-18:00:00"], 7],
    ],
)
def test_a_schedule_that_is_not_rows_of_intervals_is_refused(time_section):
    assert resolve_profile_schedule_table(_scheduled(time_section), 0) is None
    with pytest.raises(ConnectionError, match="no Schedule table for channel 0"):
        profile_schedule_table_with_times(
            _scheduled(time_section), 0, time(6, 0), time(18, 0)
        )


def test_a_schedule_of_rows_is_read_and_written():
    """The control for the test above."""
    table = _scheduled([["1 06:00:00-18:00:00", "0 00:00:00-00:00:00"]])

    assert resolve_profile_schedule_table(table, 0).day_start == time(6, 0)
    assert profile_schedule_table_with_times(table, 0, time(7, 0), time(19, 30)) == (
        _scheduled([["1 07:00:00-19:30:00", "0 00:00:00-00:00:00"]])
    )


@pytest.mark.parametrize(
    "day, night, error, message",
    [
        ("07:00", time(19, 0), TypeError, "day_start must be a datetime.time"),
        (time(7, 0), None, TypeError, "night_start must be a datetime.time"),
        (time(7, 0, 30), time(19, 0), ValueError, "day_start must use whole-minute"),
        (
            time(7, 0),
            time(19, 0, 0, 5),
            ValueError,
            "night_start must use whole-minute",
        ),
    ],
)
def test_a_schedule_write_takes_whole_minutes_only(day, night, error, message):
    """Refused before the table is copied, so a bad value never reaches the
    device."""
    table = _scheduled([["1 06:00:00-18:00:00"]])

    with pytest.raises(error, match=message):
        profile_schedule_table_with_times(table, 0, day, night)
