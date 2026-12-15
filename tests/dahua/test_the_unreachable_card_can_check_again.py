"""The unreachable card's "check now" button.

The card clears itself on the first poll a device answers, but a failing host
is polled less and less often, up to POLL_BACKOFF_CAP apart, so a device back
from a power cut sat behind its card for up to a quarter of an hour. The button
asks now. It must cost a dead device nothing, and clear the card only on a
poll or a setup that really succeeded.
"""

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components import dahua as dahua_module
from custom_components.dahua import host as host_module
from custom_components.dahua import (
    ISSUE_UNREACHABLE,
    UNREACHABLE_AFTER_FAILURES,
    async_record_host_auth_refusal,
    async_record_host_failure,
)
from custom_components.dahua.const import DOMAIN
from custom_components.dahua.repairs import (
    CHECK_AGAIN_CONNECT_SECONDS,
    CheckAgainRepairFlow,
    async_create_fix_flow,
)

ADDRESS = "10.0.0.1"


@pytest.fixture(autouse=True)
def _clean_state():
    dahua_module._HOST_FAILURES.clear()
    yield
    dahua_module._HOST_FAILURES.clear()


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def _instant(_seconds):
        return None

    monkeypatch.setattr("custom_components.dahua.repairs.asyncio.sleep", _instant)


@pytest.fixture(autouse=True)
def web_server(monkeypatch):
    """Whether anything serves HTTP on each port, and every port asked.

    Nothing does unless a test says so: that is the wedged device, which is what
    an open port with a failing poll was before anything else was asked of it.
    """

    class Server:
        serving = set()
        asked = []

    server = Server()
    server.serving, server.asked = set(), []

    async def fake(address, port, use_https, timeout=5.0):
        server.asked.append((address, port, use_https, timeout))
        return port in server.serving

    monkeypatch.setattr(host_module, "_async_probe_http", fake)
    return server


class FakeCoordinator:
    """Only what the flow touches: a refresh, and whether it worked.

    `refused_for` is the entry whose login the device refuses, recorded as the
    real coordinator records it.
    """

    refused_for = None

    def __init__(self, answers: bool) -> None:
        self._answers = answers
        self.refreshes = 0
        self.last_update_success = False

    async def async_refresh(self) -> None:
        self.refreshes += 1
        self.last_update_success = self._answers
        if self.refused_for is not None:
            async_record_host_auth_refusal(ADDRESS, self.refused_for.entry_id)


def _entry(
    hass,
    *,
    address=ADDRESS,
    port="80",
    coordinators=None,
    serial=0,
    password="p",
    **extra,
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Doorbell",
        unique_id=f"SERIAL_{address}_{port}_{serial}",
        data={
            "username": "u",
            "password": password,
            "address": address,
            "port": port,
            "rtsp_port": "554",
            "channel": 0,
            "name": "Doorbell",
            **extra,
        },
    )
    entry.add_to_hass(hass)
    if coordinators is not None:
        entry.runtime_data = dict(enumerate(coordinators))
    return entry


def _port(monkeypatch, is_open) -> list:
    """Every (address, port, timeout) the flow tried to connect to.

    `is_open` is one answer for every port, or the set of ports that are open.
    """
    calls = []

    async def fake(address, port, timeout=5.0):
        calls.append((address, port, timeout))
        return port in is_open if isinstance(is_open, set) else is_open

    monkeypatch.setattr(host_module, "_async_probe_tcp", fake)
    return calls


async def _raise_card(hass, monkeypatch, entry):
    # The card's own evaluation probes 443; it must say "unreachable", not
    # offer HTTPS, so that probe answers closed. Patched again by the test.
    _port(monkeypatch, False)
    for _ in range(UNREACHABLE_AFTER_FAILURES):
        async_record_host_failure(hass, ADDRESS, entry.entry_id)
    await hass.async_block_till_done()
    assert _card(hass) is not None


def _card(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UNREACHABLE.format(ADDRESS))


def _flow(hass):
    flow = CheckAgainRepairFlow({"address": ADDRESS})
    flow.hass = hass
    return flow


