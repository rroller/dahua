"""Client reads, and the small reshapes around them, that no test executed.

Each of these was measured as uncovered on main, and each is a place where a wrong
URL or a dropped guard reports a plausible answer rather than an error: a table the
device does not have comes back empty, and an unreadable number becomes 0 or a
guess. So the tests assert the exact request and the exact answer, and the bad
inputs beside the good ones.
"""

import aiohttp
import pytest

from custom_components.dahua import client as client_module
from custom_components.dahua.client import (
    DahuaClient,
    _assign_rpc2_field,
    _device_key,
    parse_alarm_inputs,
    parse_alarm_state_bitmask,
    parse_storage_device_details,
    parse_storage_disks,
)

DEVICE = "10.0.0.5:80"
USER = "user"


class _Get:
    def __init__(self, answer=None, error=None):
        self.answer = {} if answer is None else answer
        self.error = error
        self.urls = []

    async def get(self, url, verify_response=False):
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        return self.answer


def _client(answer=None, error=None):
    client = object.__new__(DahuaClient)
    client._device = DEVICE
    client._username = USER
    sent = _Get(answer, error)
    client.get = sent.get
    client._sent = sent
    return client


def _refused(status):
    return aiohttp.ClientResponseError(None, (), status=status)


# --- readers that go through async_get_config: the table name is the contract ----

CONFIG_READERS = [
    ("async_get_video_talk_phone_general", "VideoTalkPhoneGeneral"),
    ("async_get_external_doorbell", "ExternalDoorBell"),
    ("async_get_intelli_tour", "IntelliTour"),
]


@pytest.mark.parametrize("method, table", CONFIG_READERS)
async def test_each_config_reader_asks_for_its_own_table(method, table):
    client = _client({"table.X": "1"})

    assert await getattr(client, method)() == {"table.X": "1"}
    assert client._sent.urls == [
        "/cgi-bin/configManager.cgi?action=getConfig&name=" + table
    ]


@pytest.mark.parametrize("method, _table", CONFIG_READERS)
@pytest.mark.parametrize("status", [400, 404, 500])
async def test_a_refused_config_read_is_an_empty_answer_not_an_error(
    method, _table, status
):
    """These feed the poll's fan-out, which has no return_exceptions."""
    client = _client(error=_refused(status))

    assert await getattr(client, method)() == {}


def test_no_two_config_readers_ask_for_the_same_table():
    tables = [table for _method, table in CONFIG_READERS]
    assert len(set(tables)) == len(tables)


# --- readers that call get directly ---------------------------------------------


@pytest.mark.parametrize(
    "method, url",
    [
        (
            "async_probe_encode",
            "/cgi-bin/configManager.cgi?action=getConfig&name=Encode",
        ),
        (
            "async_get_cloud_connection",
            "/cgi-bin/configManager.cgi?action=getConfig&name=VSP_PaaS",
        ),
        (
            "async_get_sync_locality",
            "/cgi-bin/configManager.cgi?action=getConfig&name=SyncLocalityConfig",
        ),
        (
            "async_get_storage_device_info",
            "/cgi-bin/storageDevice.cgi?action=getDeviceAllInfo",
        ),
    ],
)
async def test_a_direct_reader_builds_its_url_and_lets_a_refusal_through(method, url):
    client = _client({"k": "v"})
    assert await getattr(client, method)() == {"k": "v"}
    assert client._sent.urls == [url]

    refused = _client(error=_refused(404))
    with pytest.raises(aiohttp.ClientResponseError):
        await getattr(refused, method)()


FRESH_READERS = [
    (
        "async_get_video_color",
        "/cgi-bin/configManager.cgi?action=getConfig&name=VideoColor",
    ),
    (
        "async_probe_video_in_options",
        "/cgi-bin/configManager.cgi?action=getConfig&name=VideoInOptions",
    ),
    (
        "async_probe_video_in_day_night",
        "/cgi-bin/configManager.cgi?action=getConfig&name=VideoInDayNight",
    ),
]


