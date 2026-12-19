"""DahuaRpc2Client's handling of answers no test gave it.

The largest piece is `get_lighting_schemes`, which decides whether a channel
gets the illumination mode select at all and had no test of its own. Its
docstring records two negative shapes measured on a DHI-NVR5464-16P-EI
(`LightingMixSolution` absent, and present with `Support: false`), and that
`devVideoInput` leaks an instance per call without `destroy`. Both are pinned.

The rest are the refusals around the reads that do have tests: an answer
missing its table, a finder the device would not hand out, a cleanup that
fails after the records are in hand.
"""

import aiohttp
import pytest

from custom_components.dahua.rpc2 import DahuaRpc2Client

from .test_rpc2_find_recordings import R1, R2, _client


class _Scripted(DahuaRpc2Client):
    """A real client whose `request` answers from a script and records each
    call whole: method, params and object."""

    def __init__(self, answers, session_id="sess-1"):
        super().__init__("u", "p", "cam", 80, 554, object())
        self._session_id = session_id
        self.script = dict(answers)
        self.sent = []
        self.logins = 0

    async def request(self, method, params=None, object_id=None, **kwargs):
        self.sent.append((method, params, object_id))
        answer = self.script.get(method, {"result": True})
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def login(self):
        self.logins += 1
        self._session_id = "sess-new"

    @property
    def methods(self):
        return [method for method, _params, _object in self.sent]


# --- which illumination modes a channel offers -------------------------------


def _caps(solution):
    return {"params": {"caps": {"LightingMixSolution": solution}}}


def _schemes(caps, instance=None):
    return _Scripted(
        {
            "devVideoInput.factory.instance": instance or {"result": 7},
            "devVideoInput.getCapsEx": caps,
        }
    )


async def test_the_channel_names_its_modes():
    client = _schemes(
        _caps({"Support": True, "LightingScheme": ["WhiteMode", "AIMode"]})
    )

    assert await client.get_lighting_schemes(3) == ["WhiteMode", "AIMode"]
    assert client.sent == [
        ("devVideoInput.factory.instance", {"channel": 3}, None),
        ("devVideoInput.getCapsEx", {"channel": 3}, 7),
        ("devVideoInput.destroy", None, 7),
    ]


@pytest.mark.parametrize(
    "caps",
    [
        pytest.param({"params": {"caps": {}}}, id="solution-absent"),
        pytest.param(
            _caps({"Support": False, "LightingScheme": ["WhiteMode"]}),
            id="support-false",
        ),
        pytest.param(_caps({"LightingScheme": ["WhiteMode"]}), id="support-unsaid"),
        pytest.param(_caps({"Support": True}), id="no-scheme-list"),
        pytest.param(
            _caps({"Support": True, "LightingScheme": "WhiteMode"}), id="scheme-string"
        ),
        pytest.param(
            _caps({"Support": True, "LightingScheme": [1, None]}), id="no-names"
        ),
        pytest.param(_caps({"Support": True, "LightingScheme": []}), id="empty"),
        pytest.param(_caps(["WhiteMode"]), id="solution-a-list"),
        pytest.param({"params": {"caps": ["WhiteMode"]}}, id="caps-a-list"),
        pytest.param({"params": None}, id="no-params"),
        pytest.param({}, id="nothing"),
    ],
)
async def test_a_channel_that_does_not_say_it_has_modes_has_none(caps):
    """None, which leaves the select uncreated, and the instance destroyed."""
    client = _schemes(caps)

    assert await client.get_lighting_schemes(0) is None
    assert client.methods[-1] == "devVideoInput.destroy"


async def test_only_the_named_modes_are_kept():
    client = _schemes(
        _caps({"Support": True, "LightingScheme": ["WhiteMode", 3, None, "AIMode"]})
    )

    assert await client.get_lighting_schemes(0) == ["WhiteMode", "AIMode"]


@pytest.mark.parametrize("result", [None, "7", 7.0])
async def test_no_instance_means_nothing_is_asked_or_destroyed(result):
    client = _schemes({}, instance={"result": result})

    assert await client.get_lighting_schemes(0) is None
    assert client.methods == ["devVideoInput.factory.instance"]