async def test_the_card_opens_the_check_again_flow(hass):
    flow = await async_create_fix_flow(
        hass, ISSUE_UNREACHABLE.format(ADDRESS), {"address": ADDRESS}
    )
    assert isinstance(flow, CheckAgainRepairFlow)


async def test_the_https_card_still_opens_its_own_flow(hass):
    """The neighbouring id. Dispatch is by prefix, and both are per address."""
    flow = await async_create_fix_flow(
        hass, f"http_dead_https_available_{ADDRESS}", {"address": ADDRESS}
    )
    assert not isinstance(flow, CheckAgainRepairFlow)


async def test_opening_the_card_asks_nothing(hass, monkeypatch):
    coordinator = FakeCoordinator(answers=True)
    entry = _entry(hass, coordinators=[coordinator])
    await _raise_card(hass, monkeypatch, entry)
    calls = _port(monkeypatch, True)

    result = await _flow(hass).async_step_init()

    assert result["type"] == "form"
    assert result["description_placeholders"]["address"] == ADDRESS
    assert result["description_placeholders"]["entries"] == "1"
    assert calls == [] and coordinator.refreshes == 0
    assert _card(hass) is not None


async def test_a_device_still_off_is_not_polled(hass, monkeypatch):
    """A closed port says enough. Polling it anyway is a login attempt that
    cannot succeed, against a device that logs every one."""
    coordinator = FakeCoordinator(answers=True)
    entry = _entry(hass, coordinators=[coordinator])
    await _raise_card(hass, monkeypatch, entry)
    calls = _port(monkeypatch, False)

    result = await _flow(hass).async_step_confirm({})

    assert result["type"] == "form"
    assert result["errors"] == {"base": "still_unreachable"}
    assert calls == [(ADDRESS, 80, CHECK_AGAIN_CONNECT_SECONDS)]
    assert coordinator.refreshes == 0
    assert _card(hass) is not None


async def test_the_entrys_own_port_is_the_one_asked(hass, monkeypatch):
    """Not 80 by habit: an entry on HTTPS is reached on 443."""
    entry = _entry(hass, port="443", coordinators=[FakeCoordinator(answers=True)])
    await _raise_card(hass, monkeypatch, entry)
    calls = _port(monkeypatch, True)

    await _flow(hass).async_step_confirm({})

    assert [port for _, port, _ in calls] == [443]


async def test_an_open_port_with_a_failing_poll_keeps_the_card(hass, monkeypatch):
    """A wedged Dahua accepts TCP on every port and serves nothing, so the
    socket alone must not clear anything."""
    coordinator = FakeCoordinator(answers=False)
    entry = _entry(hass, coordinators=[coordinator])
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})

    assert result["errors"] == {"base": "still_unreachable"}
    assert coordinator.refreshes == 1
    assert _card(hass) is not None
    assert ADDRESS in dahua_module._HOST_FAILURES


async def test_a_device_that_answers_clears_the_card(hass, monkeypatch):
    coordinator = FakeCoordinator(answers=True)
    entry = _entry(hass, coordinators=[coordinator])
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})

    assert result["type"] == "create_entry"
    assert coordinator.refreshes == 1
    assert _card(hass) is None
    assert ADDRESS not in dahua_module._HOST_FAILURES


async def test_every_other_channel_is_brought_back_too(hass, monkeypatch):
    """Each channel was backed off on its own and only its own success
    restores its interval, so a recorder's other channels would otherwise
    stay unavailable until their own next poll."""
    channels = [FakeCoordinator(answers=True) for _ in range(4)]
    entry = _entry(hass, coordinators=channels)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert [channel.refreshes for channel in channels] == [1, 1, 1, 1]


async def test_another_hosts_channels_are_left_alone(hass, monkeypatch):
    ours = FakeCoordinator(answers=True)
    theirs = FakeCoordinator(answers=True)
    entry = _entry(hass, coordinators=[ours])
    _entry(hass, address="10.0.0.2", coordinators=[theirs])
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert ours.refreshes == 1
    assert theirs.refreshes == 0


