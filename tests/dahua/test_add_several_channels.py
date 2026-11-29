"""The flow wiring behind #186, as opposed to the decision behind it.

test_discover_channels.py pins *which* channels are worth offering. Nothing
pinned what the flow then does with them, which left the three new steps
untested: the parsers were proven and the wiring around them was not.

What matters here:

- discovery never fails a setup. A standalone camera has no RemoteDevice table,
  and a recorder that stops answering must not leave somebody unable to add the
  one camera they asked for
- the channel being added is not offered back to itself
- a slot that survives the table check and then fails the probe is dropped. That
  is the removed-camera case the whole feature turns on
- each extra channel becomes its own flow, carrying the same credentials and its
  own channel number
"""

import asyncio
from types import SimpleNamespace

import pytest

from homeassistant.data_entry_flow import FlowResultType

from custom_components.dahua.config_flow import DahuaFlowHandler
from custom_components.dahua.const import (
    CONF_ADDRESS,
    CONF_CHANNEL,
    CONF_ALL_CHANNELS,
    CONF_EXTRA_CHANNELS,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_RTSP_PORT,
    CONF_USERNAME,
)


async def _noop(*args, **kwargs):
    return None


INFO = "table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_{0}.{1}"


def _entry_data(channel=0):
    return {
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "pw",
        CONF_ADDRESS: "10.0.0.5",
        CONF_PORT: "80",
        CONF_RTSP_PORT: "554",
        CONF_CHANNEL: channel,
        CONF_NAME: "Front",
    }


def _flow():
    flow = DahuaFlowHandler()
    flow.init_info = _entry_data()
    # The naming step now fetches a still from the channel to show on the form. These
    # tests are about which step comes next, so the picture is pre-empted rather than
    # reached for over the network; "" is the value that means "asked, and there was
    # none". test_flow_preview.py is where the picture itself is tested.
    flow._preview_markdown = ""
    # The naming step also checks whether this address already has an entry, so
    # that adding one device twice raises a repair card rather than going quiet.
    # No entries here, which is the ordinary first add.
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda *args, **kwargs: [])
    )
    return flow


class _Client:
    """A recorder that answers the three reads discovery makes."""

    def __init__(self, slots, live, titles=None, remote_raises=None):
        self.slots = slots
        self.live = set(live)
        self.titles = titles or {}
        self.remote_raises = remote_raises
        self.probed = []

    async def async_get_remote_devices(self):
        if self.remote_raises:
            raise self.remote_raises
        data = {}
        for index, (enabled, protocol) in self.slots.items():
            data[INFO.format(index, "Enable")] = "true" if enabled else "false"
            data[INFO.format(index, "ProtocolType")] = protocol
        return data

    async def async_get_config(self, name):
        return {
            "table.ChannelTitle[{0}].Name".format(i): t for i, t in self.titles.items()
        }

    async def async_probe_snapshot(self, channel_number):
        self.probed.append(channel_number)
        if (channel_number - 1) not in self.live:
            raise RuntimeError("no camera there")


async def _discover(monkeypatch, client, exclude=0):
    """Run discovery against `client`, with the network parts stubbed out."""
    import custom_components.dahua.config_flow as flow_module

    class _Session:
        async def close(self):
            return None

    monkeypatch.setattr(flow_module, "ClientSession", lambda **kw: _Session())
    monkeypatch.setattr(flow_module, "TCPConnector", lambda **kw: None)
    monkeypatch.setattr(flow_module, "DahuaClient", lambda *a, **kw: client)

    return await _flow()._async_discover_channels(_entry_data(), exclude)


# --- discovery never breaks an ordinary setup -------------------------------


async def test_a_camera_with_no_remote_device_table_offers_nothing(monkeypatch):
    """A standalone camera. Ordinary, not a failure."""
    client = _Client({}, [], remote_raises=RuntimeError("no such table"))

    assert await _discover(monkeypatch, client) == {}


async def test_a_recorder_that_stops_answering_offers_nothing(monkeypatch):
    class _Dead:
        async def async_get_remote_devices(self):
            raise TimeoutError()

    assert await _discover(monkeypatch, _Dead()) == {}


# --- what gets offered ------------------------------------------------------


