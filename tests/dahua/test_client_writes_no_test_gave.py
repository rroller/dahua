"""Client writes, and the RPC2 logins that tidy up after themselves, that no test ran.

The fallbacks here share one rule: only an absent CGI (404, 501) moves a write to
RPC2. Any other status is the device's own answer about that write and goes back
to the caller, because sending the same write a second way is a second write.
And a short-lived RPC2 login is a line in the device's log until it is released,
so each one has to log out whatever happened, and a failed logout must never
replace the answer the caller was waiting for.
"""

import logging
from datetime import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from custom_components.dahua import client as client_module
from custom_components.dahua.client import _HOST_VIDEO_IN_MODE_LOCKS, DahuaClient

DEVICE = "10.0.0.5:80"


@pytest.fixture(autouse=True)
def _clear_video_in_mode_locks():
    _HOST_VIDEO_IN_MODE_LOCKS.clear()
    yield
    _HOST_VIDEO_IN_MODE_LOCKS.clear()


def _refused(status):
    return aiohttp.ClientResponseError(None, (), status=status)


def _client(error=None, answer="OK"):
    client = object.__new__(DahuaClient)
    client._device = DEVICE
    client._username = "user"
    client._address = "10.0.0.5"
    urls = []

    async def get(url, verify_response=False):
        urls.append(url)
        if error is not None:
            raise error
        return answer

    client.get = get
    client._urls = urls
    rpc2 = []

    async def set_field(name, value):
        rpc2.append(("field", name, value))
        return {"result": True}

    async def set_value(table, channel, field, value):
        rpc2.append(("value", table, channel, field, value))
        return {"result": True}

    client._rpc2_set_config_field = set_field
    client._rpc2_set_config_value = set_value
    client._rpc2 = rpc2
    return client


# --- only an absent CGI moves a write to RPC2 -----------------------------------


@pytest.mark.parametrize("status", [404, 501])
async def test_anti_flicker_goes_over_rpc2_when_the_cgi_is_absent(status):
    client = _client(_refused(status))

    assert await client.async_set_exposure_anti_flicker(2, 1, 0) == {"result": True}

    assert client._urls == [
        "/cgi-bin/configManager.cgi?action=setConfig"
        "&VideoInExposure[2][1].AntiFlicker=0"
    ]
    assert client._rpc2 == [("field", "VideoInExposure[2][1].AntiFlicker", 0)]


WRITES = [
    ("async_set_exposure_anti_flicker", (2, 1, 0)),
    ("async_enabled_smart_motion_detection", (2, True)),
    ("enable_motion_detection", (2, True)),
]


@pytest.mark.parametrize("method, args", WRITES)
@pytest.mark.parametrize("status", [400, 401, 403, 500, 503])
async def test_any_other_refusal_is_the_devices_answer_and_is_not_sent_again(
    method, args, status
):
    client = _client(_refused(status))

    with pytest.raises(aiohttp.ClientResponseError) as raised:
        await getattr(client, method)(*args)

    assert raised.value.status == status
    assert client._rpc2 == []


@pytest.mark.parametrize(
    "method, args, sent",
    [
        (
            "async_enabled_smart_motion_detection",
            (2, False),
            ("value", "SmartMotionDetect", 2, "Enable", False),
        ),
        (
            "enable_motion_detection",
            (2, True),
            ("value", "MotionDetect", 2, "Enable", True),
        ),
    ],
)
async def test_the_motion_toggles_go_over_rpc2_when_the_cgi_is_absent(
    method, args, sent
):
    client = _client(_refused(404))

    await getattr(client, method)(*args)

    assert client._rpc2 == [sent]


# --- the white light bank --------------------------------------------------------


@pytest.mark.parametrize(
    "bank, written",
    [
        ("NearLight", "NearLight"),
        ("MiddleLight", "MiddleLight"),
        ("FarLight", "MiddleLight"),
        ("", "MiddleLight"),
        (None, "MiddleLight"),
    ],
)
async def test_brightness_goes_to_a_bank_the_light_has(bank, written):
    client = _client()

    await client.async_set_lighting_v2(1, True, 70, "2", 0, bank)
    await client.async_set_lighting_v2_raw(1, "2", 0, "Manual", bank, 70)

    expected = (
        "/cgi-bin/configManager.cgi?action=setConfig"
        "&Lighting_V2[1][2][0].Mode=Manual"
        f"&Lighting_V2[1][2][0].{written}[0].Light=70"
    )
    assert client._urls == [expected, expected]