async def test_an_entry_waiting_to_retry_setup_is_set_up_now(hass, monkeypatch):
    """Down when Home Assistant started, so no channel is running and Home
    Assistant's own retry is backing off too."""
    entry = _entry(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)
    reloaded = []

    async def fake_reload(entry_id):
        reloaded.append(entry_id)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        return True

    monkeypatch.setattr(hass.config_entries, "async_reload", fake_reload)

    result = await _flow(hass).async_step_confirm({})

    assert reloaded == [entry.entry_id]
    assert result["type"] == "create_entry"
    assert _card(hass) is None


async def test_a_setup_that_fails_again_keeps_the_card(hass, monkeypatch):
    entry = _entry(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    async def fake_reload(entry_id):
        return False  # still SETUP_RETRY

    monkeypatch.setattr(hass.config_entries, "async_reload", fake_reload)

    result = await _flow(hass).async_step_confirm({})

    assert result["errors"] == {"base": "still_unreachable"}
    assert _card(hass) is not None


# --- more than one entry at the address ------------------------------------------
#
# Both found by @rroller in review of #1278. Entries at one address need not
# share a port, and need not be in the same state.


@pytest.fixture
def scheduled(hass, monkeypatch):
    """Every entry a reload was scheduled for, without running one."""
    entry_ids = []
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", entry_ids.append)
    return entry_ids


def _no_reload(hass, monkeypatch):
    async def fail(entry_id):
        raise AssertionError("set up in the foreground")

    monkeypatch.setattr(hass.config_entries, "async_reload", fail)


@pytest.mark.parametrize("working_first", [True, False])
async def test_the_entry_whose_port_is_open_is_the_one_polled(
    hass, monkeypatch, working_first
):
    """Port 80 is dead and 8080 answers, in either order of adding them."""
    dead, working = FakeCoordinator(answers=False), FakeCoordinator(answers=True)
    added = [("80", dead), ("8080", working)]
    for port, coordinator in reversed(added) if working_first else added:
        entry = _entry(hass, port=port, coordinators=[coordinator])
    await _raise_card(hass, monkeypatch, entry)
    calls = _port(monkeypatch, {8080})

    result = await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] == "create_entry"
    assert _card(hass) is None
    assert sorted(port for _, port, _ in calls) == [80, 8080]
    assert working.refreshes == 1
    assert dead.refreshes == 0, "its port is closed, so a poll is a wasted login"


async def test_an_open_port_that_serves_nothing_does_not_end_the_search(
    hass, monkeypatch
):
    wedged, working = FakeCoordinator(answers=False), FakeCoordinator(answers=True)
    _entry(hass, port="80", coordinators=[wedged])
    entry = _entry(hass, port="8080", coordinators=[working])
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})

    assert result["type"] == "create_entry"
    assert working.refreshes == 1


async def test_entries_sharing_a_port_are_probed_once(hass, monkeypatch):
    """A recorder that was never merged is an entry per channel on one port."""
    channels = [FakeCoordinator(answers=True) for _ in range(3)]
    for number, channel in enumerate(channels):
        entry = _entry(hass, coordinators=[channel], serial=number)
    await _raise_card(hass, monkeypatch, entry)
    calls = _port(monkeypatch, True)

    await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(calls) == 1
    assert [channel.refreshes for channel in channels] == [1, 1, 1]


@pytest.mark.parametrize("waiting_first", [True, False])
async def test_an_entry_still_waiting_is_set_up_beside_one_that_runs(
    hass, monkeypatch, scheduled, waiting_first
):
    """The card went, and the waiting entry stayed on its own backed-off timer."""
    running = FakeCoordinator(answers=True)
    if waiting_first:
        waiting = _entry(hass, port="8080")
        entry = _entry(hass, port="80", coordinators=[running])
    else:
        entry = _entry(hass, port="80", coordinators=[running])
        waiting = _entry(hass, port="8080")
    waiting.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)
    _no_reload(hass, monkeypatch)

    result = await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] == "create_entry"
    assert running.refreshes == 1
    assert scheduled == [waiting.entry_id]


