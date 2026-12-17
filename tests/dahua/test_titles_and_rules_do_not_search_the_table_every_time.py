"""Reading a title or a rule switch must not go through the whole table (#1294).

`coordinator.data` holds everything the poll read, which on a recorder is many
thousands of rows. The title entity and every rule switch read their state twice
on each state write, and each read used to run a regular expression over every
row. AdamoT measured the event loop held up for 0.1 to 0.7 seconds on an
NVR5432-EI2.

These count passes over the table instead of timing them, so a slow machine
cannot fail them and a fast one cannot hide the fault.
"""

import pytest

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua.ivs import ivs_rules_for_channel
from custom_components.dahua.switch import DahuaIVSRuleSwitch
from custom_components.dahua.text import DahuaChannelTitleText


class CountedTable(dict):
    """A table that counts how often somebody goes through all of it."""

    def __init__(self, *args):
        super().__init__(*args)
        self.passes = 0

    def __iter__(self):
        self.passes += 1
        return super().__iter__()

    def items(self):
        self.passes += 1
        return super().items()

    def keys(self):
        self.passes += 1
        return super().keys()

    def values(self):
        self.passes += 1
        return super().values()


def rule_row(channel, index, rule_id, enabled="true", name="VideoAnalyseRule"):
    prefix = f"table.{name}[{channel}][{index}]"
    return {
        f"{prefix}.Id": rule_id,
        f"{prefix}.Class": "Normal",
        f"{prefix}.Name": f"Rule {rule_id}",
        f"{prefix}.Enable": enabled,
    }


def a_coordinator(table, channel=0, recorder=False):
    coordinator = object.__new__(DahuaDataUpdateCoordinator)
    coordinator.data = table
    coordinator._channel = channel
    coordinator.last_update_success = True
    coordinator.is_nvr_channel = lambda: recorder
    return coordinator


def an_entity(kind, coordinator, **attrs):
    entity = object.__new__(kind)
    entity.coordinator = entity._coordinator = coordinator
    for name, value in attrs.items():
        setattr(entity, name, value)
    return entity


def a_switch(coordinator, rule_id, channel=0):
    return an_entity(
        DahuaIVSRuleSwitch, coordinator, _channel=channel, _rule_id=rule_id
    )


def test_the_title_entity_never_goes_through_the_table():
    table = CountedTable({"table.ChannelTitle[0].Name": " Front Gate "})
    entity = an_entity(DahuaChannelTitleText, a_coordinator(table))

    assert entity.available is True
    assert entity.native_value == "Front Gate"
    assert table.passes == 0


@pytest.mark.parametrize(
    "key",
    [
        "table.ChannelTitle[1].Name",
        "table.ChannelTitle[10].Name",
        "table.ChannelTitle[0].NameExtra",
        "table.ChannelTitle[0].SerialNo",
    ],
)
def test_a_neighbouring_row_is_not_this_channels_title(key):
    assert a_coordinator({key: "Back Yard"}).get_channel_title() is None


def test_a_recorder_channel_reads_its_own_title():
    table = {
        "table.ChannelTitle[1].Name": "One",
        "table.ChannelTitle[10].Name": "Ten",
        "table.ChannelTitle[11].Name": "Eleven",
    }

    assert a_coordinator(table, channel=10).get_channel_title() == "Ten"


def test_every_rule_switch_shares_one_pass_over_the_table():
    table = CountedTable()
    for index in range(6):
        table.update(rule_row(0, index, str(40 + index)))
    coordinator = a_coordinator(table)

    for rule_id in range(40, 46):
        switch = a_switch(coordinator, str(rule_id))
        assert switch.available is True
        assert switch.is_on is True

    assert table.passes == 1


def test_a_channel_with_no_rules_is_not_searched_again():
    table = CountedTable({"table.Other": "1"})
    coordinator = a_coordinator(table)

    for _ in range(3):
        assert coordinator.is_ivs_rule_enabled(0, "42") is None

    assert table.passes == 1