async def test_without_brightness_the_bank_is_not_written_at_all():
    client = _client()

    await client.async_set_lighting_v2(1, False, 70, "2", 0, "FarLight")
    await client.async_set_lighting_v2_raw(1, "2", 0, "Off", "FarLight")

    assert (
        client._urls
        == ["/cgi-bin/configManager.cgi?action=setConfig&Lighting_V2[1][2][0].Mode=Off"]
        * 2
    )


# --- day and night, and LightingScheme --------------------------------------------


@pytest.mark.parametrize("config_type, row", [("day", 0), ("night", 1), ("general", 2)])
async def test_the_day_night_write_names_the_row_for_its_profile(config_type, row):
    client = _client(answer="OK")

    await client.async_set_video_in_day_night_mode(3, config_type, "color")

    assert client._urls == [
        "/cgi-bin/configManager.cgi?action=setConfig"
        f"&VideoInDayNight[3][{row}].Mode=Color"
    ]


async def test_a_device_without_lighting_scheme_is_not_written():
    client = _client()

    async def no_scheme():
        return {}

    client.async_get_lighting_scheme = no_scheme

    with pytest.raises(ValueError, match="does not expose LightingScheme"):
        await client.async_set_lighting_scheme(0, "0", "WhiteMode")
    assert client._urls == []


# --- profile management: the table may arrive wrapped, or not at all ----------------


def _profile_client(rpc):
    client = DahuaClient("u", "p", "profile-camera", 80, 554, object())

    async def call(operation):
        return await operation(rpc)

    client._rpc2_shared_call = call
    return client


def _rpc(*answers):
    return SimpleNamespace(
        get_config=AsyncMock(side_effect=list(answers)), set_config=AsyncMock()
    )


async def test_an_unknown_profile_option_is_refused_before_anything_is_read():
    rpc = _rpc()

    with pytest.raises(ValueError, match="Unknown profile management option"):
        await _profile_client(rpc).async_set_profile_management(0, "sometimes")

    rpc.get_config.assert_not_awaited()
    rpc.set_config.assert_not_awaited()


async def test_a_table_under_params_is_read_and_written_the_same_way():
    before = [{"Mode": 0, "Config": [2]}]
    after = [{"Mode": 0, "Config": [0]}]
    rpc = _rpc({"params": {"table": before}}, {"params": {"table": after}})

    got = await _profile_client(rpc).async_set_profile_management(0, "full_time_day")

    assert got == "full_time_day"
    rpc.set_config.assert_awaited_once()
    assert rpc.set_config.await_args.args[0] == "VideoInMode"


@pytest.mark.parametrize(
    "answer", [{}, {"table": None}, {"params": None}, {"params": {"table": {}}}]
)
async def test_no_table_means_no_profile_write(answer):
    rpc = _rpc(answer)

    with pytest.raises(ConnectionError, match="did not return a table"):
        await _profile_client(rpc).async_set_profile_management(0, "full_time_day")

    rpc.set_config.assert_not_awaited()


SCHEDULE = [{"Mode": 1, "Config": [0, 1], "TimeSection": [["0 06:00:00-18:00:00"]]}]


@pytest.mark.parametrize(
    "answer",
    [{}, {"params": {"table": "VideoInMode"}}, {"table": {"0": SCHEDULE[0]}}],
)
async def test_no_table_means_no_schedule_write(answer):
    rpc = _rpc(answer)

    with pytest.raises(ConnectionError, match="did not return a table"):
        await _profile_client(rpc).async_set_profile_schedule_times(
            0, day_start=time(7, 0)
        )
    rpc.set_config.assert_not_awaited()


