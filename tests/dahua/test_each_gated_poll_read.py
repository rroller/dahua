"""The poll's gated reads that no test reached, and the two handlers that keep
a failed optional read from taking the refresh down.

Each read is asked only when setup found the capability AND a platform that
reads the answer is on. Both halves are pinned here, by the exact client
method (or, for Encode, the exact table) the poll sends, because a read gated
on the wrong flag looks exactly like one gated on the right one until a device
is asked for a table it does not serve, every poll, for ever.

Built on the coordinator from test_poll_skips_unused, which already sets every
other capability, so each test changes only the flag it is about.
"""

import logging
import time

import pytest

from custom_components.dahua.const import LIGHT, NUMBER, SELECT, SENSOR, SWITCH

from .test_poll_skips_unused import _coordinator


class _ArgsClient:
    """Records each call with its positional arguments, so a read named by a
    table (async_get_config("Encode")) can be told from the other tables the
    same method fetches."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        async def call(*args, **kwargs):
            self.calls.append((name, args))
            return {}

        return call

    def names(self):
        return [name for name, _ in self.calls]


def _poller(**options):
    c = _coordinator(**options)
    c.client = _ArgsClient()
    return c


# --- one row per gated read --------------------------------------------------
#
# (capability set on the coordinator, platform options that must stop the
#  read, the exact call the poll makes)

ENCODE = ("async_get_config", ("Encode",))


def _audio_owner(name):
    return {"_audio_control_owners": {name: 0}}


GATED = [
    pytest.param(
        {"_encode_audio_keys": ("table.Encode[0].MainFormat[0].AudioEnable",)},
        [SWITCH, SELECT],
        ENCODE,
        id="encode-audio",
    ),
    pytest.param(
        {"_supports_cloud_connection": True},
        [SWITCH],
        ("async_get_cloud_connection", ()),
        id="cloud-connection",
    ),
    pytest.param(
        {"_supports_h265_auto_switch": True},
        [SWITCH],
        ("async_get_sync_locality", ()),
        id="h265-auto-switch",
    ),
    pytest.param(
        {"_supports_intelli_tour": True},
        [SWITCH],
        ("async_get_intelli_tour", ()),
        id="intelli-tour",
    ),
    pytest.param(
        {"_supports_system_load": True},
        [SENSOR],
        ("async_get_system_load", ()),
        id="system-load",
    ),
    pytest.param(
        {"_supports_lighting_scheme_illuminator": True},
        [LIGHT],
        ("async_get_lighting_scheme", ()),
        id="lighting-scheme",
    ),
    pytest.param(
        {"_vth_phone_fields": frozenset({"RingVolume"})},
        [SWITCH, NUMBER],
        ("async_probe_video_talk_phone_general", ()),
        id="monitor-phone-settings",
    ),
    pytest.param(
        _audio_owner("microphone_volume"),
        [NUMBER],
        ("async_get_audio_config", ()),
        id="audio-percentage",
    ),
    pytest.param(
        _audio_owner("noise_filter"),
        [SWITCH],
        ("async_get_audio_config", ()),
        id="audio-boolean",
    ),
]


def _made(c, call):
    name, args = call
    return any(n == name and a[: len(args)] == args for n, a in c.client.calls)


@pytest.mark.parametrize("capability, platforms, call", GATED)
async def test_the_read_is_made_when_setup_found_it(capability, platforms, call):
    c = _poller()
    for attribute, value in capability.items():
        setattr(c, attribute, value)

    await c._async_update_data()

    assert _made(c, call), f"{call} was not asked; asked {c.client.names()}"


@pytest.mark.parametrize("capability, platforms, call", GATED)
async def test_the_read_is_not_made_when_setup_did_not(capability, platforms, call):
    """The control: the same poll without the capability does not ask, so the
    test above is about the flag and not about something else asking."""
    c = _poller()

    await c._async_update_data()

    assert not _made(c, call), f"{call} was asked of a device that lacks it"


@pytest.mark.parametrize("capability, platforms, call", GATED)
async def test_the_read_is_not_made_when_no_platform_reads_it(
    capability, platforms, call
):
    c = _poller(**{platform: False for platform in platforms})
    for attribute, value in capability.items():
        setattr(c, attribute, value)

    await c._async_update_data()

    assert not _made(c, call), f"{call} was asked with {platforms} off"


@pytest.mark.parametrize("platform", [SWITCH, NUMBER])
async def test_monitor_phone_settings_need_only_one_reader(platform):
    """Do-not-disturb is a switch and the volumes are numbers, so either
    platform alone still needs the table."""
    c = _poller(**{platform: False})
    c._vth_phone_fields = frozenset({"RingVolume"})

    await c._async_update_data()

    assert "async_probe_video_talk_phone_general" in c.client.names()


async def test_an_amcrest_doorbell_reads_its_light_for_the_light_platform():
    c = _poller()
    c.is_amcrest_doorbell = lambda: True

    await c._async_update_data()

    assert "async_get_light_global_enabled" in c.client.names()

    c = _poller(light=False)
    c.is_amcrest_doorbell = lambda: True
    await c._async_update_data()
    assert "async_get_light_global_enabled" not in c.client.names()

    c = _poller()
    c.is_amcrest_doorbell = lambda: False
    await c._async_update_data()
    assert "async_get_light_global_enabled" not in c.client.names()


# --- the recorder's disks, at most hourly -------------------------------------


def _disks(c, last_refresh):
    refreshed = []

    async def _refresh():
        refreshed.append(1)

    c._storage_disks = [{"Name": "/dev/sda"}]
    c._storage_last_refresh = last_refresh
    c._async_refresh_storage = _refresh
    return refreshed


async def test_the_disks_are_read_again_after_an_hour():
    c = _poller()
    refreshed = _disks(c, time.time() - 3601)

    await c._async_update_data()

    assert refreshed == [1]


async def test_the_disks_are_not_read_again_within_the_hour():
    """Each read is a login the recorder logs (#745)."""
    c = _poller()
    refreshed = _disks(c, time.time() - 3500)

    await c._async_update_data()

    assert refreshed == []


async def test_no_disks_found_at_setup_means_none_asked_for():
    c = _poller()
    refreshed = _disks(c, 0.0)
    c._storage_disks = []

    await c._async_update_data()

    assert refreshed == []


# --- the cloud upgrade record ------------------------------------------------


def _cloud(c, answer):
    c._supports_cloud_upgrade = True
    c._cloud_firmware_version = "2.800.0000000.1.R"
    c._cloud_upgrade_checked_at = None

    async def _read():
        if isinstance(answer, Exception):
            raise answer
        return answer

    c.client.async_get_cloud_upgrade_info = _read


async def test_the_cloud_record_names_the_newer_firmware():
    c = _poller()
    _cloud(c, {"LastVersion": "2.840.0000000.5", "LastSubVersion": "R"})

    await c._async_update_data()

    assert c._cloud_firmware_version == "2.840.0000000.5.R"
    assert c._cloud_upgrade_checked_at is not None


async def test_a_record_naming_nothing_keeps_the_last_answer():
    c = _poller()
    _cloud(c, {})

    await c._async_update_data()

    assert c._cloud_firmware_version == "2.800.0000000.1.R"


async def test_a_failed_cloud_read_does_not_fail_the_poll():
    """Stamped anyway, so a device that starts refusing is asked again after
    the refresh interval, not on every poll, and the last answer stands."""
    c = _poller()
    _cloud(c, RuntimeError("refused"))

    data = await c._async_update_data()

    assert isinstance(data, dict)
    assert c._cloud_firmware_version == "2.800.0000000.1.R"
    assert c._cloud_upgrade_checked_at is not None


# --- the illuminator's own recovery record -----------------------------------


async def test_a_failed_reconcile_does_not_take_the_camera_offline(caplog):
    """The record is Home Assistant's own local storage. Failing to tidy it is
    not a reason for the camera to go unavailable."""
    c = _poller()
    c._supports_lighting_scheme_illuminator = True

    async def _reconcile():
        raise OSError("disk full")

    c.client.async_reconcile_lighting_scheme_restore_modes = _reconcile

    with caplog.at_level(logging.WARNING, logger="custom_components.dahua"):
        data = await c._async_update_data()

    assert isinstance(data, dict)
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING
        and r.getMessage() == "Could not reconcile stale illuminator recovery state"
    ] == ["Could not reconcile stale illuminator recovery state"]