async def test_an_entry_waiting_on_a_closed_port_is_left_to_its_timer(
    hass, monkeypatch, scheduled
):
    entry = _entry(hass, port="80", coordinators=[FakeCoordinator(answers=True)])
    waiting = _entry(hass, port="8080")
    waiting.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, {80})
    _no_reload(hass, monkeypatch)

    await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert scheduled == []


async def test_a_wedged_port_is_polled_once_however_many_entries_share_it(
    hass, monkeypatch
):
    channels = [FakeCoordinator(answers=False) for _ in range(3)]
    for number, channel in enumerate(channels):
        entry = _entry(hass, coordinators=[channel], serial=number)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})

    assert result["errors"] == {"base": "still_unreachable"}
    assert sum(channel.refreshes for channel in channels) == 1


# --- one entry failing is not the device failing ------------------------------------
#
# Found by @rroller in review: an entry with a wrong password was polled, failed,
# and took every other entry on its port with it.


async def test_a_wrong_password_does_not_hide_a_working_entry(
    hass, monkeypatch, web_server
):
    """Same device, same port, two accounts. The older one is wrong."""
    wrong, working = FakeCoordinator(answers=False), FakeCoordinator(answers=True)
    wrong.refused_for = _entry(hass, coordinators=[wrong], password="old")
    entry = _entry(hass, coordinators=[working], serial=1)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] == "create_entry"
    assert _card(hass) is None
    assert working.refreshes == 1
    assert wrong.refreshes == 1, "refused once, and not sent again behind the card"
    assert web_server.asked == [], "a refused login is already an answer"


async def test_a_refused_login_is_not_sent_again_for_its_other_entries(
    hass, monkeypatch, web_server
):
    """Dahua locks an address out after a few, for thirty minutes. An unmerged
    recorder has an entry per channel, all on the one account."""
    web_server.serving = {80}
    channels = [FakeCoordinator(answers=False) for _ in range(6)]
    for number, channel in enumerate(channels):
        channel.refused_for = entry = _entry(
            hass, coordinators=[channel], serial=number
        )
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})

    assert result["errors"] == {"base": "still_unreachable"}
    assert sum(channel.refreshes for channel in channels) == 1


@pytest.mark.parametrize("waiting", [False, True])
async def test_background_recovery_skips_a_previously_refused_login(
    hass, monkeypatch, scheduled, waiting
):
    wrong, working = FakeCoordinator(answers=False), FakeCoordinator(answers=True)
    wrong.refused_for = _entry(hass, coordinators=[wrong], password="old")
    healthy = _entry(hass, coordinators=[working], serial=1)
    sibling = FakeCoordinator(answers=False)
    sibling.refused_for = _entry(hass, coordinators=[sibling], serial=2, password="old")
    if waiting:
        sibling.refused_for.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    later = FakeCoordinator(answers=True)
    _entry(hass, coordinators=[later], serial=3)
    await _raise_card(hass, monkeypatch, healthy)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] == "create_entry"
    assert _card(hass) is None
    assert wrong.refreshes == working.refreshes == later.refreshes == 1
    assert sibling.refreshes == 0
    assert scheduled == []


async def test_the_same_account_on_another_port_is_still_tried(hass, monkeypatch):
    """Another port is another device, and may well accept it."""
    wrong, working = FakeCoordinator(answers=False), FakeCoordinator(answers=True)
    wrong.refused_for = _entry(hass, port="80", coordinators=[wrong])
    entry = _entry(hass, port="8080", coordinators=[working])
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})

    assert result["type"] == "create_entry"
    assert working.refreshes == 1


