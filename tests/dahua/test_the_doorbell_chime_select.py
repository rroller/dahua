"""The select that chooses a doorbell's chime, or silences it (#1258).

@prashker's AD410 has an old battery, and in the cold the mechanical chime
draws enough to shut the doorbell down. Home Assistant is what announces a
press in that house, so the chime is not needed, but the Amcrest app offers
Mechanical or Digital and no Off.

What decides the design, all measured by @prashker on that AD410 and read
back over CGI each time:

* `Type=1, Time=0` is the mechanical chime, the app's own write.
* `Type=2, Time=5` is the digital chime with the app's 5 second option.
* `Type=-1, Time=0` silenced the mechanical chime, and the press still
  reached Home Assistant.
* `Enable=false` with the mechanical values left the chime ringing, so
  Enable decides nothing and is not written.
* With `Type=-1` the app's chime page still opened, and choosing Mechanical
  there put back `Enable=true, Type=1, Time=0`. So it can be undone from
  either side.

And the table is not on every device. A VTO2000A answers HTTP 500 `Error`,
and a DHI-NVR5464 answers 403 `Authority:check failure` (both measured).
`async_get_config` turns either into `{}`, so the probe judges on the key.

Reintroduced one at a time against the real source:

| reintroduced | caught by |
| --- | --- |
| the probe judging on the read not raising | `a_device_without_the_table_gets_no_select` |
| the probe asking a device that is not a doorbell | `a_camera_is_not_asked` |
| the registry entry removed | `a_table_that_arrives_late_gates_the_select` |
| the poll returning the whole table | `the_poll_keeps_the_two_keys_the_select_reads` |
| `None` written as Type 0 | `none_writes_the_measured_silence` |
| Time left out of the write | `each_option_writes_its_measured_pair` |
| the select not created where the probe said yes | `a_doorbell_with_the_table_gets_the_select` |
| the table left out of the backup | `every_table_the_integration_writes_is_backed_up` |
| setup never asking | `a_doorbell_is_asked_for_its_chime_at_setup` (test_what_setup_probes) |
| the poll never reading, or reading without the select platform | `the_doorbell_chime_polls_only_for_its_select` (test_poll_skips_unused) |
"""

import pytest
from aiohttp import ClientResponseError
from homeassistant.const import EntityCategory

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua import coordinator as coordinator_module
from custom_components.dahua import select as select_module
from custom_components.dahua.const import (
    BACKED_UP_TABLES,
    DOORBELL_CHIME_OPTIONS,
)
from custom_components.dahua.coordinator import (
    DOORBELL_CHIME_TIME,
    DOORBELL_CHIME_TYPE,
    RETRYABLE_CAPABILITIES,
)

ADDRESS = "192.168.1.108"
SERIAL = "AD410000000001"

# What the AD410 answers with its mechanical chime.
MECHANICAL = {
    "table.ExternalDoorBell.Enable": "true",
    "table.ExternalDoorBell.Time": "0",
    "table.ExternalDoorBell.Type": "1",
}
DIGITAL = {
    "table.ExternalDoorBell.Enable": "true",
    "table.ExternalDoorBell.Time": "5",
    "table.ExternalDoorBell.Type": "2",
}
SILENT = {
    "table.ExternalDoorBell.Enable": "true",
    "table.ExternalDoorBell.Time": "0",
    "table.ExternalDoorBell.Type": "-1",
}
# What a VTO2000A's 500 and an NVR5464's 403 arrive as.
NO_TABLE: dict = {}
# A neighbouring-but-wrong shape: an indexed row is not the unindexed key the
# select reads, and must not pass for it.
INDEXED = {"table.ExternalDoorBell[0].Type": "1"}


class _Device:
    """The one read this capability comes from, as the test dictates.

    Consumed in order, the last entry repeating, so a test can say "silent,
    then it answers" without counting calls.
    """

    def __init__(self, answers=(MECHANICAL,)):
        self._answers = list(answers)
        self.reads = 0
        self.writes = []

    async def async_get_external_doorbell(self):
        self.reads += 1
        answer = self._answers[0] if len(self._answers) == 1 else self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    async def async_set_doorbell_chime(self, option):
        self.writes.append(option)


def _coordinator(answers=(MECHANICAL,), doorbell=True):
    coordinator = object.__new__(DahuaDataUpdateCoordinator)
    coordinator.client = _Device(answers)
    coordinator._channel = 0
    coordinator._address = ADDRESS
    coordinator._supports_doorbell_chime = False
    coordinator._probe_refusals = {}
    coordinator._capability_retries = {}
    coordinator.data = {}
    coordinator.hass = None
    coordinator.config_entry = type("E", (), {"entry_id": "entry-1"})()
    coordinator.get_serial_number = lambda: SERIAL
    coordinator.is_doorbell = lambda: doorbell
    return coordinator