@pytest.mark.parametrize("channel", [-1, 1, 9])
async def test_a_channel_the_table_does_not_have_is_not_written(channel):
    rpc = _rpc({"params": {"table": SCHEDULE}})

    with pytest.raises(ConnectionError, match=f"no channel {channel}"):
        await _profile_client(rpc).async_set_profile_schedule_times(
            channel, day_start=time(7, 0)
        )
    rpc.set_config.assert_not_awaited()


async def test_a_schedule_with_no_single_interval_is_not_guessed_at():
    ambiguous = [
        {
            "Mode": 1,
            "Config": [0, 1],
            "TimeSection": [["0 06:00:00-18:00:00"], ["0 07:00:00-19:00:00"]],
        }
    ]
    rpc = _rpc({"table": ambiguous})

    with pytest.raises(ConnectionError, match="no unambiguous Schedule interval"):
        await _profile_client(rpc).async_set_profile_schedule_times(
            0, day_start=time(7, 0)
        )
    rpc.set_config.assert_not_awaited()


# --- short-lived RPC2 logins log out, and a failed logout changes nothing ----------


class _Rpc2:
    def __init__(self, answer=None, error=None, logout=True, logout_raises=None):
        self.answer = answer
        self.error = error
        self.logout_result = logout
        self.logout_raises = logout_raises
        self.calls = []

    async def async_find_recordings(self, *args):
        self.calls.append(("find",) + args)
        if self.error is not None:
            raise self.error
        return self.answer

    async def async_get_ptz_presets(self, channel):
        self.calls.append(("presets", channel))
        if self.error is not None:
            raise self.error
        return self.answer

    async def logout(self):
        self.calls.append(("logout",))
        if self.logout_raises is not None:
            raise self.logout_raises
        return self.logout_result


def _login_client(monkeypatch, rpc2):
    client = DahuaClient("u", "p", "cam", 80, 554, object())
    monkeypatch.setattr(client_module, "DahuaRpc2Client", lambda *a, **k: rpc2)
    monkeypatch.setattr(DahuaClient, "_rpc2_session", lambda self: object())
    return client


async def test_a_recordings_search_passes_its_arguments_and_logs_out(monkeypatch):
    rpc2 = _Rpc2(answer=[{"FilePath": "/a.dav"}])
    client = _login_client(monkeypatch, rpc2)

    found = await client.async_find_recordings(
        2, "2026-12-19 00:00:00", "2026-12-19 23:59:59", 50
    )

    assert found == [{"FilePath": "/a.dav"}]
    assert rpc2.calls == [
        ("find", 2, "2026-12-19 00:00:00", "2026-12-19 23:59:59", 50),
        ("logout",),
    ]


async def test_a_recordings_search_asks_for_200_unless_told(monkeypatch):
    rpc2 = _Rpc2(answer=[])
    client = _login_client(monkeypatch, rpc2)

    await client.async_find_recordings(0, "a", "b")

    assert rpc2.calls[0] == ("find", 0, "a", "b", 200)


async def test_a_failed_search_still_logs_out_and_reports_its_own_error(monkeypatch):
    rpc2 = _Rpc2(error=ConnectionError("mediaFileFind refused"))
    client = _login_client(monkeypatch, rpc2)

    with pytest.raises(ConnectionError, match="mediaFileFind refused"):
        await client.async_find_recordings(0, "a", "b")
    assert rpc2.calls[-1] == ("logout",)


async def test_a_failed_logout_does_not_lose_the_recordings(monkeypatch, caplog):
    rpc2 = _Rpc2(answer=[{"FilePath": "/a.dav"}], logout_raises=OSError("gone"))
    client = _login_client(monkeypatch, rpc2)

    with caplog.at_level(logging.DEBUG, logger=client_module.__name__):
        found = await client.async_find_recordings(0, "a", "b")

    assert found == [{"FilePath": "/a.dav"}]
    assert "RPC2 logout failed after mediaFileFind" in caplog.text


async def test_presets_with_no_usable_id_are_an_error_and_still_log_out(monkeypatch):
    rpc2 = _Rpc2(answer=[{"Index": 0}, {"Index": "x"}, {"Name": "no index"}])
    client = _login_client(monkeypatch, rpc2)

    with pytest.raises(ValueError, match="contains no valid IDs"):
        await client.async_get_ptz_preset_ids(1)
    assert rpc2.calls == [("presets", 1), ("logout",)]