async def test_an_old_refusal_does_not_stop_the_next_entry(
    hass, monkeypatch, web_server
):
    """Only a refusal this check caused counts. One from before may be a password
    that has since been put right, and this failure is something else."""
    web_server.serving = {80}
    failing, working = FakeCoordinator(answers=False), FakeCoordinator(answers=True)
    older = _entry(hass, coordinators=[failing])
    entry = _entry(hass, coordinators=[working], serial=1)
    await _raise_card(hass, monkeypatch, entry)
    async_record_host_auth_refusal(ADDRESS, older.entry_id)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})

    assert result["type"] == "create_entry"
    assert working.refreshes == 1


async def test_a_dead_channel_does_not_hide_the_recorders_others(
    hass, monkeypatch, web_server
):
    """An unmerged recorder whose first camera is unplugged."""
    web_server.serving = {80}
    gone, also_gone = FakeCoordinator(answers=False), FakeCoordinator(answers=False)
    working, last = FakeCoordinator(answers=True), FakeCoordinator(answers=True)
    for number, channel in enumerate([gone, also_gone, working, last]):
        entry = _entry(hass, coordinators=[channel], serial=number)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] == "create_entry"
    assert [c.refreshes for c in (gone, also_gone, working, last)] == [1, 1, 1, 1]
    assert web_server.asked == [(ADDRESS, 80, False, CHECK_AGAIN_CONNECT_SECONDS)]


async def test_a_dead_first_channel_does_not_hide_a_merged_recorder(
    hass, monkeypatch, web_server
):
    """The same recorder as one entry: its channels are asked in turn."""
    web_server.serving = {80}
    gone, working = FakeCoordinator(answers=False), FakeCoordinator(answers=True)
    last = FakeCoordinator(answers=True)
    entry = _entry(hass, coordinators=[gone, working, last])
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] == "create_entry"
    assert [c.refreshes for c in (gone, working, last)] == [1, 1, 1]


async def test_a_wedged_merged_recorder_is_polled_once(hass, monkeypatch, web_server):
    channels = [FakeCoordinator(answers=False) for _ in range(4)]
    entry = _entry(hass, coordinators=channels)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})

    assert result["errors"] == {"base": "still_unreachable"}
    assert sum(channel.refreshes for channel in channels) == 1
    assert len(web_server.asked) == 1


async def test_a_merged_recorder_that_refuses_the_login_is_polled_once(
    hass, monkeypatch, web_server
):
    web_server.serving = {80}
    channels = [FakeCoordinator(answers=False) for _ in range(4)]
    entry = _entry(hass, coordinators=channels)
    for channel in channels:
        channel.refused_for = entry
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    await _flow(hass).async_step_confirm({})

    assert sum(channel.refreshes for channel in channels) == 1


@pytest.mark.parametrize("port,extra", [("443", {}), ("8443", {"use_https": True})])
async def test_an_https_port_is_asked_over_https(
    hass, monkeypatch, web_server, port, extra
):
    entry = _entry(
        hass, port=port, coordinators=[FakeCoordinator(answers=False)], **extra
    )
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    await _flow(hass).async_step_confirm({})

    assert web_server.asked == [(ADDRESS, int(port), True, CHECK_AGAIN_CONNECT_SECONDS)]


async def test_a_waiting_entry_is_tried_when_the_running_one_fails(hass, monkeypatch):
    """And the one that just failed is not asked again straight away."""
    running = FakeCoordinator(answers=False)
    entry = _entry(hass, port="80", coordinators=[running])
    waiting = _entry(hass, port="8080")
    waiting.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await _raise_card(hass, monkeypatch, entry)
    _port(monkeypatch, True)

    async def fake_reload(entry_id):
        assert entry_id == waiting.entry_id
        waiting.mock_state(hass, ConfigEntryState.LOADED)
        return True

    monkeypatch.setattr(hass.config_entries, "async_reload", fake_reload)

    result = await _flow(hass).async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] == "create_entry"
    assert running.refreshes == 1


async def test_a_host_nobody_configures_any_more_aborts(hass, monkeypatch):
    calls = _port(monkeypatch, True)

    result = await _flow(hass).async_step_confirm({})

    assert result["type"] == "abort"
    assert result["reason"] == "not_configured"
    assert result["description_placeholders"] == {"address": ADDRESS}
    assert calls == []