async def test_only_channels_that_answer_are_offered(monkeypatch):
    """The removed-camera case, and the reason this probes at all.

    Slot 2 is enabled with a plausible entry and no camera behind it.
    """
    client = _Client(
        slots={0: (True, "Private"), 1: (True, "Private"), 2: (True, "Private")},
        live=[0, 1],
    )

    found = await _discover(monkeypatch, client, exclude=0)

    assert sorted(found) == [1]


async def test_the_channel_being_added_is_not_offered_back(monkeypatch):
    client = _Client(slots={0: (True, "Private"), 1: (True, "Private")}, live=[0, 1])

    found = await _discover(monkeypatch, client, exclude=0)

    assert 0 not in found


async def test_a_switched_off_slot_is_not_even_probed(monkeypatch):
    client = _Client(slots={0: (True, "Private"), 5: (False, "Private")}, live=[0, 5])

    await _discover(monkeypatch, client, exclude=0)

    assert 6 not in client.probed, "an empty slot cost a request"


async def test_an_onvif_slot_is_not_even_probed(monkeypatch):
    client = _Client(slots={0: (True, "Private"), 3: (True, "Onvif")}, live=[0, 3])

    await _discover(monkeypatch, client, exclude=0)

    assert 4 not in client.probed


async def test_the_recorders_own_name_is_used_as_the_label(monkeypatch):
    client = _Client(
        slots={0: (True, "Private"), 1: (True, "Private")},
        live=[0, 1],
        titles={1: "BACKYARD"},
    )

    found = await _discover(monkeypatch, client, exclude=0)

    assert found[1] == "BACKYARD"


async def test_a_channel_with_no_title_still_gets_a_label(monkeypatch):
    client = _Client(slots={0: (True, "Private"), 1: (True, "Private")}, live=[0, 1])

    found = await _discover(monkeypatch, client, exclude=0)

    assert found[1] == "Channel 2", "the label is the channel number, not the index"


# --- the step, and what it queues -------------------------------------------


async def test_choosing_channels_records_them_and_moves_on():
    """It goes on to the areas step now, not straight to naming.

    Choosing channels is what makes the areas step worth showing, so the two are
    wired together -- see test_channel_areas.py. Naming still follows, one step
    later.
    """
    flow = _flow()
    flow._found_channels = {1: "BACKYARD", 2: "DRIVEWAY"}
    reached = {}

    async def areas():
        reached["yes"] = True

    flow.async_step_areas = areas

    await flow.async_step_channels({CONF_EXTRA_CHANNELS: ["1", "2"]})

    assert flow._extra_channels == [1, 2]
    assert reached.get("yes"), "it must go on to placing them"


async def test_choosing_channels_still_reaches_naming_through_the_areas_step():
    """The original contract, one step further along: whatever else happens,
    the user still gets to name the first device."""
    flow = _flow()
    flow._found_channels = {1: "BACKYARD"}
    shown = {}

    async def show(data):
        shown["data"] = data

    await flow.async_step_channels({CONF_EXTRA_CHANNELS: ["1"]})
    flow._show_config_form_name = show
    await flow.async_step_areas({})

    assert shown["data"] is flow.init_info


async def test_choosing_none_queues_nothing():
    flow = _flow()
    flow._found_channels = {1: "BACKYARD"}

    async def show(data):
        return None

    flow._show_config_form_name = show

    await flow.async_step_channels({CONF_EXTRA_CHANNELS: []})

    assert flow._extra_channels == []


# --- taking the lot in one click ---------------------------------------------


async def _chose(flow, user_input):
    """Run the step with `user_input` and return what it recorded."""

    async def show(data):
        return None

    flow._show_config_form_name = show
    await flow.async_step_channels(user_input)
    return flow._extra_channels


async def test_all_channels_takes_every_one_that_was_found():
    """A sixteen channel recorder is sixteen boxes, and somebody adding a
    recorder usually wants all of it."""
    flow = _flow()
    flow._found_channels = {1: "BACKYARD", 2: "DRIVEWAY", 5: "SHED"}

    assert await _chose(flow, {CONF_ALL_CHANNELS: True}) == [1, 2, 5]


async def test_all_channels_is_in_channel_order():
    """These become entries in this order, so it is what the user sees."""
    flow = _flow()
    flow._found_channels = {9: "NINE", 2: "TWO", 11: "ELEVEN"}

    assert await _chose(flow, {CONF_ALL_CHANNELS: True}) == [2, 9, 11]


