"""A recorder's "H.265 Auto Switch", as a switch on the recorder's device page.

A sub stream set to H.264 on a DHI-NVR5464-16P-EI kept coming back as H.265
after its camera restarted, four restarts out of four, with no settings change
in the recorder's log. Dahua's support note for the same complaint names this
setting: with it on, the recorder sets a camera to H.265 whenever the camera is
added again. The recorder's own page reads and writes it as
`SyncLocalityConfig.H265Enable`.

Reintroduced one at a time against the real source:

| reintroduced | caught by |
| --- | --- |
| a camera asked for the table | `a_camera_is_not_asked` |
| judged on the read rather than on the key | `a_recorder_without_the_key_gets_no_switch` |
| the retry not registered | `a_table_that_arrives_late_is_announced` |
| a 503 filed as an answer | `a_recorder_that_was_busy_at_setup_is_asked_again` |
| an HTTP error read as an empty table | `a_recorder_that_was_busy_at_setup_is_asked_again` |
| a definite refusal asked again | `a_definite_no_is_not_asked_again` |
| the whole table kept by the poll | `the_poll_keeps_only_the_one_key` |
| a silent read clearing the value | `a_read_that_says_nothing_carries_the_previous_answer` |
| not read yet shown as off | `not_read_yet_is_unknown_rather_than_off` |
| a neighbouring field written | `the_write_names_the_one_field` |
| the answer to the write not checked | `the_write_names_the_one_field` |
| an RPC2 write after a refusal that is not "no such path" | `another_refusal_is_raised` |
| a switch per channel | `the_lowest_channel_that_reported_it_carries_it` |
| the id taken from the carrying channel | `the_id_is_the_recorders` |
| the late answer not looked for by the platform | `an_answer_that_arrives_late_creates_the_switch` |
"""

from types import SimpleNamespace

import pytest
from aiohttp import ClientResponseError
from homeassistant.const import EntityCategory

from custom_components.dahua import DahuaDataUpdateCoordinator, late
from custom_components.dahua import coordinator as coordinator_module
from custom_components.dahua import switch as switch_module
from custom_components.dahua.client import DahuaClient
from custom_components.dahua.switch import DahuaH265AutoSwitch

SERIAL = "CC0000000000D2"
KEY = "table.SyncLocalityConfig.H265Enable"

# What the DHI-NVR5464-16P-EI answers, whole.
TABLE = {
    KEY: "true",
    "table.SyncLocalityConfig.LanguageEnable": "true",
    "table.SyncLocalityConfig.TimeZoneEnable": "true",
    "table.SyncLocalityConfig.VideoStandardEnable": "true",
}
WITHOUT_THE_KEY = {k: v for k, v in TABLE.items() if k != KEY}


class _Device:
    """Answers the one read in order, repeating the last, and records writes."""

    def __init__(self, *answers):
        self._answers = list(answers)
        self.reads = 0
        self.writes = []

    async def async_get_sync_locality(self):
        self.reads += 1
        answer = self._answers[0] if len(self._answers) == 1 else self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    async def async_set_h265_auto_switch(self, enabled):
        self.writes.append(enabled)


def _coordinator(*answers, device_class="NVR", channel=0):
    coordinator = object.__new__(DahuaDataUpdateCoordinator)
    coordinator.client = _Device(*(answers or (TABLE,)))
    coordinator._device_class = device_class
    coordinator._channel = channel
    coordinator._address = "192.168.1.110"
    coordinator._probe_refusals = {}
    coordinator._capability_retries = {}
    coordinator.data = {}
    coordinator.hass = None
    coordinator.config_entry = SimpleNamespace(entry_id="entry-1")
    coordinator.get_serial_number = lambda: "%s_%d" % (SERIAL, channel)
    coordinator.get_device_serial_number = lambda: SERIAL
    return coordinator


# --- who has it --------------------------------------------------------------


async def test_a_recorder_that_reports_the_key_has_it():
    coordinator = _coordinator()

    assert await coordinator._async_probe_h265_auto_switch() is True
    assert coordinator.supports_h265_auto_switch() is True


async def test_a_recorder_without_the_key_gets_no_switch():
    """The neighbouring fields are not evidence, and nor is a 200."""
    for answer in (WITHOUT_THE_KEY, {}):
        coordinator = _coordinator(answer)

        assert await coordinator._async_probe_h265_auto_switch() is False
        assert coordinator.supports_h265_auto_switch() is False
        assert coordinator.probes_that_did_not_answer() == set()


@pytest.mark.parametrize("device_class", ["IPC", "VTO", ""])
async def test_a_camera_is_not_asked(device_class):
    """Only a recorder adds cameras. A camera would be sent a request for it."""
    coordinator = _coordinator(device_class=device_class)

    assert await coordinator._async_probe_h265_auto_switch() is False
    assert coordinator.client.reads == 0


