"""Setup's registry tidy-ups may fail, and a camera still sets up.

`async_setup_entry` wraps five registry jobs so that none of them can stop a
working device from setting up: re-identifying it from the network, dropping
duplicate disk sensors, recovering a stranded primary subentry, offering the
leftover rows card, and (in `async_setup`) the channel merge. None of those
handlers had run in a test. Nor had the warnings for a recorder that came up
with some channels missing or a registry that adopted the real serial, the
two ways out of setup after the coordinators exist (a registry move that will
not complete, and a cancellation in the serial migration), the conflict card
failing to be raised, or unload going on past a channel that fails to stop.
"""

import asyncio
import logging
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components import dahua as dahua_module
from custom_components.dahua import migrate
from custom_components.dahua.const import DOMAIN

DATA = {
    "username": "u",
    "password": "p",
    "address": "10.0.0.214",
    "port": 80,
    "rtsp_port": 554,
    "name": "Yard",
    "channel": 0,
    "events": ["VideoMotion"],
}
SERIAL = "9A0C1B2PAZ00042"
LOGGER = "custom_components.dahua"


@pytest.fixture(autouse=True)
def _clean_connectors():
    dahua_module._HOST_CONNECTORS.clear()
    yield
    dahua_module._HOST_CONNECTORS.clear()


@pytest.fixture(autouse=True)
def _backups(monkeypatch, tmp_path):
    monkeypatch.setattr(migrate, "_backup", lambda hass, label="x": str(tmp_path))


def _entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, data=dict(DATA), unique_id=SERIAL)
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    return entry


async def _answers(self):
    return {"serialNumber": SERIAL}


def _setup(
    hass,
    update=_answers,
    adopt=None,
    reidentify=None,
    **patches,
):
    """Everything setup needs held still, plus whatever the test breaks."""
    held = [
        patch.object(
            dahua_module.DahuaDataUpdateCoordinator, "_async_update_data", update
        ),
        patch.object(
            dahua_module.DahuaDataUpdateCoordinator, "async_start_event_listener"
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ),
        patch.object(
            dahua_module,
            "async_migrate_synthesised_unique_id",
            reidentify or AsyncMock(),
        ),
        patch(
            "custom_components.dahua.migrate.async_adopt_the_real_serial",
            adopt or AsyncMock(return_value=0),
        ),
    ]
    for target, replacement in patches.items():
        module, _, name = target.rpartition(".")
        held.append(patch(f"custom_components.dahua.{module}.{name}", replacement))
    return held


async def _set_up(hass, entry, held):
    with ExitStack() as patches:
        for patcher in held:
            patches.enter_context(patcher)
        return await dahua_module.async_setup_entry(hass, entry)


async def test_setup_restores_earlier_mocks_when_a_later_patch_fails():
    target = SimpleNamespace(value="original")
    held = [
        patch.object(target, "value", "mocked"),
        patch.object(target, "missing"),
    ]

    with pytest.raises(AttributeError, match="missing"):
        await _set_up(None, None, held)

    assert target.value == "original"


def _recording_stops():
    """The real stop, so no session is left open, with each channel noted."""
    stopped = []
    real_stop = dahua_module.DahuaDataUpdateCoordinator.async_stop

    async def stop(self):
        stopped.append(self.get_channel())
        await real_stop(self)

    return stopped, patch.object(
        dahua_module.DahuaDataUpdateCoordinator, "async_stop", stop
    )


def _raises(error):
    def call(*args, **kwargs):
        raise error

    return call


def _logged(caplog, text):
    return [
        r
        for r in caplog.records
        if r.name.startswith(LOGGER) and text in r.getMessage()
    ]


async def _unload(hass, entry):
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await dahua_module.async_unload_entry(hass, entry)


# --- the tidy-ups ---------------------------------------------------------------


@pytest.mark.parametrize(
    "broken, said",
    [
        (
            {"reidentify": AsyncMock(side_effect=OSError("no route"))},
            "Could not re-identify 10.0.0.214 from the network",
        ),
        (
            {
                "migrate.async_drop_duplicate_disk_sensors": AsyncMock(
                    side_effect=OSError("disk")
                )
            },
            "Could not tidy up the duplicate Dahua disk sensors for 10.0.0.214",
        ),
        (
            {
                "migrate.async_recover_stranded_primary_subentry": _raises(
                    OSError("disk")
                )
            },
            "Could not recover the missing primary channel subentry for 10.0.0.214",
        ),
        (
            {
                "migrate.async_offer_leftover_rows": AsyncMock(
                    side_effect=OSError("disk")
                )
            },
            "Could not check 10.0.0.214 for leftover registry rows",
        ),
    ],
)
async def test_a_tidy_up_that_fails_does_not_stop_setup(hass, caplog, broken, said):
    entry = _entry(hass)
    held = _setup(hass, **broken)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert await _set_up(hass, entry, held) is True

    assert list(entry.runtime_data) == [0]
    assert _logged(caplog, said)
    await _unload(hass, entry)