@pytest.mark.parametrize("method, url", FRESH_READERS)
async def test_fresh_drops_only_this_devices_cached_copy_of_that_url(
    monkeypatch, method, url
):
    cache = {
        (DEVICE, USER, url): "stale",
        ("10.0.0.6:80", USER, url): "another device",
        (DEVICE, "other", url): "another account",
        (DEVICE, USER, url + "X"): "another table",
    }
    monkeypatch.setattr(client_module, "_HOST_CACHE", cache)
    client = _client({"fresh": "1"})

    assert await getattr(client, method)(fresh=True) == {"fresh": "1"}

    assert client._sent.urls == [url]
    assert (DEVICE, USER, url) not in cache
    assert len(cache) == 3


@pytest.mark.parametrize("method, url", FRESH_READERS)
async def test_without_fresh_the_cached_copy_is_left_for_get_to_use(
    monkeypatch, method, url
):
    cache = {(DEVICE, USER, url): "cached"}
    monkeypatch.setattr(client_module, "_HOST_CACHE", cache)
    client = _client()

    await getattr(client, method)()

    assert cache == {(DEVICE, USER, url): "cached"}
    assert client._sent.urls == [url]


# --- the alarm output names: renamed relays ----------------------------------------


async def test_alarm_output_names_are_the_names_the_owner_gave():
    client = _client(
        {
            "table.AlarmOut[0].Name": "Gate",
            "table.AlarmOut[1].Name": "Siren",
            "table.AlarmOut[12].Name": 7,
            "table.AlarmOut[0].Mode": "0",
            "table.AlarmOut[x].Name": "not an index",
            "table.AlarmOut[2].Name.Extra": "not a name",
            "table.AlarmOutX[3].Name": "another table",
        }
    )

    assert await client.async_get_alarm_output_names() == {
        0: "Gate",
        1: "Siren",
        12: "7",
    }
    assert client._sent.urls == [
        "/cgi-bin/configManager.cgi?action=getConfig&name=AlarmOut"
    ]


async def test_a_device_without_alarm_output_names_gives_none():
    assert await _client(error=_refused(400)).async_get_alarm_output_names() == {}
    assert await _client({}).async_get_alarm_output_names() == {}


# --- the alarm input slots and state ---------------------------------------------


@pytest.mark.parametrize(
    "answer, slots",
    [
        ({"result": "16"}, 16),
        ({"result": " 4 \r"}, 4),
        ({"result": "0"}, 0),
        ({"result": "-2"}, 0),
        ({"result": "four"}, 0),
        ({"result": "4.5"}, 0),
        ({"result": None}, 0),
        ({}, 0),
    ],
)
async def test_the_input_slot_count_is_a_number_or_nothing(answer, slots):
    client = _client(answer)

    assert await client.async_get_alarm_input_slots() == slots
    assert client._sent.urls == ["/cgi-bin/alarm.cgi?action=getInSlots"]


@pytest.mark.parametrize(
    "answer, slots", [({"result": "8"}, 16), ({"result": "16385"}, 16)]
)
async def test_the_input_state_is_the_bitmask_parsed_against_the_slot_count(
    answer, slots
):
    client = _client(answer)

    state = await client.async_get_alarm_input_state(slots)

    assert client._sent.urls == ["/cgi-bin/alarm.cgi?action=getInState"]
    assert state == parse_alarm_state_bitmask(answer, slots)


@pytest.mark.parametrize("answer", [{}, {"result": "on"}])
async def test_an_unreadable_input_state_is_an_error_not_all_quiet(answer):
    with pytest.raises(ValueError, match="readable alarm state"):
        await _client(answer).async_get_alarm_input_state(4)


async def test_the_slot_count_reaches_the_parse():
    """1<<14 is input 14, and only a device with 15 or more inputs has one."""
    assert await _client({"result": "16384"}).async_get_alarm_input_state(16) == {14}
    assert await _client({"result": "16384"}).async_get_alarm_input_state(4) == set()


# --- RPC2 value reads ------------------------------------------------------------


async def test_a_value_read_with_rpc2_off_sends_nothing():
    client = object.__new__(DahuaClient)
    client._use_rpc2 = False

    async def shared_call(_action):
        raise AssertionError("asked over RPC2 with RPC2 off")

    client._rpc2_shared_call = shared_call

    with pytest.raises(RuntimeError, match="RPC2 is disabled"):
        await client._async_rpc2_value("magicBox.getCPUUsage")