async def test_the_instance_is_destroyed_when_the_caps_read_fails():
    """The docstring's reason: one leaked instance per call otherwise."""
    client = _schemes(OSError("reset"))

    with pytest.raises(OSError):
        await client.get_lighting_schemes(0)

    assert client.sent[-1] == ("devVideoInput.destroy", None, 7)


# --- answers missing what was asked for --------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        {"params": {}},
        {"params": {"presets": None}},
        {"params": {"presets": {"1": "Gate"}}},
        {"params": None},
    ],
)
async def test_presets_without_a_list_are_refused(answer):
    client = _Scripted({"ptz.getPresets": answer})
    client._ptz_objects = {0: 11}

    with pytest.raises(ValueError, match="missing params.presets"):
        await client.async_get_ptz_presets(0)


async def test_presets_in_a_list_are_returned():
    presets = [{"Index": 1, "Name": "Gate"}]
    client = _Scripted({"ptz.getPresets": {"params": {"presets": presets}}})
    client._ptz_objects = {0: 11}

    assert await client.async_get_ptz_presets(0) == presets
    assert client.sent[-1] == ("ptz.getPresets", None, 11)


def _ivs(table):
    client = _Scripted({})

    async def get_config(params):
        client.sent.append(("get_config", params, None))
        return {"table": table}

    client.get_config = get_config
    return client


@pytest.mark.parametrize("table", [[{"Name": "a"}, "b"], [None], {"Name": "a"}, None])
async def test_remote_ivs_rules_with_a_row_that_is_no_rule_are_refused(table):
    client = _ivs(table)

    with pytest.raises(ValueError, match="missing RemoteVideoAnalyseRule table"):
        await client.async_get_remote_ivs_rules(2)


async def test_remote_ivs_rules_are_returned_and_asked_for_their_channel():
    client = _ivs([{"Name": "a"}, {"Name": "b"}])

    assert await client.async_get_remote_ivs_rules(2) == [{"Name": "a"}, {"Name": "b"}]
    assert client.sent == [
        (
            "get_config",
            {"name": "RemoteVideoAnalyseRule", "onlyLocal": False, "channel": 2},
            None,
        )
    ]


# --- logging in first --------------------------------------------------------


@pytest.mark.parametrize(
    "read, table",
    [
        ("get_cloud_upgrade_info", "_DHCloudUpgrade_"),
        ("_async_get_privacy_mode_table", "LeLensMask"),
    ],
)
async def test_a_read_with_no_session_logs_in_first(read, table):
    client = _Scripted({}, session_id=None)
    asked = []

    async def get_config(params):
        asked.append((client._session_id, params["name"]))
        return {"table": [{"Enable": True}]}

    client.get_config = get_config

    await getattr(client, read)()

    assert client.logins == 1
    assert asked == [("sess-new", table)]


@pytest.mark.parametrize(
    "read", ["get_cloud_upgrade_info", "_async_get_privacy_mode_table"]
)
async def test_a_read_with_a_session_does_not_log_in_again(read):
    client = _Scripted({})

    async def get_config(params):
        return {"table": [{"Enable": True}]}

    client.get_config = get_config

    await getattr(client, read)()

    assert client.logins == 0


# --- writes ------------------------------------------------------------------


async def test_a_field_write_sends_the_one_field():
    client = _Scripted({})

    await client.set_config_field("VSP_PaaS.Enable", True)

    assert client.sent == [
        (
            "configManager.setConfig",
            {"name": "VSP_PaaS.Enable", "table": True, "options": []},
            None,
        )
    ]


async def test_a_channel_scoped_write_names_the_channel():
    client = _Scripted({})

    await client.set_config("LightingScheme", {"Mode": "WhiteMode"}, channel=2)

    assert client.sent == [
        (
            "configManager.setConfig",
            {
                "name": "LightingScheme",
                "table": {"Mode": "WhiteMode"},
                "options": [],
                "channel": 2,
            },
            None,
        )
    ]


async def test_a_host_wide_write_names_no_channel():
    """channel=0 is a channel, so the test is `is not None`, not truthiness."""
    client = _Scripted({})

    await client.set_config("General", {"MachineName": "x"})
    await client.set_config("Lighting_V2", [], channel=0)

    assert "channel" not in client.sent[0][1]
    assert client.sent[1][1]["channel"] == 0


# --- the transport -----------------------------------------------------------