async def test_leftover_rows_are_counted_in_the_log(hass, caplog):
    entry = _entry(hass)
    held = _setup(
        hass, **{"migrate.async_offer_leftover_rows": AsyncMock(return_value=3)}
    )

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await _set_up(hass, entry, held)

    assert _logged(caplog, "10.0.0.214 has 3 registry rows with no entity behind them")
    await _unload(hass, entry)


async def test_a_merge_that_fails_leaves_the_integration_setting_up(hass, caplog):
    with patch(
        "custom_components.dahua.migrate.async_merge_channel_entries",
        AsyncMock(side_effect=ValueError("registry moved")),
    ), caplog.at_level(logging.ERROR, logger=LOGGER):
        assert await dahua_module.async_setup(hass, {}) is True

    assert _logged(caplog, "Could not merge the Dahua config entries")


# --- what setup says about the device ----------------------------------------------


async def test_a_serial_adopted_by_the_registry_is_reported(hass, caplog):
    entry = _entry(hass)
    held = _setup(hass, adopt=AsyncMock(return_value=7))

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await _set_up(hass, entry, held)

    assert _logged(
        caplog,
        "10.0.0.214: 7 entities adopted the reported serial; entity IDs are unchanged",
    )
    await _unload(hass, entry)


async def test_a_recorder_missing_a_channel_names_it_and_sets_up_the_rest(hass, caplog):
    entry = _entry(hass)

    async def channel_one_is_silent(self):
        if self.get_channel() == 1:
            raise TimeoutError("channel 1")
        return {"serialNumber": SERIAL}

    two = [(None, dict(DATA)), (None, {**DATA, "channel": 1})]
    held = _setup(hass, update=channel_one_is_silent)
    held.append(patch.object(dahua_module, "channel_configs", lambda e: two))
    stopped, stops = _recording_stops()
    held.append(stops)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        await _set_up(hass, entry, held)

    assert list(entry.runtime_data) == [0]
    # The one that did not answer is given back at once, not left holding a
    # session until unload, which would never reach it.
    assert stopped == [1]
    assert _logged(
        caplog,
        "10.0.0.214 set up 1 of 2 channels. These did not answer and will be "
        "retried on the next poll: 1",
    )
    await _unload(hass, entry)


# --- the ways out after the coordinators exist -----------------------------------


async def test_a_cancelled_serial_migration_stops_the_channels_and_is_not_wrapped(
    hass,
):
    entry = _entry(hass)
    held = _setup(hass, adopt=AsyncMock(side_effect=asyncio.CancelledError()))
    stopped, stops = _recording_stops()
    held.append(stops)

    with pytest.raises(asyncio.CancelledError):
        await _set_up(hass, entry, held)

    assert stopped == [0]


async def test_a_flat_row_move_that_fails_stops_the_channels(hass):
    entry = _entry(hass)
    error = ValueError("row moved")
    held = _setup(hass, **{"migrate.async_adopt_flat_channel_rows": _raises(error)})
    stopped, stops = _recording_stops()
    held.append(stops)

    with pytest.raises(ValueError) as raised:
        await _set_up(hass, entry, held)

    assert raised.value is error
    assert stopped == [0]
    assert getattr(entry, "runtime_data", None) is None


def test_a_conflict_card_that_cannot_be_raised_is_logged_not_raised(hass, caplog):
    entry = MockConfigEntry(domain=DOMAIN, data=dict(DATA), unique_id=SERIAL)
    entry.add_to_hass(hass)

    with patch(
        "custom_components.dahua.migrate.serial_conflicts",
        side_effect=RuntimeError("registry"),
    ), caplog.at_level(logging.ERROR, logger=LOGGER):
        dahua_module._async_offer_to_clear_the_conflict(
            hass, entry, migrate.SerialMigrationConflict("two rows")
        )

    assert _logged(caplog, "Could not raise the registry conflict card for 10.0.0.214")


# --- unload ----------------------------------------------------------------------


async def test_unload_goes_on_past_a_channel_that_will_not_stop(hass, caplog):
    entry = _entry(hass)
    two = [(None, dict(DATA)), (None, {**DATA, "channel": 1})]
    held = _setup(hass)
    held.append(patch.object(dahua_module, "channel_configs", lambda e: two))
    await _set_up(hass, entry, held)
    first, second = entry.runtime_data[0], entry.runtime_data[1]
    real_first_stop = first.async_stop
    stopped = []

    async def broken():
        raise RuntimeError("session already gone")

    async def fine():
        stopped.append(1)
        await type(second).async_stop(second)

    first.async_stop = broken
    second.async_stop = fine

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await _unload(hass, entry)

    assert stopped == [1]
    assert _logged(caplog, "Stopping a Dahua channel failed during unload")
    # Given back here, so the test leaves no session open.
    await real_first_stop()
