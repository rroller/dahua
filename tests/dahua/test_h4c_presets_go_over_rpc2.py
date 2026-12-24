"""A DH-H4C is sent to its presets over RPC2 (#1287).

Its ptz.cgi answers 400 to GotoPreset, and over RPC2 the same camera lists its
presets and moves to them. Measured by its owner, on one camera, on RPC2
channel 1.

The SDT4E425 already took that route. What must not come with it is everything
else that model gets: the H4C has one sensor, so one set of streams, the same
preset entity it had before, and a position that is still read from the poll.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import custom_components.dahua.select as select_module
from custom_components.dahua.camera import DahuaCamera
from custom_components.dahua.model_profiles import (
    is_h4c,
    is_sdt4e425,
    uses_rpc2_presets,
)

from . import adds_entities
from .test_preset_list import _setup_coordinator

SDT = "DH-SDT4E425-4F-GB-A-PV1"
TEN = ["Manual", *[str(number) for number in range(1, 11)]]


@pytest.mark.parametrize("model", ["DH-H4C", "H4C", "dh-h4c", " DH-H4C "])
def test_the_h4c_is_known_by_its_name(model):
    assert is_h4c(model)
    assert uses_rpc2_presets(model)


@pytest.mark.parametrize("model", ["DH-H4C", "H4C"])
def test_it_is_not_taken_for_the_dual_sensor_camera(model):
    """That match is what gives a camera its second set of streams."""
    assert not is_sdt4e425(model)


@pytest.mark.parametrize(
    "model", ["DH-H4CE", "DH-H4C-S2", "DH-H5C", "IPC-H4C", "XH4C", "", None]
)
def test_a_neighbouring_name_is_not_measured_and_not_matched(model):
    assert not is_h4c(model)
    assert not uses_rpc2_presets(model)


def test_the_sdt4e425_keeps_its_route():
    assert uses_rpc2_presets(SDT)
    assert not is_h4c(SDT)


# --- the select ---------------------------------------------------------------


async def _preset_select(monkeypatch, *, model="DH-H4C", presets=None, error=None):
    """The one preset select that setup builds for this model."""
    monkeypatch.setattr(
        select_module.DahuaBaseEntity,
        "__init__",
        lambda self, coordinator, config_entry: None,
    )
    coordinator = _setup_coordinator(RuntimeError("400"))
    coordinator.get_model = lambda: model
    coordinator.data = {}
    coordinator.async_read_ptz_position = AsyncMock()
    coordinator.client.async_get_ptz_preset_ids = AsyncMock(
        return_value=presets, side_effect=error
    )
    coordinator.client.async_goto_preset_rpc2 = AsyncMock()
    coordinator.client.async_goto_preset_position = AsyncMock()
    entry = SimpleNamespace(
        entry_id="e1",
        runtime_data={0: coordinator},
        async_on_unload=lambda unsub: None,
    )

    added = []
    await select_module.async_setup_entry(
        SimpleNamespace(data={}), entry, adds_entities(added)
    )
    (entity,) = added
    return entity, coordinator


async def test_its_presets_are_listed_over_rpc2_on_channel_one(monkeypatch):
    entity, coordinator = await _preset_select(monkeypatch, presets=[1, 4])

    assert entity.options == ["Manual", "1", "4"]
    coordinator.client.async_get_ptz_preset_ids.assert_awaited_once_with(1)
    assert coordinator.asked_for_presets == [], "ptz.cgi was asked as well"


async def test_choosing_a_preset_goes_over_rpc2_on_channel_one(monkeypatch):
    entity, coordinator = await _preset_select(monkeypatch, presets=[1, 4])

    await entity.async_select_option("4")

    coordinator.client.async_goto_preset_rpc2.assert_awaited_once_with(1, 4)
    coordinator.client.async_goto_preset_position.assert_not_awaited()


async def test_the_entity_is_the_one_it_already_had(monkeypatch):
    """The suffix the SDT4E425 uses would strand the old entity and make a new one."""
    entity, _ = await _preset_select(monkeypatch, presets=[1])
    sdt, _ = await _preset_select(monkeypatch, model=SDT, presets=[1])

    assert entity.unique_id == "SER1_preset_position"
    assert sdt.unique_id == "SER1_1_preset_position"


async def test_the_position_is_still_read_from_the_poll(monkeypatch):
    """Only the SDT4E425 is known to have no readback. Where the H4C answers
    getStatus the select showed its position before, and where it does not there
    is no key and it reads Manual."""
    entity, coordinator = await _preset_select(monkeypatch, presets=[1, 4])
    assert entity.current_option == "Manual"

    coordinator.data = {"status.PresetID": "4"}
    assert entity.current_option == "4"

    sdt, coordinator = await _preset_select(monkeypatch, model=SDT, presets=[1, 4])
    coordinator.data = {"status.PresetID": "4"}
    assert sdt.current_option == "Manual"


async def test_a_list_that_could_not_be_read_leaves_the_ten(monkeypatch):
    """A camera slow to answer at startup must not lose every preset until the
    next reload. The SDT4E425 keeps the answer it has always had."""
    entity, _ = await _preset_select(monkeypatch, error=TimeoutError())
    sdt, _ = await _preset_select(monkeypatch, model=SDT, error=TimeoutError())

    assert entity.options == TEN
    assert sdt.options == ["Manual"]


# --- the service --------------------------------------------------------------


@pytest.mark.parametrize(
    "model,over_rpc2", [("DH-H4C", True), ("H4C", True), ("DH-H5C", False)]
)
async def test_the_service_takes_the_same_route(model, over_rpc2):
    client = SimpleNamespace(
        async_goto_preset_rpc2=AsyncMock(), async_goto_preset_position=AsyncMock()
    )
    camera = object.__new__(DahuaCamera)
    camera._coordinator = SimpleNamespace(
        client=client,
        get_model=lambda: model,
        get_serial_number=lambda: "SER1",
        async_read_ptz_position=AsyncMock(),
    )
    camera._channel_number = 3

    await camera.async_goto_preset_position(7)

    if over_rpc2:
        client.async_goto_preset_rpc2.assert_awaited_once_with(1, 7)
        client.async_goto_preset_position.assert_not_awaited()
    else:
        client.async_goto_preset_position.assert_awaited_once_with(3, 7)
        client.async_goto_preset_rpc2.assert_not_awaited()