async def test_a_table_that_arrives_late_is_announced(monkeypatch):
    announced = []
    monkeypatch.setattr(
        coordinator_module,
        "async_notify_capability_discovered",
        lambda hass, entry_id, channel_key: announced.append(channel_key),
    )
    coordinator = _coordinator(TimeoutError(), TABLE)
    await coordinator._async_probe_h265_auto_switch()
    assert coordinator.probes_that_did_not_answer() == {"h265_auto_switch"}

    await coordinator._async_retry_unanswered_capabilities()

    assert coordinator.supports_h265_auto_switch() is True
    assert announced == [SERIAL + "_0"]


def _through_the_real_client(monkeypatch, *answers):
    """The coordinator over a real `DahuaClient`, with only its `get` replaced.

    What an HTTP error becomes on the way up is decided in the client, so a
    double standing in for the reader cannot show it (rroller on #1321).
    """
    monkeypatch.setattr(
        coordinator_module, "async_notify_capability_discovered", lambda *args: None
    )
    coordinator = _coordinator()
    client = object.__new__(DahuaClient)
    left, asked = list(answers), []

    async def get(url, verify_ok=False):
        asked.append(url)
        answer = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(answer, int):
            raise ClientResponseError(None, None, status=answer)
        return dict(answer)

    client.get = get
    coordinator.client = client
    return coordinator, asked


@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 429])
async def test_a_recorder_that_was_busy_at_setup_is_asked_again(monkeypatch, status):
    coordinator, asked = _through_the_real_client(monkeypatch, status, TABLE)

    assert await coordinator._async_probe_h265_auto_switch() is False
    await coordinator._async_retry_unanswered_capabilities()

    assert len(asked) == 2
    assert coordinator.supports_h265_auto_switch() is True
    assert coordinator.probes_that_did_not_answer() == set()


@pytest.mark.parametrize("answer", [400, 403, 404, 501, WITHOUT_THE_KEY, {}])
async def test_a_definite_no_is_not_asked_again(monkeypatch, answer):
    """The good table behind it is there to be found if it is."""
    coordinator, asked = _through_the_real_client(monkeypatch, answer, TABLE)

    assert await coordinator._async_probe_h265_auto_switch() is False
    await coordinator._async_retry_unanswered_capabilities()

    assert len(asked) == 1
    assert coordinator.supports_h265_auto_switch() is False


async def test_a_recorder_that_goes_on_failing_is_not_asked_for_ever(monkeypatch):
    coordinator, asked = _through_the_real_client(monkeypatch, 503)

    await coordinator._async_probe_h265_auto_switch()
    for _ in range(coordinator_module.MAX_CAPABILITY_RETRIES + 3):
        await coordinator._async_retry_unanswered_capabilities()

    assert len(asked) == 1 + coordinator_module.MAX_CAPABILITY_RETRIES
    assert coordinator.supports_h265_auto_switch() is False


# --- the poll ----------------------------------------------------------------


async def test_the_poll_keeps_only_the_one_key():
    assert await _coordinator()._async_fetch_h265_auto_switch() == {KEY: "true"}


async def test_a_read_that_says_nothing_carries_the_previous_answer():
    for silence in (TimeoutError(), {}):
        coordinator = _coordinator(silence)
        coordinator.data = {KEY: "true"}

        assert await coordinator._async_fetch_h265_auto_switch() == {KEY: "true"}


async def test_a_failed_first_read_does_not_fail_the_refresh():
    coordinator = _coordinator(ClientResponseError(None, None, status=500))

    assert await coordinator._async_fetch_h265_auto_switch() is None


# --- the entity --------------------------------------------------------------


def _switch(value="true", channel=0):
    entity = object.__new__(DahuaH265AutoSwitch)
    coordinator = _coordinator(channel=channel)
    coordinator.data = {} if value is None else {KEY: value}
    entity._coordinator = entity.coordinator = coordinator
    return entity


def test_it_reads_what_the_recorder_reported():
    assert _switch("true").is_on is True
    assert _switch("false").is_on is False


def test_not_read_yet_is_unknown_rather_than_off():
    assert _switch(None).is_on is None


def test_the_id_is_the_recorders():
    """Whichever channel carries it."""
    assert _switch(channel=0).unique_id == SERIAL + "_h265_auto_switch"
    assert _switch(channel=7).unique_id == SERIAL + "_h265_auto_switch"


def test_it_is_configuration():
    assert _switch().entity_category is EntityCategory.CONFIG


@pytest.mark.parametrize("enabled", [True, False])
async def test_a_press_writes_and_reads_back(enabled):
    entity = _switch("false" if enabled else "true")
    refreshed = []

    async def _refresh():
        refreshed.append(list(entity._coordinator.client.writes))

    entity._coordinator.async_refresh = _refresh

    await (entity.async_turn_on() if enabled else entity.async_turn_off())

    assert refreshed == [[enabled]], "written once, and read back after it"


# --- the write ---------------------------------------------------------------