@pytest.fixture
def discoveries(monkeypatch):
    """What the coordinator announced, patched where it looks the name up."""
    announced = []
    monkeypatch.setattr(
        coordinator_module,
        "async_notify_capability_discovered",
        lambda hass, entry_id, channel_key: announced.append((entry_id, channel_key)),
    )
    return announced


# --- what the probe concludes ------------------------------------------------


async def test_a_doorbell_with_the_table_gets_the_select_flag():
    coordinator = _coordinator()

    assert await coordinator._async_probe_doorbell_chime() is True
    assert coordinator.supports_doorbell_chime() is True


@pytest.mark.parametrize("answer", [NO_TABLE, INDEXED], ids=["refused", "indexed"])
async def test_a_device_without_the_table_gets_no_select(answer):
    """The VTO2000A's 500 reaches the probe as `{}`, as the NVR's 403 does.
    Only the key can tell them from a doorbell that has the table."""
    coordinator = _coordinator((answer,))

    assert await coordinator._async_probe_doorbell_chime() is False
    assert coordinator.supports_doorbell_chime() is False


async def test_a_camera_is_not_asked():
    """Nothing but a doorbell has a chime, and every other device measured
    refuses the table, so asking it costs a refusal and buys nothing."""
    coordinator = _coordinator(doorbell=False)

    assert await coordinator._async_probe_doorbell_chime() is False
    assert coordinator.client.reads == 0
    assert coordinator.probes_that_did_not_answer() == set()


async def test_an_answer_is_not_asked_for_again():
    for answer in (MECHANICAL, NO_TABLE):
        coordinator = _coordinator((answer,))
        await coordinator._async_probe_doorbell_chime()
        assert coordinator.probes_that_did_not_answer() == set()


async def test_silence_leaves_the_question_open():
    coordinator = _coordinator((TimeoutError(),))

    assert await coordinator._async_probe_doorbell_chime() is False
    assert coordinator.probes_that_did_not_answer() == {"doorbell_chime"}


# --- the retry ---------------------------------------------------------------


def test_the_capability_is_in_the_retry_registry():
    assert "doorbell_chime" in RETRYABLE_CAPABILITIES


async def test_a_table_that_arrives_late_gates_the_select(discoveries):
    """Through the real registry, so deleting its entry fails this."""
    coordinator = _coordinator((TimeoutError(), MECHANICAL))
    await coordinator._async_probe_doorbell_chime()
    assert coordinator.supports_doorbell_chime() is False

    await coordinator._async_retry_unanswered_capabilities()

    assert coordinator.supports_doorbell_chime() is True
    assert discoveries, "the platform is never told, so no select is created"


# --- the poll ----------------------------------------------------------------


async def test_the_poll_keeps_the_two_keys_the_select_reads():
    coordinator = _coordinator((DIGITAL,))

    fetched = await coordinator._async_fetch_doorbell_chime()

    assert fetched == {DOORBELL_CHIME_TYPE: "2", DOORBELL_CHIME_TIME: "5"}


async def test_a_read_that_says_nothing_carries_the_previous_answer():
    """A momentary refusal must not show the chime as unknown."""
    coordinator = _coordinator((SILENT, TimeoutError()))
    coordinator.data = await coordinator._async_fetch_doorbell_chime()

    fetched = await coordinator._async_fetch_doorbell_chime()

    assert fetched == {DOORBELL_CHIME_TYPE: "-1", DOORBELL_CHIME_TIME: "0"}


async def test_a_refused_read_does_not_fail_the_refresh():
    """The fan-out has no `return_exceptions` (#1006, #1024)."""
    coordinator = _coordinator((ClientResponseError(None, None, status=500),))

    assert await coordinator._async_fetch_doorbell_chime() is None


# --- reading which chime ------------------------------------------------------


@pytest.mark.parametrize(
    "table, option",
    [(MECHANICAL, "mechanical"), (DIGITAL, "digital"), (SILENT, "none")],
)
def test_the_option_is_read_from_type(table, option):
    coordinator = _coordinator()
    coordinator.data = table

    assert coordinator.get_doorbell_chime() == option


@pytest.mark.parametrize("value", ["0", "3", ""])
def test_a_type_no_option_writes_reads_as_unknown(value):
    """Not as one of the options, which would claim a choice nobody made."""
    coordinator = _coordinator()
    coordinator.data = {DOORBELL_CHIME_TYPE: value}

    assert coordinator.get_doorbell_chime() is None


def test_nothing_read_yet_is_unknown():
    assert _coordinator().get_doorbell_chime() is None


# --- the write ----------------------------------------------------------------


class _Recording:
    def __init__(self):
        self.urls = []

    async def get(self, url, verify_ok=False):
        self.urls.append((url, verify_ok))
        return {}


def _client():
    from custom_components.dahua.client import DahuaClient

    client = object.__new__(DahuaClient)
    recording = _Recording()
    client.get = recording.get
    client._address = ADDRESS
    return client, recording