class _FailingSession:
    def __init__(self, error):
        self.error = error
        self.posts = 0

    async def post(self, url, json):  # noqa: A002 - matches aiohttp's name
        self.posts += 1
        raise self.error


async def test_an_error_that_is_not_a_closed_connection_is_not_asked_again():
    """Only a pooled connection the device closed is retried (#1001). Anything
    else may have reached the device, and is raised after one POST."""
    session = _FailingSession(aiohttp.ClientPayloadError("truncated"))
    client = DahuaRpc2Client("u", "p", "cam", 80, 554, session)

    with pytest.raises(aiohttp.ClientPayloadError):
        await client._post("http://cam/RPC2", {"method": "x"})

    assert session.posts == 1


async def test_a_closed_pooled_connection_is_asked_again_once():
    """The control for the test above."""
    session = _FailingSession(aiohttp.ServerDisconnectedError())
    client = DahuaRpc2Client("u", "p", "cam", 80, 554, session)

    with pytest.raises(aiohttp.ServerDisconnectedError):
        await client._post("http://cam/RPC2", {"method": "x"})

    assert session.posts == 2


class _Dhip:
    keep_alive_interval = 60

    def __init__(self, session_id):
        self.session_id = None
        self._granted = session_id
        self.closed = 0

    async def exchange(self, data):
        self.session_id = self._granted
        return {"result": True}

    async def close(self):
        self.closed += 1


async def test_a_dhip_login_that_grants_no_session_is_refused():
    client = DahuaRpc2Client("u", "p", "vth", 80, 554, object())
    client._dhip = _Dhip(session_id=None)

    with pytest.raises(ConnectionError, match="DHIP login granted no session"):
        await client._login_over_dhip()

    assert client._session_id is None


async def test_a_dhip_login_adopts_the_session_it_was_granted():
    client = DahuaRpc2Client("u", "p", "vth", 80, 554, object())
    client._dhip = _Dhip(session_id=12345)

    reply = await client._login_over_dhip()

    assert client._session_id == 12345
    assert reply["params"] == {"keepAliveInterval": 60}


# --- the recordings finder ---------------------------------------------------


@pytest.mark.parametrize("result", [True, 0, -1, "3"])
async def test_a_finder_id_that_is_no_object_is_refused(result):
    """`True` is an int in Python, so a bare isinstance would take it as
    object 1. It and the other non-ids are refused before any find."""
    client = _client({"mediaFileFind.factory.create": {"result": result}})

    with pytest.raises(ConnectionError, match="returned no object"):
        await client.async_find_recordings(0, "s", "e")

    assert client._session.methods == ["mediaFileFind.factory.create"]


def _one_page(*infos, close=None, destroy=None):
    pages = iter(
        [
            {"result": True, "params": {"found": len(infos), "infos": list(infos)}},
            {"result": True, "params": {"found": 0}},
        ]
    )
    return {
        "mediaFileFind.factory.create": {"result": 3},
        "mediaFileFind.findFile": {"result": True},
        "mediaFileFind.findNextFile": lambda: next(pages),
        "mediaFileFind.close": close or {"result": True},
        "mediaFileFind.destroy": destroy or {"result": True},
    }


async def test_a_find_with_no_session_logs_in_first():
    client = _client(_one_page(R1))
    client._session_id = None
    logins = []

    async def login():
        logins.append(1)
        client._session_id = "s2"

    client.login = login

    records = await client.async_find_recordings(0, "s", "e")

    assert logins == [1]
    assert [r["FilePath"] for r in records] == [R1["FilePath"]]


async def test_an_entry_that_is_not_a_file_is_passed_over():
    client = _client(_one_page(R1, "junk", None, R2))

    records = await client.async_find_recordings(0, "s", "e")

    assert sorted(r["FilePath"] for r in records) == [R1["FilePath"], R2["FilePath"]]


async def test_a_failed_cleanup_keeps_the_records_already_read():
    """Leaking the finder is the lesser cost: the caller still gets its list,
    and destroy is still asked after close failed."""

    def _boom():
        raise OSError("reset")

    client = _client(_one_page(R1, close=_boom, destroy=_boom))

    records = await client.async_find_recordings(0, "s", "e")

    assert [r["FilePath"] for r in records] == [R1["FilePath"]]
    assert client._session.methods[-2:] == [
        "mediaFileFind.close",
        "mediaFileFind.destroy",
    ]
