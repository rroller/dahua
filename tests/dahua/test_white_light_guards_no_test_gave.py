"""The white-light paths' refusals, which no test ran.

Three lighting controls write whole tables and keep a recovery copy, so each
refuses before writing when it cannot see what it would be replacing: no
recovery store, a scene the table does not hold, a mode that is not a word, a
shape the override was not built for. And each checks what the device took,
because these devices answer OK to writes they ignore. These are those
refusals, plus the two ways the restore and the reconcile return early, and a
setup probe that fails.
"""

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.dahua import white_light_override as wlo
from custom_components.dahua.client import DahuaClient
from tests.dahua.test_channel_scoped_illuminator import _Device, _Store
from tests.dahua.test_channel_scoped_illuminator import _client as _channel_client
from tests.dahua.test_channel_scoped_illuminator import (  # noqa: F401
    _no_host_cache,
)
from tests.dahua.test_lighting_scheme_illuminator import _RestoreStore, _tables
from tests.dahua.test_lighting_scheme_illuminator import _client as _scheme_client

# --- the illuminator that writes both tables at once (IPC-Color4M-TZ) ----------------


def _rpc2(scheme, lighting=None):
    def answer(params):
        return {
            "table": copy.deepcopy(
                scheme if params["name"] == "LightingScheme" else lighting
            )
        }

    return SimpleNamespace(
        get_config=AsyncMock(side_effect=answer),
        set_configs=AsyncMock(return_value={"result": True}),
    )


async def test_without_its_recovery_store_the_illuminator_reads_and_writes_nothing():
    scheme, lighting = _tables()
    rpc2 = _rpc2(scheme, lighting)
    client = _scheme_client(rpc2)
    client._illuminator_restore_store = None

    with pytest.raises(RuntimeError, match="recovery storage is unavailable"):
        await client.async_set_lighting_scheme_illuminator(0, True, 50, 1, 1)

    rpc2.get_config.assert_not_awaited()
    rpc2.set_configs.assert_not_awaited()


@pytest.mark.parametrize(
    "channel, profile, scheme",
    [
        (1, 0, None),  # no such channel
        (0, 5, None),  # no such scene
        (0, 0, [None]),  # the channel's row is not a list of scenes
        (0, 0, [[{}]]),  # the scene has no LightingMode
    ],
)
async def test_a_scene_the_table_does_not_hold_is_refused_before_anything_is_kept(
    channel, profile, scheme
):
    table, lighting = _tables()
    rpc2 = _rpc2(table if scheme is None else scheme, lighting)
    store = _RestoreStore()

    with pytest.raises(ValueError, match="do not contain the selected scheme"):
        await _scheme_client(rpc2, store).async_set_lighting_scheme_illuminator(
            channel, True, 50, profile, 1
        )

    assert store.modes == {}
    rpc2.set_configs.assert_not_awaited()


@pytest.mark.parametrize("mode", ["", None, 3])
async def test_a_scene_mode_that_is_not_a_word_is_refused(mode):
    table, lighting = _tables()
    table[0][1]["LightingMode"] = mode
    rpc2 = _rpc2(table, lighting)
    store = _RestoreStore()

    with pytest.raises(ValueError, match="missing LightingMode"):
        await _scheme_client(rpc2, store).async_set_lighting_scheme_illuminator(
            0, True, 50, 1, 1
        )

    assert store.modes == {}
    rpc2.set_configs.assert_not_awaited()


# --- tidying the illuminator's recovery state --------------------------------------


async def test_with_no_recovery_store_the_reconcile_asks_nothing():
    rpc2 = _rpc2(_tables()[0])
    client = _scheme_client(rpc2)
    client._illuminator_restore_store = None

    await client.async_reconcile_lighting_scheme_restore_modes()

    rpc2.get_config.assert_not_awaited()


async def test_with_nothing_saved_the_reconcile_asks_nothing():
    rpc2 = _rpc2(_tables()[0])

    await _scheme_client(
        rpc2, _RestoreStore()
    ).async_reconcile_lighting_scheme_restore_modes()

    rpc2.get_config.assert_not_awaited()


@pytest.mark.parametrize(
    "saved, mode, said",
    [
        ((3, 0), "AIMode", "do not contain the selected scheme"),
        ((0, 1), "", "missing LightingMode"),
    ],
)
async def test_a_record_it_cannot_check_is_kept(saved, mode, said):
    """Kept, not discarded: a record is the only way back from WhiteMode, and
    a table that cannot be read says nothing about whether it is still needed."""
    table, _lighting = _tables()
    table[0][1]["LightingMode"] = mode
    store = _RestoreStore({saved: "InfraredMode"})

    with pytest.raises(ValueError, match=said):
        await _scheme_client(
            _rpc2(table), store
        ).async_reconcile_lighting_scheme_restore_modes()

    assert store.modes == {saved: "InfraredMode"}