async def test_all_channels_wins_over_the_ticked_list():
    """Ticking the switch must not also require clearing the boxes."""
    flow = _flow()
    flow._found_channels = {1: "ONE", 2: "TWO", 3: "THREE"}

    chosen = await _chose(flow, {CONF_ALL_CHANNELS: True, CONF_EXTRA_CHANNELS: ["2"]})

    assert chosen == [1, 2, 3]


async def test_leaving_it_off_still_honours_the_ticked_list():
    """No regression: the existing behaviour is the default."""
    flow = _flow()
    flow._found_channels = {1: "ONE", 2: "TWO", 3: "THREE"}

    chosen = await _chose(flow, {CONF_ALL_CHANNELS: False, CONF_EXTRA_CHANNELS: ["3"]})

    assert chosen == [3]


async def test_all_channels_with_nothing_found_chooses_nothing():
    """Cannot happen through the flow, which skips this step when the search
    found nothing, but it must not raise if it ever does."""
    flow = _flow()
    flow._found_channels = {}

    assert await _chose(flow, {CONF_ALL_CHANNELS: True}) == []


async def test_the_form_says_how_many_were_found():
    """The count is in the label and the description, so it has to be given.

    Asserted on the count rather than on the whole dict, which is what this
    used to do. An exact dict here says two things at once -- "the count is
    right" and "nothing else is passed" -- and it was the second that failed
    when the form gained a sentence naming the channels skipped for ONVIF.
    Being told the count is wrong because a different key was added is the
    kind of failure that gets fixed by editing the expectation.

    The second claim is better made elsewhere and now is:
    test_config_step_placeholders.py checks the placeholders the steps name
    against the ones the flow passes, in both directions, which is the thing
    an exact dict was standing in for.
    """
    flow = _flow()
    flow._found_channels = {1: "ONE", 4: "FOUR"}
    flow._errors = {}

    result = await flow.async_step_channels()

    assert result["description_placeholders"]["count"] == "2"


async def test_an_onvif_channel_is_named_rather_than_just_missing():
    """#577: the reporter counted six channels, was offered four, and had to
    find a generic sentence about channels that "are not listed" to work out
    why. The one on ONVIF is named now, by the number the recorder shows."""
    flow = _flow()
    flow._found_channels = {1: "ONE"}
    flow._onvif_channels = [5]
    flow._errors = {}

    result = await flow.async_step_channels()

    note = result["description_placeholders"]["skipped_note"]
    assert "Channel 6" in note, "named by recorder channel number, not index"
    assert "ONVIF" in note
    # And says what the user can still do. The first version of this note said
    # the integration "cannot drive" the channel, which contradicts #710: that
    # PR warns at setup and deliberately still creates the camera entity, and
    # @JimGermany reports the stream working through his recorder for such a
    # channel. Telling somebody a thing is impossible when the integration
    # allows it is the worse error of the two.
    assert "by hand" in note, "the note must not imply the channel is unusable"


async def test_nothing_skipped_means_no_sentence():
    """A whole sentence or nothing, the rule the repair cards follow."""
    flow = _flow()
    flow._found_channels = {1: "ONE"}
    flow._onvif_channels = []
    flow._errors = {}

    result = await flow.async_step_channels()

    assert result["description_placeholders"]["skipped_note"] == ""


async def test_the_form_offers_the_switch_and_the_list():
    flow = _flow()
    flow._found_channels = {1: "ONE"}
    flow._errors = {}

    result = await flow.async_step_channels()

    keys = [str(key) for key in result["data_schema"].schema]
    assert keys == [
        CONF_ALL_CHANNELS,
        CONF_EXTRA_CHANNELS,
    ], "the switch is offered first, above the boxes it replaces"


def test_each_extra_channel_becomes_its_own_subentry():
    """This used to start a config flow per extra channel, so sixteen channels
    became sixteen config entries. #827 makes them subentries of one entry."""
    flow = _flow()
    flow._found_channels = {1: "BACKYARD", 2: "DRIVEWAY"}
    flow._extra_channels = [1, 2]

    extras = [
        s["data"] for s in flow._channel_subentries() if s["data"][CONF_CHANNEL] != 0
    ]

    assert [d[CONF_CHANNEL] for d in extras] == [1, 2]
    assert [d[CONF_NAME] for d in extras] == ["BACKYARD", "DRIVEWAY"]
    assert all(
        d[CONF_PASSWORD] == "pw" for d in extras
    ), "each channel needs the credentials the user already gave"