def _client(status=None):
    client = object.__new__(DahuaClient)
    client._address = "192.168.1.110"
    sent = SimpleNamespace(cgi=[], rpc2=[])

    async def get(url, verify_ok=False):
        sent.cgi.append((url, verify_ok))
        if status is not None:
            raise ClientResponseError(None, None, status=status)
        return {}

    async def rpc2(name, value):
        sent.rpc2.append((name, value))
        return {}

    client.get = get
    client._rpc2_set_config_field = rpc2
    return client, sent


@pytest.mark.parametrize("enabled, word", [(True, "true"), (False, "false")])
async def test_the_write_names_the_one_field(enabled, word):
    client, sent = _client()

    await client.async_set_h265_auto_switch(enabled)

    assert sent.cgi == [
        (
            "/cgi-bin/configManager.cgi?action=setConfig"
            "&SyncLocalityConfig.H265Enable=" + word,
            True,
        )
    ]
    assert sent.rpc2 == []


async def test_a_recorder_with_no_cgi_config_is_written_over_rpc2():
    client, sent = _client(status=404)

    await client.async_set_h265_auto_switch(False)

    assert sent.rpc2 == [("SyncLocalityConfig.H265Enable", False)]


async def test_another_refusal_is_raised():
    """A 403 is the account being refused, which RPC2 would not change."""
    client, sent = _client(status=403)

    with pytest.raises(ClientResponseError):
        await client.async_set_h265_auto_switch(False)

    assert sent.rpc2 == []


# --- one switch, on the recorder's own page ----------------------------------


class _Channel:
    """One channel of a recorder: what `switch.py` asks while deciding.

    Everything but the first block is answered "no", so only this switch and
    the motion one are in play.
    """

    subentry_id = "channel-subentry"

    def __init__(self, channel, reports=True):
        self._channel = channel
        self.reports = reports
        self.data = {KEY: "true"}

    def supports_h265_auto_switch(self):
        return self.reports

    def uses_separate_host_device(self):
        return True

    def get_channel(self):
        return self._channel

    def get_serial_number(self):
        return "%s_%d" % (SERIAL, self._channel)

    def get_device_serial_number(self):
        return SERIAL

    def supports_audio_control(self, key):
        return False

    def supports_audio_input_volume(self):
        return False

    def supports_audio_output_volume(self):
        return False

    def supports_audio_in_denoise(self):
        return False

    def audio_control_owner(self, key):
        return None

    def supports_cloud_connection(self):
        return False

    def is_indoor_monitor_without_video(self):
        return False

    def creates_siren_entity(self):
        return False

    def uses_recorder_deterrence(self):
        return False

    def supports_smart_motion_detection(self):
        return False

    def supports_smart_motion_detection_amcrest(self):
        return False

    def supports_privacy_mode(self):
        return False

    def supports_alarm_output(self):
        return False

    def supports_disarming_linkage(self):
        return False

    def supports_intelli_tour(self):
        return False

    def supports_event_notifications(self):
        return False

    def supports_vth_phone_setting(self, field):
        return False

    def supports_video_image_control(self, field):
        return False

    def supports_video_widget_overlay(self, field):
        return False

    def get_ivs_rules(self):
        return []


def _entry(channels):
    return SimpleNamespace(
        entry_id="entry-1",
        runtime_data={c.get_channel(): c for c in channels},
        async_on_unload=lambda unsub: None,
    )


async def _set_up(hass, channels):
    added = []

    def add(entities, update_before_add=False, *, config_subentry_id=None):
        added.extend((entity, config_subentry_id) for entity in entities)

    await switch_module.async_setup_entry(hass, _entry(channels), add)
    return lambda: [
        (entity._coordinator.get_channel(), where)
        for entity, where in added
        if isinstance(entity, DahuaH265AutoSwitch)
    ]


async def test_one_switch_on_the_recorder_itself(hass):
    """Filed under no channel's subentry, which is the recorder's own page."""
    switches = await _set_up(hass, [_Channel(n) for n in range(4)])

    assert switches() == [(0, None)]


def test_the_lowest_channel_that_reported_it_carries_it():
    channels = [_Channel(4), _Channel(1, reports=False), _Channel(2)]

    assert switch_module._h265_auto_switch_reporter(channels) is channels[2]
    assert switch_module._h265_auto_switch_reporter([_Channel(0, False)]) is None


async def test_a_recorder_that_does_not_report_it_gets_none(hass):
    assert (await _set_up(hass, [_Channel(0, reports=False)]))() == []


async def test_an_answer_that_arrives_late_creates_the_switch(hass):
    """And a lower channel answering after that does not add a second."""
    channels = [_Channel(0, reports=False), _Channel(1, reports=False)]
    switches = await _set_up(hass, channels)
    assert switches() == []

    for channel in (channels[1], channels[0]):
        channel.reports = True
        late.async_notify_capability_discovered(
            hass, "entry-1", channel.get_serial_number()
        )
        await hass.async_block_till_done()

    assert switches() == [(1, None)]