# --- a recorder channel's white-light override (#959) --------------------------------


async def test_without_its_snapshot_store_the_override_reads_and_writes_nothing():
    dev = _Device()
    client = _channel_client(dev, None)
    reads = []
    dev.get_config = AsyncMock(side_effect=reads.append)

    with pytest.raises(RuntimeError, match="snapshot storage is unavailable"):
        await client.async_force_channel_scoped_white_light(11, True, 100)

    assert reads == []
    assert dev.writes == []


async def test_tables_of_a_shape_it_cannot_drive_are_not_touched_or_saved():
    dev, store = _Device(), _Store()
    dev.t[11]["Lighting_V2"] = dev.t[11]["Lighting_V2"][:-1]

    with pytest.raises(ValueError, match="not a shape this white-light override"):
        await _channel_client(dev, store).async_force_channel_scoped_white_light(
            11, True, 100
        )

    assert dev.writes == []
    assert store.d == {}


async def test_a_scene_write_the_device_ignored_is_reported():
    """The row took and the scene did not: accepted and ignored. Reported,
    and the snapshot stays so OFF can still put the original back."""
    dev, store = _Device(drop="LightingScheme"), _Store()

    with pytest.raises(ConnectionError, match="LightingScheme WhiteMode write"):
        await _channel_client(dev, store).async_force_channel_scoped_white_light(
            11, True, 100
        )

    assert dev.writes == ["Lighting_V2", "LightingScheme"]
    assert 11 in store.d


@pytest.mark.parametrize(
    "tables", [("LightingScheme",), ("LightingScheme", "Lighting_V2")]
)
async def test_a_changed_shape_puts_the_whole_original_back(tables):
    """A scene gone while the light was on: a merge cannot be trusted, so the
    saved tables go back as they were. Both cases: the two tables disagreeing,
    and the two agreeing on fewer scenes than were saved."""
    dev, store = _Device(), _Store()
    client = _channel_client(dev, store)
    await client.async_force_channel_scoped_white_light(11, True, 100)
    saved = copy.deepcopy(store.d[11])
    for name in tables:
        dev.t[11][name] = dev.t[11][name][:-1]
    dev.writes.clear()

    await client.async_force_channel_scoped_white_light(11, False, 0)

    assert dev.writes == ["LightingScheme", "Lighting_V2"]
    assert dev.t[11]["LightingScheme"] == saved["LightingScheme"]
    assert dev.t[11]["Lighting_V2"] == saved["Lighting_V2"]
    assert 11 not in store.d


async def test_a_restore_the_device_ignored_keeps_the_snapshot():
    dev, store = _Device(), _Store()
    client = _channel_client(dev, store)
    await client.async_force_channel_scoped_white_light(11, True, 100)
    dev._drop = "LightingScheme"

    with pytest.raises(ConnectionError, match="keeping the snapshot"):
        await client.async_force_channel_scoped_white_light(11, False, 0)

    assert 11 in store.d
    assert wlo.scheme_modes(store.d[11]["LightingScheme"]) == ["AIMode"] * 9


async def test_a_probe_that_fails_means_no_override():
    dev = _Device()
    dev.get_config = AsyncMock(side_effect=ConnectionError("refused"))
    client = _channel_client(dev, _Store())
    client._address = "10.0.0.9"

    assert await client.async_channel_scoped_white_light_supported(11) is False


async def test_a_probe_that_answers_a_drivable_shape_means_override():
    assert (
        await _channel_client(
            _Device(), _Store()
        ).async_channel_scoped_white_light_supported(11)
        is True
    )


# --- the illumination mode written to every scene -------------------------------------


@pytest.mark.parametrize("table", [None, [], {"LightingMode": "AIMode"}])
async def test_no_scene_table_means_nothing_is_written(table):
    client = DahuaClient("u", "p", "cam", 80, 554, object())
    rpc = SimpleNamespace(
        get_config=AsyncMock(return_value={"table": table}),
        set_config=AsyncMock(),
    )

    async def call(operation):
        return await operation(rpc)

    client._rpc2_shared_call = call

    with pytest.raises(ValueError, match="does not serve a LightingScheme table"):
        await client.async_set_channel_scoped_lighting_scheme(11, "AIMode")

    rpc.set_config.assert_not_awaited()