def test_the_next_poll_is_read_afresh():
    """The rule moves and another takes its place, which is why Ids are used."""
    coordinator = a_coordinator(
        {**rule_row(0, 0, "42", "true"), **rule_row(0, 1, "43", "false")}
    )
    assert coordinator.is_ivs_rule_enabled(0, "42") is True
    assert coordinator.is_ivs_rule_enabled(0, "43") is False

    coordinator.data = {
        **rule_row(0, 0, "43", "true"),
        **rule_row(0, 1, "42", "false"),
    }
    assert coordinator.is_ivs_rule_enabled(0, "42") is False
    assert coordinator.is_ivs_rule_enabled(0, "43") is True


def test_a_rule_gone_from_the_next_poll_is_unavailable():
    coordinator = a_coordinator(rule_row(0, 0, "42"))
    switch = a_switch(coordinator, "42")
    assert switch.available is True

    coordinator.data = rule_row(0, 0, "43")

    assert switch.is_on is None
    assert switch.available is False


def test_the_state_itself_is_never_the_kept_copy():
    table = rule_row(0, 0, "42", "true")
    coordinator = a_coordinator(table)
    assert coordinator.is_ivs_rule_enabled(0, "42") is True

    table["table.VideoAnalyseRule[0][0].Enable"] = "false"

    assert coordinator.is_ivs_rule_enabled(0, "42") is False


def test_two_channels_do_not_share_positions():
    coordinator = a_coordinator(
        {
            **rule_row(0, 0, "42", "true"),
            **rule_row(1, 0, "7", "true"),
            **rule_row(1, 1, "42", "false"),
        }
    )

    assert coordinator.is_ivs_rule_enabled(0, "42") is True
    assert coordinator.is_ivs_rule_enabled(1, "42") is False
    assert coordinator.is_ivs_rule_enabled(0, "7") is None


def test_the_recorders_table_is_not_mistaken_for_the_cameras():
    coordinator = a_coordinator(
        {
            **rule_row(0, 0, "42", "true"),
            **rule_row(0, 1, "42", "false", name="RemoteVideoAnalyseRule"),
        }
    )
    assert coordinator.is_ivs_rule_enabled(0, "42") is True

    coordinator.is_nvr_channel = lambda: True

    assert coordinator.is_ivs_rule_enabled(0, "42") is False


def test_two_coordinators_keep_their_own_positions():
    first = a_coordinator(rule_row(0, 0, "42", "true"))
    second = a_coordinator(rule_row(0, 3, "42", "false"))

    assert first.is_ivs_rule_enabled(0, "42") is True
    assert second.is_ivs_rule_enabled(0, "42") is False
    assert first.is_ivs_rule_enabled(0, "42") is True


@pytest.mark.parametrize(
    "key",
    [
        "table.VideoAnalyseRule[10][0].Id",
        "table.VideoAnalyseRule[1][0].IdExtra",
        "table.VideoAnalyseRule[1][0].Config.Id",
        "table.VideoAnalyseRule[1][x].Id",
        "table.RemoteVideoAnalyseRule[1][0].Id",
        "x.table.VideoAnalyseRule[1][0].Id",
    ],
)
def test_a_row_that_only_looks_like_a_rule_is_left_out(key):
    base = key[: key.rindex(".")]
    table = {key: "42", f"{base}.Class": "Normal", f"{base}.Enable": "true"}

    assert ivs_rules_for_channel(table, 1) == []


def test_a_longer_field_name_does_not_make_a_rule_look_duplicated():
    """Two rows with one Id are ambiguous, and both are dropped."""
    table = {**rule_row(1, 0, "42"), "table.VideoAnalyseRule[1][0].IdExtra": "42"}

    assert [rule["id"] for rule in ivs_rules_for_channel(table, 1)] == ["42"]


def test_a_rule_in_the_tenth_row_is_found_at_its_own_position():
    rules = ivs_rules_for_channel(rule_row(1, 12, "42"), 1)

    assert [(rule["id"], rule["index"]) for rule in rules] == [("42", 12)]