SET = "/cgi-bin/configManager.cgi?action=setConfig&"


@pytest.mark.parametrize(
    "option, url",
    [
        ("mechanical", SET + "ExternalDoorBell.Type=1&ExternalDoorBell.Time=0"),
        ("digital", SET + "ExternalDoorBell.Type=2&ExternalDoorBell.Time=5"),
        ("none", SET + "ExternalDoorBell.Type=-1&ExternalDoorBell.Time=0"),
    ],
)
async def test_each_option_writes_its_measured_pair(option, url):
    """The exact URL: a setConfig naming a field the device lacks answers OK."""
    client, recording = _client()

    await client.async_set_doorbell_chime(option)

    assert recording.urls == [(url, True)]


async def test_none_writes_the_measured_silence():
    """Type -1 is what silenced the AD410. Type 0 was never tried."""
    client, recording = _client()

    await client.async_set_doorbell_chime("none")

    ((url, _verify_ok),) = recording.urls
    assert "ExternalDoorBell.Type=-1&" in url
    assert "Enable" not in url, "Enable=false left the chime ringing"


async def test_an_option_it_does_not_know_is_refused_before_anything_is_sent():
    client, recording = _client()

    with pytest.raises(ValueError):
        await client.async_set_doorbell_chime("off")

    assert recording.urls == []


def test_the_table_is_in_the_backup():
    assert "ExternalDoorBell" in BACKED_UP_TABLES


# --- the entity --------------------------------------------------------------


def _select(table):
    entity = object.__new__(select_module.DahuaDoorbellChimeSelect)
    coordinator = _coordinator()
    coordinator.data = table
    entity._coordinator = coordinator
    entity.coordinator = coordinator
    return entity


def test_the_select_offers_the_three_measured_options():
    assert _select(MECHANICAL).options == ["mechanical", "digital", "none"]
    assert list(DOORBELL_CHIME_OPTIONS) == ["mechanical", "digital", "none"]


def test_the_select_shows_what_the_device_holds():
    assert _select(SILENT).current_option == "none"
    assert _select(MECHANICAL).current_option == "mechanical"


def test_the_select_is_configuration():
    assert _select(MECHANICAL).entity_category is EntityCategory.CONFIG


def test_the_select_names_itself_through_the_translation_file():
    assert _select(MECHANICAL).translation_key == "doorbell_chime"


def test_the_unique_id_is_the_serial_and_the_key():
    assert _select(MECHANICAL).unique_id == SERIAL + "_doorbell_chime"


async def test_choosing_none_writes_it_and_refreshes():
    entity = _select(MECHANICAL)
    refreshed = []

    async def refresh():
        refreshed.append(True)

    entity._coordinator.async_refresh = refresh

    await entity.async_select_option("none")

    assert entity._coordinator.client.writes == ["none"]
    assert refreshed == [True]


# --- which devices get one ----------------------------------------------------


async def test_a_doorbell_with_the_table_gets_the_select(monkeypatch):
    """Through the platform's own build, so a select the probe said yes to
    but `async_setup_entry` never creates fails here."""
    built = {}

    async def capture(hass, entry, build, add, coordinators):
        built["build"] = build

    monkeypatch.setattr(select_module, "async_add_and_keep_watching", capture)
    await select_module.async_setup_entry(None, object(), lambda *a, **k: None)
    build = built["build"]

    for supports, expected in ((True, True), (False, False)):
        coordinator = _PlatformCoordinator(supports)
        devices = await build(coordinator)
        has = any(
            isinstance(d, select_module.DahuaDoorbellChimeSelect) for d in devices
        )
        assert has is expected


class _PlatformCoordinator:
    """What select.py asks a coordinator while deciding what to create.

    Everything else answers no, so the only select this can produce is the one
    under test, and a camera without presets produces no preset select.
    """

    def __init__(self, chime):
        self._chime = chime
        self.data = dict(MECHANICAL)

    def supports_doorbell_chime(self):
        return self._chime

    def get_serial_number(self):
        return SERIAL

    def is_indoor_monitor_without_video(self):
        """Yes only so the preset branch is skipped, which would ask a client."""
        return True

    def get_model(self):
        return "AD410"

    def reported_device_class(self):
        return "DB"

    def get_vth_camera_links(self):
        return {}

    def is_amcrest_doorbell(self):
        return False

    def is_indoor_monitor(self):
        return False

    def supports_security_light(self):
        return False

    def supports_day_night_color(self):
        return False

    def supports_exposure_anti_flicker(self):
        return False

    def supports_exposure_mode(self):
        return False

    def supports_profile_management(self):
        return False

    def supports_image_option(self, field):
        return False

    def supports_video_color(self, field):
        return False

    def supports_video_image_control(self, field):
        return False

    def supports_infrared_light(self):
        return False

    def supports_lighting_schemes(self):
        return False

    def supports_smart_motion_detection(self):
        return False
