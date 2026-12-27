"""Configure pytest for dahua integration tests."""

import asyncio

import pytest

# Re-export fixtures from pytest-homeassistant-custom-component
pytest_plugins = ["pytest_homeassistant_custom_component"]


@pytest.fixture(autouse=True)
def _clear_shared_host_reads():
    """The host read caches are module state and hold tasks.

    A task left behind by one test belongs to that test's event loop, so this
    has to be cleared for every test, not just the ones that know about it. The
    load reading is the same shape -- a _SharedRead, good for thirty seconds --
    so a leaked one is usable from a later test, on a loop that has gone.
    """
    from custom_components.dahua import client as client_module

    client_module._HOST_CACHE.clear()
    client_module._HOST_LIMITS.clear()
    client_module._HOST_MOVE_LIMITS.clear()
    client_module._HOST_REMOTE_IVS_LOCKS.clear()
    client_module._HOST_LIGHTING_SCHEME_LOCKS.clear()
    client_module._HOST_VIDEO_IN_MODE_LOCKS.clear()
    client_module._HOST_RPC2_CONFIG_WRITE_LOCKS.clear()
    client_module._HOST_SPEAKER_LOCKS.clear()
    client_module._HOST_VTH_PHONE_LOCKS.clear()
    client_module._HOST_VTO_INFO_LOCKS.clear()
    client_module._HOST_SYSTEM_LOAD.clear()
    from custom_components.dahua import coordinator as coordinator_module

    coordinator_module._HOST_UNPLAYABLE.clear()
    yield
    client_module._HOST_CACHE.clear()
    client_module._HOST_LIMITS.clear()
    client_module._HOST_MOVE_LIMITS.clear()
    client_module._HOST_REMOTE_IVS_LOCKS.clear()
    client_module._HOST_LIGHTING_SCHEME_LOCKS.clear()
    client_module._HOST_VIDEO_IN_MODE_LOCKS.clear()
    client_module._HOST_RPC2_CONFIG_WRITE_LOCKS.clear()
    client_module._HOST_SPEAKER_LOCKS.clear()
    client_module._HOST_VTH_PHONE_LOCKS.clear()
    client_module._HOST_VTO_INFO_LOCKS.clear()
    client_module._HOST_SYSTEM_LOAD.clear()
    coordinator_module._HOST_UNPLAYABLE.clear()


@pytest.fixture(autouse=True)
def _clear_channel_numbering():
    """Whether a device numbers from zero is decided once and cached per device.

    That is the point of it, and it means one test's answer would otherwise be
    inherited by the next. The locks go too, because a lock belongs to the loop
    it was created on.
    """
    from custom_components import dahua as dahua_module

    dahua_module._HOST_CHANNEL_BASE.clear()
    dahua_module._HOST_CHANNEL_BASE_LOCKS.clear()
    yield
    dahua_module._HOST_CHANNEL_BASE.clear()
    dahua_module._HOST_CHANNEL_BASE_LOCKS.clear()


@pytest.fixture(autouse=True)
def _clear_host_uptime():
    """Keep host-wide uptime samples and their locks within one test loop."""
    from custom_components import dahua as dahua_module

    dahua_module._HOST_UPTIME_STATE.clear()
    dahua_module._HOST_UPTIME_LOCKS.clear()
    yield
    dahua_module._HOST_UPTIME_STATE.clear()
    dahua_module._HOST_UPTIME_LOCKS.clear()


@pytest.fixture(autouse=True)
def _clear_lighting_recovery_files():
    """The lock and cache the lighting recovery stores share per file.

    Shared so that a recorder's twelve channel coordinators, which each build
    their own store object over one file, do not each cache it. That makes it
    module state keyed by config entry id, and two tests using the same entry
    id would otherwise read each other's. The lock goes with it, because a
    lock belongs to the loop it was created on.
    """
    from custom_components.dahua import illuminator_restore

    illuminator_restore._FILES.clear()
    yield
    illuminator_restore._FILES.clear()


@pytest.fixture(autouse=True)
def _clear_host_failures():
    """Which hosts are failing is module state, keyed by address.

    A successful poll withdraws the host's repair issues when its address is in
    there, through the coordinator's `hass`. The poll doubles in
    test_poll_skips_unused.py and test_ivs_rules.py use 10.0.0.5 and a
    SimpleNamespace for `hass`, so a 10.0.0.5 left behind by another test on the
    same worker failed their polls with "unhashable type: 'types.SimpleNamespace'",
    at random under `-n auto`. Reproduced by seeding the address before a poll.
    """
    from custom_components import dahua as dahua_module

    from custom_components.dahua import host as host_module

    dahua_module._HOST_FAILURES.clear()
    host_module._HOST_AUTH_BUDGET_EXHAUSTIONS.clear()
    host_module._HOST_AUTH_BUDGET_EXHAUSTED_MARK.clear()
    yield
    dahua_module._HOST_FAILURES.clear()
    host_module._HOST_AUTH_BUDGET_EXHAUSTIONS.clear()
    host_module._HOST_AUTH_BUDGET_EXHAUSTED_MARK.clear()