async def test_a_reconcile_that_works_says_nothing(caplog):
    c = _poller()
    c._supports_lighting_scheme_illuminator = True

    with caplog.at_level(logging.WARNING, logger="custom_components.dahua"):
        await c._async_update_data()

    assert "async_reconcile_lighting_scheme_restore_modes" in c.client.names()
    # Only the integration's own lines. asyncio's slow-callback warning names
    # the running task, which is this test, so under load it carried the word
    # "reconcile" from the test's own name and failed it.
    assert not [
        r
        for r in caplog.records
        if r.name.startswith("custom_components.dahua")
        and "reconcile" in r.getMessage()
    ]


# --- the day/night profile read ----------------------------------------------


def _profile(c, answer):
    c._supports_profile_mode = True
    c.is_doorbell = lambda: False

    async def _read():
        if isinstance(answer, Exception):
            raise answer
        return answer

    c.client.async_get_video_in_mode = _read


async def test_a_channel_the_table_rejected_keeps_its_profile():
    """A VideoInMode answer that marks this channel's row as ambiguous names no
    profile for it, so the one already known stands."""
    from custom_components.dahua.profile import _video_in_mode_rejected_key

    c = _poller()
    c._profile_mode = "1"
    _profile(
        c,
        {
            "table.VideoInMode[0].Config[0]": "0",
            _video_in_mode_rejected_key(0): True,
        },
    )

    await c._async_update_data()

    assert c._profile_mode == "1"


async def test_an_unrejected_channel_takes_the_profile_it_reads():
    """The control for the test above: the same answer without the marker does
    replace the profile."""
    c = _poller()
    c._profile_mode = "1"
    _profile(c, {"table.VideoInMode[0].Config[0]": "0"})

    await c._async_update_data()

    assert c._profile_mode == "0"


async def test_a_failed_profile_read_holds_only_what_was_shown():
    """The last displayed profile is held for one failed poll, field by field.
    A field the last poll never had is not invented."""
    c = _poller()
    c._supports_exposure_mode = True
    c.data = {"table.VideoInMode[0].Config[0]": "2"}
    _profile(c, RuntimeError("refused"))

    data = await c._async_update_data()

    assert data["table.VideoInMode[0].Config[0]"] == "2"
    assert "table.VideoInMode[0].ConfigEx" not in data