def test_queueing_does_not_mutate_the_first_entrys_data():
    """dict(self.init_info) rather than the same object.

    Sharing it would give the camera the user is naming the channel number of
    the last extra one.
    """
    flow = _flow()
    flow._found_channels = {1: "BACKYARD"}
    flow._extra_channels = [1]

    flow._channel_subentries()

    assert flow.init_info[CONF_CHANNEL] == 0
    assert flow.init_info[CONF_NAME] == "Front"


def test_nothing_chosen_makes_no_subentries():
    """A single camera is a camera, not a hub with one member.

    It used to get one subentry for the primary, on the reasoning that setup reads
    channels from the subentries whenever there are any. That reasoning holds for
    a recorder and not for one camera: with no subentries at all,
    `channel_configs()` takes its single-channel branch on the entry's own data.
    What the subentry bought was Home Assistant nesting the camera's device
    underneath it, which read as a recorder with one channel (#830).
    """
    flow = _flow()
    flow._extra_channels = []

    assert flow._channel_subentries() == []


# --- the step that actually creates the extra entries ------------------------


async def test_an_imported_channel_becomes_an_entry():
    flow = DahuaFlowHandler()
    created = {}

    async def credentials(*args, **kwargs):
        return {"name": "BACKYARD", "serialNumber": "SER1"}, None

    async def set_unique_id(unique_id):
        created["unique_id"] = unique_id

    flow._test_credentials = credentials
    flow.async_set_unique_id = set_unique_id
    flow._abort_if_unique_id_configured = lambda **kwargs: None
    # Re-adding a device now looks for its other channels, to move them to the
    # address just confirmed. That reads the entry list through hass, which this
    # test does not have, so it is stubbed like the other Home Assistant calls.
    flow._async_current_entries = lambda: []
    flow.async_create_entry = (
        lambda title, data: created.update({"title": title, "data": data}) or created
    )

    await flow.async_step_import(_entry_data(channel=3))

    assert created["title"] == "Front"
    assert created["data"][CONF_CHANNEL] == 3
    assert (
        created["unique_id"] == "SER1_3"
    ), "a channel above zero has to be distinguishable from the device itself"


async def test_an_imported_channel_that_no_longer_answers_aborts():
    """Probed a moment ago, so this is rare, and it must not create anything."""
    flow = DahuaFlowHandler()
    aborted = {}

    async def credentials(*args, **kwargs):
        return None, "cannot_connect"

    flow._test_credentials = credentials
    flow.async_abort = lambda reason: aborted.setdefault("reason", reason)
    flow.async_create_entry = lambda **kw: pytest.fail("created an entry anyway")
    # Saying which channel was skipped is its own behaviour, tested in
    # test_silent_channel_and_options.py. This test is about not creating anything.
    flow._async_report_channel_not_added = lambda *args, **kwargs: None

    await flow.async_step_import(_entry_data(channel=3))

    assert (
        aborted["reason"] == "channel_not_added"
    ), "it used to abort with an *error* key, which config.abort had no string for"


# --- the routing, and the wait the user is shown --------------------------


def _routable(found):
    """A flow sitting at the point where the search has already finished."""
    flow = _flow()
    flow._discovery_task = _finished(found)
    return flow


def _finished(value):
    task = asyncio.Future()
    task.set_result(value)
    return task