def _value_client(params):
    client = object.__new__(DahuaClient)
    asked = []

    async def value(method, timeout=5.0):
        asked.append(method)
        return params

    client._async_rpc2_value = value
    client._asked = asked
    return client


async def test_the_cpu_usage_is_the_number_the_device_gave():
    client = _value_client({"usage": "28"})
    assert await client.async_get_cpu_usage() == 28
    assert client._asked == ["magicBox.getCPUUsage"]


@pytest.mark.parametrize("params", [{}, {"usage": None}, {"other": 3}])
async def test_a_cpu_answer_without_usage_is_an_error_not_zero(params):
    with pytest.raises(RuntimeError, match="no usage"):
        await _value_client(params).async_get_cpu_usage()


async def test_the_memory_is_the_numbers_the_device_gave():
    client = _value_client({"free": "10", "total": 40})
    assert await client.async_get_memory_info() == {"free": 10, "total": 40}
    assert client._asked == ["magicBox.getMemoryInfo"]


@pytest.mark.parametrize(
    "params", [{}, {"free": 10}, {"total": 40}, {"free": None, "total": 40}]
)
async def test_a_memory_answer_missing_either_number_is_an_error(params):
    with pytest.raises(RuntimeError, match="no free/total"):
        await _value_client(params).async_get_memory_info()


async def test_the_disk_details_are_the_parsed_storage_manager_answer():
    params = {
        "info": [
            {"Name": "/dev/sda", "Module": "ST4000", "Type": "SATA"},
        ]
    }
    client = _value_client(params)

    assert await client.async_get_storage_device_details() == (
        parse_storage_device_details(params)
    )
    assert client._asked == ["StorageDeviceManager.getDeviceInfos"]


# --- the audio tables: an unknown name sends nothing ----------------------------


async def test_an_unknown_audio_setting_is_refused_before_anything_is_sent():
    client = _client()

    with pytest.raises(ValueError, match="not a supported Dahua audio setting"):
        await client.async_get_audio_config("NoSuchAudio")
    with pytest.raises(ValueError, match="not a supported Dahua audio setting"):
        await client.async_set_audio_config("NoSuchAudio", 0, 50)

    assert client._sent.urls == []


# --- parsers ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "port, key",
    [
        (80, "10.0.0.5:80"),
        ("80", "10.0.0.5:80"),
        (" 81", "10.0.0.5:81"),
        ("http", "10.0.0.5:http"),
        (None, "10.0.0.5:None"),
    ],
)
def test_a_device_key_normalises_a_numeric_port_and_keeps_any_other(port, key):
    assert _device_key("10.0.0.5", port) == key


def test_a_disk_whose_index_is_not_a_number_is_skipped():
    good = {
        "list.info[0].Name": "/dev/sda",
        "list.info[0].State": "Success",
    }
    data = dict(
        good,
        **{
            "list.info[x].Name": "/dev/sdx",
            "list.info[].State": "Error",
            "list.info[-].State": "Error",
        },
    )

    assert parse_storage_disks(data) == parse_storage_disks(good)
    assert len(parse_storage_disks(data)) == 1


def test_an_alarm_input_whose_index_is_not_a_number_is_skipped():
    good = {"table.Alarm[3].Name": "Alarm-in Port4", "table.Alarm[3].Enable": "true"}
    data = dict(
        good,
        **{"table.Alarm[x].Name": "junk", "table.Alarm[-1].Name": "junk"},
    )

    assert parse_alarm_inputs(data) == [
        {"index": 3, "name": "Alarm-in Port4", "enabled": True}
    ]


@pytest.mark.parametrize("data", [None, 7, {}, "list", {"Index": 1}])
def test_presets_that_are_not_a_list_have_no_ids(data):
    assert DahuaClient.parse_ptz_preset_ids(data) == []


def test_preset_entries_that_are_not_rows_are_skipped():
    assert DahuaClient.parse_ptz_preset_ids(
        ["1", None, 3, {"Index": 4}, [{"Index": 5}], {"Index": 2}]
    ) == [2, 4]


def test_an_address_naming_only_the_table_names_no_field():
    table = [[{"Mode": "Off"}]]

    with pytest.raises(ValueError, match="addresses no field"):
        _assign_rpc2_field(table, "Lighting", "On")
    assert table == [[{"Mode": "Off"}]]