async def test_no_presets_at_all_is_an_empty_list_not_an_error(monkeypatch):
    rpc2 = _Rpc2(answer=[])
    client = _login_client(monkeypatch, rpc2)

    assert await client.async_get_ptz_preset_ids(1) == []
    assert rpc2.calls == [("presets", 1), ("logout",)]


@pytest.mark.parametrize(
    "logout, logout_raises, logged",
    [
        (False, None, "RPC2 logout reported failure after preset discovery"),
        (True, OSError("gone"), "RPC2 logout failed after preset discovery"),
    ],
)
async def test_a_failed_preset_logout_keeps_the_presets(
    monkeypatch, caplog, logout, logout_raises, logged
):
    rpc2 = _Rpc2(answer=[{"Index": 3}], logout=logout, logout_raises=logout_raises)
    client = _login_client(monkeypatch, rpc2)

    with caplog.at_level(logging.DEBUG, logger=client_module.__name__):
        assert await client.async_get_ptz_preset_ids(1) == [3]
    assert logged in caplog.text


@pytest.mark.parametrize(
    "logout, logout_raises, logged",
    [
        (False, None, "RPC2 logout reported failure after reading privacy"),
        (True, OSError("gone"), "RPC2 logout failed after reading privacy"),
    ],
)
async def test_a_failed_privacy_logout_keeps_the_answer(
    monkeypatch, caplog, logout, logout_raises, logged
):
    rpc2 = _Rpc2(logout=logout, logout_raises=logout_raises)
    client = _login_client(monkeypatch, rpc2)

    async def action(rpc):
        assert rpc is rpc2
        return {"enabled": True}

    with caplog.at_level(logging.DEBUG, logger=client_module.__name__):
        answer = await client._async_privacy_mode_rpc2(action, "reading privacy")

    assert answer == {"enabled": True}
    assert rpc2.calls == [("logout",)]
    assert logged in caplog.text


# --- whole tables back in one call ------------------------------------------------


async def test_whole_tables_go_back_in_one_call_after_the_cache_is_dropped(
    monkeypatch,
):
    url = "/cgi-bin/configManager.cgi?action=getConfig&name=Lighting"
    cache = {
        ("10.0.0.5:80", "u", url): "stale",
        ("10.0.0.6:80", "u", url): "another device",
    }
    monkeypatch.setattr(client_module, "_HOST_CACHE", cache)
    client = DahuaClient("u", "p", "10.0.0.5", 80, 554, object())
    sent = []

    class _Session:
        async def set_configs(self, tables):
            sent.append(tables)
            return {"result": True}

    async def shared_call(action):
        assert ("10.0.0.5:80", "u", url) not in cache
        return await action(_Session())

    client._rpc2_shared_call = shared_call

    answer = await client._rpc2_set_config_tables(
        {"Lighting": [{"Mode": "Off"}], "LightingScheme": [{"Mode": "AIMode"}]}
    )

    assert answer == {"result": True}
    assert sent == [
        [
            ("Lighting", [{"Mode": "Off"}]),
            ("LightingScheme", [{"Mode": "AIMode"}]),
        ]
    ]
    assert cache == {("10.0.0.6:80", "u", url): "another device"}


# --- capability probes that must answer no rather than fail ------------------------


async def test_a_lighting_scheme_probe_that_fails_is_no_capability():
    client = object.__new__(DahuaClient)

    async def shared_call(_action):
        raise ConnectionError("refused")

    client._rpc2_shared_call = shared_call

    assert await client.async_get_lighting_schemes(3) is None


async def test_the_cloud_upgrade_record_is_read_over_the_shared_session():
    client = object.__new__(DahuaClient)

    class _Session:
        async def get_cloud_upgrade_info(self):
            return {"info": {"Version": "2.0"}}

    async def shared_call(action):
        return await action(_Session())

    client._rpc2_shared_call = shared_call

    assert await client.async_get_cloud_upgrade_info() == {"info": {"Version": "2.0"}}