async def test_the_search_is_shown_as_a_wait(monkeypatch):
    """Up to DISCOVERY_TIMEOUT_SECONDS of nothing on screen reads as a hung
    setup. The dialog says what is happening, and quotes the same ceiling the
    code enforces rather than a number written out by hand.

    The search has to still be running for there to be anything to show. It
    returned at once before, which now means no dialog at all and is its own
    test in test_a_search_that_is_over_gets_no_dialog.py.
    """
    import custom_components.dahua.config_flow as flow_module

    monkeypatch.setattr(flow_module, "PROGRESS_GRACE_SECONDS", 0.01)
    flow = DahuaFlowHandler()
    flow.hass = SimpleNamespace(
        async_create_task=lambda coro: asyncio.ensure_future(coro)
    )
    running = asyncio.Event()

    async def credentials(*args, **kwargs):
        return {"name": "Front", "serialNumber": "SER1"}, None

    async def discover(user_input, exclude):
        await running.wait()
        return {}

    flow._test_credentials = credentials
    flow._async_discover_channels = discover
    flow.async_set_unique_id = _noop
    flow._abort_if_unique_id_configured = lambda **kwargs: None
    # Re-adding a device now looks for its other channels, to move them to the
    # address just confirmed. That reads the entry list through hass, which this
    # test does not have, so it is stubbed like the other Home Assistant calls.
    flow._async_current_entries = lambda: []

    result = await flow.async_step_user(_entry_data())

    assert result["type"] == FlowResultType.SHOW_PROGRESS
    assert result["step_id"] == "discover"
    assert result["description_placeholders"]["seconds"] == str(
        flow_module.DISCOVERY_TIMEOUT_SECONDS
    )
    running.set()
    await flow._discovery_task


async def test_being_asked_again_mid_search_keeps_waiting():
    """Found by running the flow against a real recorder.

    A progress step is re-entered for reasons other than its task finishing:
    asking Home Assistant for the flow's current state re-enters it, and so
    does reopening the dialog. Branching on whether the task exists rather
    than whether it is done meant the first of those read the result of a task
    still running, raised InvalidStateError into the handler that treats any
    failure as nothing found, and offered the user no channels at all.

    On the recorder this was measured against it lost all eleven, silently.
    """
    flow = _flow()
    flow._discovery_task = asyncio.Future()  # started, still running

    result = await flow.async_step_discover()

    assert result["type"] == FlowResultType.SHOW_PROGRESS
    assert result["step_id"] == "discover"
    assert flow._found_channels == {}, "nothing may be concluded yet"

    flow._discovery_task.cancel()


async def test_finding_channels_leads_to_the_channels_step():
    """Discovery and the step are tested apart; this is the join between them."""
    flow = _routable({1: "BACKYARD"})

    result = await flow.async_step_discover()

    assert result["type"] == FlowResultType.SHOW_PROGRESS_DONE
    assert result["step_id"] == "channels"
    assert flow._found_channels == {1: "BACKYARD"}


async def test_finding_none_goes_straight_to_naming():
    """A standalone camera must not gain a step that offers it nothing."""
    flow = _routable({})

    result = await flow.async_step_discover()

    assert result["step_id"] == "name"


async def test_abandoning_the_search_does_not_break_the_flow():
    """A cancelled progress task raises out of .result(), and CancelledError is
    not an Exception. Adding the one camera asked for must still work."""
    flow = _flow()
    flow._discovery_task = asyncio.Future()
    flow._discovery_task.cancel()

    result = await flow.async_step_discover()

    assert result["step_id"] == "name"
    assert flow._found_channels == {}


async def test_the_name_form_opens_after_a_search_that_found_nothing():
    """async_step_name was only ever reached with input before this. Progress
    hands it None, and _show_config_form_name reads user_input[CONF_NAME]."""
    flow = _flow()
    shown = {}
    flow.async_show_form = lambda **kw: shown.update(kw) or shown

    await flow.async_step_name()

    assert shown["step_id"] == "name"


async def test_a_recorder_that_probes_forever_gives_up(monkeypatch):
    """The ceiling. Sixteen channels at one request timeout each, two at a
    time, is minutes of a form that looks frozen during setup."""
    import custom_components.dahua.config_flow as flow_module

    class _Slow(_Client):
        async def async_probe_snapshot(self, channel_number):
            await asyncio.sleep(30)

    monkeypatch.setattr(flow_module, "DISCOVERY_TIMEOUT_SECONDS", 0.1)
    client = _Slow(slots={0: (True, "Private"), 1: (True, "Private")}, live=[0, 1])

    found = await _discover(monkeypatch, client, exclude=0)

    assert found == {}, "a hung recorder must not hold the form open"