@pytest.fixture(autouse=True)
async def _clear_shared_rpc2():
    """The RPC2 registry holds a login task and a keepalive task.

    Both belong to the event loop of the test that made them, so leaving one
    behind hands the next test a task it cannot await -- the same reason the
    shared read cache is cleared above.

    Cancelling is not enough on its own. cancel() only schedules the
    cancellation, so the task stays pending until the loop gets a turn, and
    Home Assistant's own teardown then fails the test for leaving a lingering
    task. Hence awaiting them, and hence this fixture being async.
    """
    from custom_components.dahua import client as client_module

    async def _drain():
        cancelled = []
        for holder in list(client_module._HOST_RPC2.values()):
            if holder.keepalive is not None:
                holder.keepalive.cancel()
                cancelled.append(holder.keepalive)
            session = getattr(holder, "session", None)
            if session is not None and not session.closed:
                session.connector.close()
        client_module._HOST_RPC2.clear()
        client_module._HOST_RPC2_UNAVAILABLE.clear()
        # Which (host, table) pairs a device has refused is module state too, and
        # it was the one set here that nothing cleared: a test that made a device
        # refuse a table taught every later test the same thing, so a later read
        # of it skipped RPC2 for a reason that test never set up.
        client_module._RPC2_TABLE_UNAVAILABLE.clear()
        # And which hosts have been seen to lose a table to an RPC2 field
        # write, which the write fallback latches for the life of the process.
        client_module._HOST_RPC2_WRITES_UNSAFE.clear()
        if cancelled:
            await asyncio.gather(*cancelled, return_exceptions=True)

    await _drain()
    yield
    await _drain()


@pytest.fixture(autouse=True)
async def _stop_shared_event_streams():
    """One event stream per host, each owning a task that outlives its test.

    Same reasoning as the RPC2 keepalive above: the task has to be awaited
    after cancelling, not merely cancelled, or the test fails in teardown for
    leaving it pending.
    """
    from custom_components import dahua as dahua_module

    async def _drain():
        cancelled = []
        for stream in list(dahua_module._HOST_STREAMS.values()):
            task = getattr(stream, "_task", None)
            if task is not None and not task.done():
                task.cancel()
                cancelled.append(task)
        dahua_module._HOST_STREAMS.clear()
        if cancelled:
            await asyncio.gather(*cancelled, return_exceptions=True)

    await _drain()
    yield
    await _drain()


@pytest.fixture(autouse=True)
def _clear_rpc2_event_state():
    """What the RPC2 poll last reported active is module state, per host.

    It has to survive a poller restart -- that is the point of it -- so it also
    survives a test, and one test's active event would otherwise be inherited as
    another's stale Start.
    """
    from custom_components import dahua as dahua_module
    from custom_components.dahua import client as client_module

    def _drain():
        client_module._HOST_RPC2_EVENT_STATE.clear()
        # The poller's description of itself, which diagnostics reads. Same reasoning:
        # it is keyed by host and outlives a restart, so it outlives a test too.
        client_module._HOST_RPC2_EVENT_POLL.clear()
        # And which channels have already had a capability refusal reported, or one
        # test's refusal silences the warning another test is asserting on.
        dahua_module._CAPABILITY_REFUSALS_REPORTED.clear()

    _drain()
    yield
    _drain()


@pytest.fixture(autouse=True)
def _clear_cgi_config_absent():
    """Which hosts have no CGI config endpoint is learnt once, per host.

    It is module state so one 404 teaches every later read, which also means one
    test would otherwise teach the next -- and a test that expected a CGI call
    would silently get an RPC2 one.
    """
    from custom_components.dahua import client as client_module

    from custom_components.dahua import request_tally

    client_module._HOST_CGI_CONFIG_ABSENT.clear()
    client_module._LIGHTING_LEFT_OUT.clear()
    client_module._HOST_CGI_UNREADABLE.clear()
    request_tally.clear()
    yield
    client_module._HOST_CGI_CONFIG_ABSENT.clear()
    client_module._LIGHTING_LEFT_OUT.clear()
    client_module._HOST_CGI_UNREADABLE.clear()
    request_tally.clear()


@pytest.fixture(autouse=True)
def _clear_refused_controls():
    """What a device has refused is learnt once, per channel and per control.

    Same trap as the fixture above, with sharper teeth: one test that makes the
    device answer 403 would leave every later test's press failing fast without
    sending anything, and the mode select unavailable. That reads as the code
    under test being broken.
    """
    from custom_components.dahua.refusals import forget

    forget()
    yield
    forget()


@pytest.fixture
def no_reply_deadline_left_running(monkeypatch):
    """Stop the reply deadline of every doorbell client a test leaves waiting.

    Sending a login step or a keepalive arms a timer for the answer (#1255),
    and tests that drive the DHIP client stop part way through a
    conversation. Home Assistant fails a test that ends with a timer pending.
    Asked for by name, so a test about the deadline itself is not touched.
    """
    from custom_components.dahua.vto import DahuaVTOClient

    waiting = []
    arm = DahuaVTOClient._expect_a_reply

    def _arm_and_remember(self, what, request_id):
        waiting.append(self)
        arm(self, what, request_id)

    monkeypatch.setattr(DahuaVTOClient, "_expect_a_reply", _arm_and_remember)
    yield
    for client in waiting:
        client._stop_expecting_a_reply()
