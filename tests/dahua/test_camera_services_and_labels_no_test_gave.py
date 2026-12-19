"""Camera services, and the device labels set up applies, that no test ran.

`set_time` and `set_ntp_server` had no test at the entity at all, so neither the
conversion of an aware time to the device's local wall clock nor which failure
says what was checked. The same for a refused call cancel, an audio push the
connection dropped, the two title services, and the backup comparison's edges.
Setup's device labels (`_async_label_devices`) were never run either.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

import custom_components.dahua as init_module
from custom_components.dahua import camera as camera_module
from custom_components.dahua.camera import (
    DahuaCamera,
    _compare_tables,
    _count_and_cap,
)
from custom_components.dahua.client import DahuaWriteDeclined
from custom_components.dahua.const import CONF_LABELS, DOMAIN
from custom_components.dahua.rpc2 import Rpc2MethodRefused
from custom_components.dahua.vto import CancelCallRefused

EXCEPTIONS = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "custom_components"
        / "dahua"
        / "translations"
        / "en.json"
    ).read_text(encoding="utf-8")
)["exceptions"]


class _Client:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __getattr__(self, name):
        if not name.startswith("async_"):
            raise AttributeError(name)

        async def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if self.error is not None:
                raise self.error

        return call


def _camera(error=None, logical_channel=4, vto=None):
    coordinator = SimpleNamespace(
        client=_Client(error),
        get_device_name=lambda: "Porch",
        get_vto_client=lambda: vto,
    )
    camera = object.__new__(DahuaCamera)
    camera._coordinator = coordinator
    camera._logical_channel = logical_channel
    camera._channel_number = logical_channel + 1
    camera.hass = None
    return camera


def _failure(raised, key, **placeholders):
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == key
    assert key in EXCEPTIONS
    for name, value in placeholders.items():
        assert raised.value.translation_placeholders[name] == value


# --- set_time ------------------------------------------------------------------------


@pytest.fixture
def _sydney(monkeypatch):
    """camera.py's own view of Home Assistant's time zone. The shared module is
    left alone: Home Assistant's test harness fails a test that leaves its
    default zone moved."""
    zone = dt_util.get_time_zone("Australia/Sydney")
    clock = SimpleNamespace(DEFAULT_TIME_ZONE=zone, now=lambda: dt_util.now(zone))
    monkeypatch.setattr(camera_module, "dt_util", clock)
    return clock


async def test_a_naive_time_is_sent_as_it_is(_sydney):
    camera = _camera()
    when = datetime(2026, 12, 20, 9, 30, 0)

    await camera.async_set_time(when)

    assert camera._coordinator.client.calls == [("async_set_device_time", (when,), {})]


async def test_an_aware_time_lands_on_home_assistants_wall_clock(_sydney):
    """A UTC time must not be sent with its offset dropped: 22:30 UTC on the
    19th is 09:30 on the 20th in Sydney (daylight saving, +11)."""
    camera = _camera()

    await camera.async_set_time(datetime(2026, 12, 19, 22, 30, tzinfo=timezone.utc))

    ((name, (sent,), _),) = camera._coordinator.client.calls
    assert name == "async_set_device_time"
    assert sent == datetime(2026, 12, 20, 9, 30)
    assert sent.tzinfo is None


async def test_another_offset_is_converted_too(_sydney):
    camera = _camera()
    plus_two = timezone(timedelta(hours=2))

    await camera.async_set_time(datetime(2026, 12, 20, 0, 30, tzinfo=plus_two))

    ((_, (sent,), _),) = camera._coordinator.client.calls
    assert sent == datetime(2026, 12, 20, 9, 30)


async def test_with_no_time_home_assistants_now_is_sent(_sydney):
    now = datetime(2026, 12, 20, 9, 30, tzinfo=_sydney.DEFAULT_TIME_ZONE)
    _sydney.now = lambda: now
    camera = _camera()

    await camera.async_set_time()

    ((_, (sent,), _),) = camera._coordinator.client.calls
    assert sent == datetime(2026, 12, 20, 9, 30)
    assert sent.tzinfo is None


async def test_a_clock_the_device_declined_says_so():
    camera = _camera(DahuaWriteDeclined("Error"))

    with pytest.raises(HomeAssistantError) as raised:
        await camera.async_set_time(datetime(2026, 12, 20, 9, 30))

    _failure(raised, "clock_not_accepted", device="Porch", reason="Error")
    assert isinstance(raised.value.__cause__, DahuaWriteDeclined)


@pytest.mark.parametrize(
    "error",
    [
        Rpc2MethodRefused("refused", code=268632064, message="InterfaceNotFound"),
        aiohttp.ClientConnectionError("reset"),
        OSError("unreachable"),
    ],
)
async def test_a_clock_that_could_not_be_sent_says_that_instead(error):
    camera = _camera(error)

    with pytest.raises(HomeAssistantError) as raised:
        await camera.async_set_time(datetime(2026, 12, 20, 9, 30))

    _failure(raised, "clock_could_not_be_set", device="Porch", reason=str(error))
    assert raised.value.__cause__ is error


# --- set_ntp_server ------------------------------------------------------------------


async def test_the_ntp_server_goes_to_the_device_with_its_port_and_period():
    camera = _camera()

    await camera.async_set_ntp_server("pool.ntp.org", port=1123, update_period=30)

    assert camera._coordinator.client.calls == [
        (
            "async_set_ntp_server",
            ("pool.ntp.org",),
            {"port": 1123, "update_period": 30},
        )
    ]


async def test_the_ntp_defaults_are_port_123_and_no_period():
    camera = _camera()

    await camera.async_set_ntp_server("10.0.0.1")

    assert camera._coordinator.client.calls[0][2] == {
        "port": 123,
        "update_period": None,
    }


@pytest.mark.parametrize(
    "error", [DahuaWriteDeclined("Error"), ValueError("no NTP table")]
)
async def test_an_ntp_server_the_device_would_not_take_says_so(error):
    camera = _camera(error)

    with pytest.raises(HomeAssistantError) as raised:
        await camera.async_set_ntp_server("10.0.0.1")

    _failure(raised, "ntp_server_not_accepted", device="Porch", reason=str(error))


@pytest.mark.parametrize(
    "error", [aiohttp.ClientConnectionError("reset"), OSError("unreachable")]
)
async def test_an_ntp_server_that_could_not_be_sent_says_that_instead(error):
    camera = _camera(error)

    with pytest.raises(HomeAssistantError) as raised:
        await camera.async_set_ntp_server("10.0.0.1")

    _failure(raised, "ntp_server_could_not_be_set", device="Porch", reason=str(error))


# --- play_audio, cancel call, titles -----------------------------------------------


async def test_audio_the_connection_dropped_says_it_could_not_be_sent(monkeypatch):
    async def resolve(hass, media_content_id):
        return "http://clip"

    async def transcode(hass, url, clip_format):
        return b"alaw"

    monkeypatch.setattr(camera_module, "async_resolve_media", resolve)
    monkeypatch.setattr(camera_module, "async_transcode", transcode)
    error = aiohttp.ClientConnectionError("reset")
    camera = _camera(error)

    with pytest.raises(HomeAssistantError) as raised:
        await camera.async_play_audio("media-source://x")

    assert raised.value.translation_key == "audio_could_not_be_sent"
    assert raised.value.translation_key in EXCEPTIONS
    assert raised.value.__cause__ is error


async def test_a_cancel_the_doorbell_refused_says_why():
    class _Vto:
        async def cancel_call(self):
            raise CancelCallRefused("no call in progress")

    camera = _camera(vto=_Vto())

    with pytest.raises(HomeAssistantError) as raised:
        await camera.async_vto_cancel_call()

    _failure(raised, "cancel_call_refused", reason="no call in progress")


async def test_a_cancel_the_doorbell_took_says_nothing():
    cancelled = []

    class _Vto:
        async def cancel_call(self):
            cancelled.append(True)

    await _camera(vto=_Vto()).async_vto_cancel_call()

    assert cancelled == [True]


async def test_the_channel_title_goes_to_this_cameras_channel():
    camera = _camera(logical_channel=6)

    await camera.async_set_service_set_channel_title("Gate", "Lane")

    assert camera._coordinator.client.calls == [
        ("async_set_service_set_channel_title", (6, "Gate", "Lane"), {})
    ]


async def test_the_custom_overlay_goes_to_this_cameras_channel_and_group():
    camera = _camera(logical_channel=6)

    await camera.async_set_service_set_custom_overlay(2, "Gate", "Lane")

    assert camera._coordinator.client.calls == [
        ("async_set_service_set_custom_overlay", (6, 2, "Gate", "Lane"), {})
    ]


# --- comparing a backup with the device --------------------------------------------


def test_a_table_that_is_not_a_table_on_either_side_is_skipped():
    diff = _compare_tables(
        {"General": {"A": "1"}, "Odd": "text", "Moved": {"C": "1"}},
        {"General": {"A": "2"}, "Odd": {"B": "1"}, "Moved": ["C"]},
    )

    assert diff == {
        "changed": {"General": {"A": {"was": "1", "now": "2"}}},
        "only_in_backup": {},
        "only_on_device": {},
    }


def test_keys_only_in_one_side_are_kept_apart():
    diff = _compare_tables(
        {"T": {"old": "1", "same": "1"}}, {"T": {"new": "1", "same": "1"}}
    )

    assert diff == {
        "changed": {},
        "only_in_backup": {"T": ["old"]},
        "only_on_device": {"T": ["new"]},
    }


def test_the_listing_stops_at_the_limit_and_the_counts_do_not():
    diff = _compare_tables(
        {"A": {"1": "a", "2": "a"}, "B": {"1": "a"}, "C": {"1": "a"}},
        {"A": {"1": "b", "2": "b"}, "B": {"1": "b"}, "C": {"1": "b"}},
    )

    out = _count_and_cap(diff, 2)

    assert out["changed_count"] == 4
    assert out["changed"] == {
        "A": {"1": {"was": "a", "now": "b"}, "2": {"was": "a", "now": "b"}}
    }
    assert out["listing_truncated"] is True


def test_within_the_limit_everything_is_listed():
    diff = _compare_tables({"A": {"1": "a"}}, {"A": {"1": "b"}})

    out = _count_and_cap(diff, 2)

    assert out["changed"] == {"A": {"1": {"was": "a", "now": "b"}}}
    assert out["listing_truncated"] is False


# --- the labels setup puts on each device -------------------------------------------


class _Registry:
    def __init__(self, devices, error=None):
        self.devices = devices
        self.updates = []
        self.error = error

    def async_update_device(self, device_id, labels):
        if self.error is not None:
            raise self.error
        self.updates.append((device_id, labels))


def _labelling(monkeypatch, devices, error=None):
    registry = _Registry(devices, error)
    monkeypatch.setattr(init_module.dr, "async_get", lambda hass: registry)
    monkeypatch.setattr(
        init_module,
        "device_by_identifier",
        lambda reg, identifier, entry_id: reg.devices.get(identifier),
    )
    return registry


def _entry(options=None, data=None):
    return SimpleNamespace(
        entry_id="e1", title="Front", options=options or {}, data=data or {}
    )


def _channels(*serials):
    return [SimpleNamespace(get_serial_number=lambda s=s: s) for s in serials]


async def test_the_chosen_labels_are_added_and_a_users_own_are_kept(monkeypatch):
    registry = _labelling(
        monkeypatch,
        {
            (DOMAIN, "SN"): SimpleNamespace(id="d0", labels={"mine"}),
            (DOMAIN, "SN_1"): SimpleNamespace(id="d1", labels={"cctv", "outside"}),
        },
    )

    init_module._async_label_devices(
        None,
        _entry(options={CONF_LABELS: ["cctv", "outside"]}),
        # The channel with no device first, so it must be passed over rather
        # than ending the loop.
        _channels("SN_2", "SN", "SN_1"),
    )

    assert registry.updates == [("d0", {"mine", "cctv", "outside"})]


async def test_the_option_outranks_what_was_chosen_when_added(monkeypatch):
    registry = _labelling(
        monkeypatch, {(DOMAIN, "SN"): SimpleNamespace(id="d0", labels=set())}
    )

    init_module._async_label_devices(
        None,
        _entry(options={CONF_LABELS: ["new"]}, data={CONF_LABELS: ["old"]}),
        _channels("SN"),
    )

    assert registry.updates == [("d0", {"new"})]


async def test_what_was_chosen_when_added_counts_without_an_option(monkeypatch):
    registry = _labelling(
        monkeypatch, {(DOMAIN, "SN"): SimpleNamespace(id="d0", labels=set())}
    )

    init_module._async_label_devices(
        None, _entry(data={CONF_LABELS: ["old"]}), _channels("SN")
    )

    assert registry.updates == [("d0", {"old"})]


@pytest.mark.parametrize("chosen", [None, []])
async def test_with_no_labels_chosen_the_registry_is_not_touched(monkeypatch, chosen):
    # Recorded rather than raised: the function swallows anything raised.
    opened = []
    monkeypatch.setattr(init_module.dr, "async_get", opened.append)

    init_module._async_label_devices(
        None, _entry(options={CONF_LABELS: chosen}), _channels("SN")
    )

    assert opened == []


async def test_a_registry_that_will_not_take_the_labels_does_not_fail_setup(
    monkeypatch,
):
    _labelling(
        monkeypatch,
        {(DOMAIN, "SN"): SimpleNamespace(id="d0", labels=set())},
        error=ValueError("label does not exist"),
    )

    init_module._async_label_devices(
        None, _entry(options={CONF_LABELS: ["cctv"]}), _channels("SN")
    )