async def test_creating_the_entry_carries_every_channel():
    """The join at the other end.

    _channel_subentries is tested directly above and nothing tested that
    anything calls it. Dropping the argument leaves every other test here green
    and the feature quietly creating a single channel.
    """
    flow = _flow()
    flow._found_channels = {1: "BACKYARD"}
    flow._extra_channels = [1]
    passed = {}
    flow.async_create_entry = lambda title, data, subentries=None, **_: passed.update(
        subentries=subentries
    )

    await flow.async_step_name({"name": "Front Door"})

    assert (
        passed["subentries"] is not None
    ), "the channels were never handed to async_create_entry"
    assert [s["data"][CONF_CHANNEL] for s in passed["subentries"]] == [0, 1]


# --- the ceiling the dialog advertises (#1000) ------------------------------


async def _bounded(monkeypatch, client, budget=0.2):
    """Run the bounded search against `client`, with the network stubbed."""
    import custom_components.dahua.config_flow as flow_module

    class _Session:
        async def close(self):
            return None

    monkeypatch.setattr(flow_module, "ClientSession", lambda **kw: _Session())
    monkeypatch.setattr(flow_module, "TCPConnector", lambda **kw: None)
    monkeypatch.setattr(flow_module, "DahuaClient", lambda *a, **kw: client)
    monkeypatch.setattr(flow_module, "DISCOVERY_TIMEOUT_SECONDS", budget)

    flow = _flow()
    started = asyncio.get_running_loop().time()
    found = await flow._async_discover_channels(_entry_data(), 0)
    return found, asyncio.get_running_loop().time() - started


class _SlowSlotTable(_Client):
    """A device that accepts the read and does not answer it.

    This is the half the old ceiling did not cover. It was around the snapshot
    probes only, so the slot table and the titles could spend TIMEOUT_SECONDS
    each before the ceiling applied to anything -- 20, 20 and 30, while the
    dialog said 30.
    """

    def __init__(self, delay):
        super().__init__({}, [])
        self.delay = delay

    async def async_get_remote_devices(self):
        await asyncio.sleep(self.delay)
        return {}


async def test_a_slot_table_that_never_answers_is_inside_the_ceiling(monkeypatch):
    """#1000's shape: the step sat past the number on screen with no way to
    tell a slow search from a frozen one."""
    found, took = await _bounded(monkeypatch, _SlowSlotTable(delay=5), budget=0.2)

    assert found == {}
    assert took < 2, "the search ran for %.1fs on a 0.2s budget" % took


async def test_an_expired_search_offers_nothing_rather_than_failing(monkeypatch):
    """Expiry is an ordinary outcome. The camera the user asked for is still
    added -- not offering extras is a fine answer, and a failed setup is not."""
    found, _ = await _bounded(monkeypatch, _SlowSlotTable(delay=5), budget=0.1)

    assert found == {}


async def test_a_search_that_finishes_in_time_still_offers_what_it_found(
    monkeypatch,
):
    """The ceiling must not cost the feature it protects."""
    # (enabled, protocol) per slot index, which is the shape _Client reads.
    client = _Client({1: (True, "Dahua")}, live=[1])

    found, _ = await _bounded(monkeypatch, client, budget=5)

    assert found == {1: "Channel 2"}


async def test_the_step_moves_on_after_the_search_expires(monkeypatch):
    """What the user sees: the dialog ends and the naming step arrives, rather
    than the progress step being shown again for ever.

    The grace is held under the ceiling so the dialog is still the thing being
    tested. With both at their shipped values an expiring search finishes
    inside the grace, and then there is no dialog to end.
    """
    import custom_components.dahua.config_flow as flow_module

    flow = _flow()
    flow.hass = SimpleNamespace(
        async_create_task=lambda coro: asyncio.ensure_future(coro)
    )
    monkeypatch.setattr(flow_module, "DISCOVERY_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(flow_module, "PROGRESS_GRACE_SECONDS", 0.01)

    async def never_answers(user_input, exclude):
        await asyncio.sleep(5)
        return {"unreachable": "never"}

    # The inner search, so the ceiling around it is still in the path.
    # Patching _async_discover_channels would replace the ceiling itself and
    # this test would hang instead of failing.
    flow._async_search_channels = never_answers

    first = await flow.async_step_discover()
    assert first["type"] == FlowResultType.SHOW_PROGRESS

    await flow._discovery_task
    second = await flow.async_step_discover()

    assert second["type"] == FlowResultType.SHOW_PROGRESS_DONE
    assert second["step_id"] == "name", "an expired search must not offer channels"
