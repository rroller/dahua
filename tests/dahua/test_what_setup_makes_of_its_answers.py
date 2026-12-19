"""Setup's answers that no test gave it, and what it concludes from each.

Built on the coordinator from test_what_setup_probes, which answers every
question emptily, so each test changes only the answer it is about.

* A recorder that names itself by number. Lorex NVRs answer `deviceType=31`
  and carry the model in `updateSerial` (the comment above the code). Setup
  treats a `deviceType` of `IP Camera` the same way. The model is what every
  model-string capability is gated on.
* The SDT4E425, whose CGI position read answers 400: setup must not ask it.
* The RemoteDevice read: an ONVIF channel is said once, plainly, and a refused
  read is an answer, not a failed setup.
* An HTTP error from setup itself: a 401 counts against the credential budget,
  anything else is a failed refresh that backs off.
"""

import logging
from types import SimpleNamespace

import pytest
from aiohttp import ClientResponseError
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.dahua.host import MAX_AUTH_REFUSALS

from .test_what_setup_probes import _coordinator, _refused

LOREX_MODEL = "DHI-NVR4108HS-8P-4KS2"


def _system_info(c, info):
    c.client.SHAPED["async_get_system_info"] = info


# --- the model a recorder names by number ------------------------------------


@pytest.mark.parametrize("reported", ["31", "IP Camera"])
async def test_the_model_comes_from_update_serial(hass, reported):
    c = _coordinator(hass)
    _system_info(c, {"deviceType": reported, "updateSerial": LOREX_MODEL})

    await c._async_update_data()

    assert c.model == LOREX_MODEL
    assert "get_device_type" not in c.client.asked, (
        "updateSerial already named the model, so getDeviceType is a request "
        "the device did not need to answer"
    )


async def test_without_update_serial_the_device_type_api_is_asked(hass):
    c = _coordinator(hass, model="DHI-NVR5208-8P-4KS2")
    _system_info(c, {"deviceType": "31"})

    await c._async_update_data()

    assert c.model == "DHI-NVR5208-8P-4KS2"
    assert "get_device_type" in c.client.asked


async def test_a_real_device_type_is_kept_and_update_serial_ignored(hass):
    c = _coordinator(hass)
    _system_info(c, {"deviceType": "IPC-HFW2431S", "updateSerial": LOREX_MODEL})

    await c._async_update_data()

    assert c.model == "IPC-HFW2431S"
    assert "get_device_type" not in c.client.asked


# --- the SDT4E425's position read --------------------------------------------


async def test_the_sdt4e425_is_not_asked_for_its_position(hass):
    """Its firmware answers HTTP 400 to the CGI getStatus while PTZ control
    works, so asking would only file a refusal."""
    c = _coordinator(hass)
    _system_info(c, {"deviceType": "SDT4E425-4F-GB-A-PV1"})

    await c._async_update_data()

    assert c._supports_ptz_position is False
    assert "async_get_ptz_position" not in c.client.asked


async def test_another_model_is_asked_for_its_position(hass):
    c = _coordinator(hass)
    _system_info(c, {"deviceType": "SD49225XA-HNR"})

    await c._async_update_data()

    assert c._supports_ptz_position is True
    assert "async_get_ptz_position" in c.client.asked


# --- which camera is on this channel -----------------------------------------


def _remote_device(c, answer):
    """Answer RemoteDevice with `answer` (or raise it), and every other table
    emptily, as the generic fake does."""
    tables = []

    async def get_config(name, *args, **kwargs):
        tables.append(name)
        if name != "RemoteDevice":
            return {}
        if isinstance(answer, Exception):
            raise answer
        return answer

    c.client.async_get_config = get_config
    return tables


def _onvif_warnings(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "over ONVIF" in r.getMessage()
    ]


async def test_an_onvif_channel_is_said_once_and_named(hass, caplog):
    c = _coordinator(hass)
    _remote_device(
        c,
        {
            "table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_0.ProtocolType": "Onvif",
            "table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_0.DeviceType": "IPC-X",
        },
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.dahua"):
        await c._async_update_data()

    said = _onvif_warnings(caplog)
    assert len(said) == 1
    assert said[0].startswith("Channel 0 of 10.0.0.5 is attached to the recorder")
    assert c.initialized is True


async def test_a_dahua_protocol_channel_says_nothing(hass, caplog):
    c = _coordinator(hass)
    _remote_device(
        c,
        {
            "table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_0.ProtocolType": "Private"
        },
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.dahua"):
        await c._async_update_data()

    assert _onvif_warnings(caplog) == []


async def test_a_refused_remote_device_read_is_an_answer(hass):
    """Setup finishes, the channel carries no model of its own, the refusal is
    filed under its own name, and nothing else is switched off by it."""
    c = _coordinator(hass)
    filed = []
    c._note_probe_refusal = lambda name, error: filed.append(name)
    c._channel_model = "left over"
    _remote_device(c, _refused())

    await c._async_update_data()

    assert c.initialized is True
    assert c._channel_model is None
    assert filed == ["channel_model"]


async def test_another_channels_onvif_camera_is_not_this_ones(hass, caplog):
    c = _coordinator(hass)
    _remote_device(
        c,
        {
            "table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_0.ProtocolType": "Private",
            "table.RemoteDevice.uuid:System_CONFIG_NETCAMERA_INFO_1.ProtocolType": "Onvif",
        },
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.dahua"):
        await c._async_update_data()

    assert _onvif_warnings(caplog) == []


# --- an HTTP error from setup itself -----------------------------------------


def _status(status):
    return ClientResponseError(
        request_info=SimpleNamespace(real_url="http://10.0.0.5/cgi-bin/x.cgi"),
        history=(),
        status=status,
    )


def _failing_setup(hass, error):
    c = _coordinator(hass)
    backed_off = []
    c._back_off_poll_interval = lambda failures: backed_off.append(failures)

    async def _streams():
        raise error

    c.client.get_max_extra_streams = _streams
    return c, backed_off


@pytest.mark.parametrize("status", [400, 500, 503])
async def test_an_http_error_during_setup_is_a_failed_refresh(hass, caplog, status):
    c, backed_off = _failing_setup(hass, _status(status))

    with caplog.at_level(logging.WARNING, logger="custom_components.dahua"):
        with pytest.raises(UpdateFailed, match="isn't fully initialized yet"):
            await c._async_update_data()

    assert c.initialized is False
    assert backed_off == [1]
    said = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("Failed to initialize device at 10.0.0.5: ")
    ]
    assert len(said) == 1
    assert str(status) in said[0]


async def test_one_401_during_setup_is_not_yet_a_wrong_password(hass):
    """#714: one refusal is not proof. The poll fails and tries again."""
    c, _ = _failing_setup(hass, _status(401))

    with pytest.raises(UpdateFailed, match="Authentication refused by 10.0.0.5"):
        await c._async_update_data()

    assert c.initialized is False


async def test_repeated_401s_during_setup_stop_the_polling(hass):
    """At the budget, ConfigEntryAuthFailed, which is what makes Home Assistant
    stop polling a device that will lock the address out (#729)."""
    c, _ = _failing_setup(hass, _status(401))

    for _ in range(MAX_AUTH_REFUSALS - 1):
        with pytest.raises(UpdateFailed):
            await c._async_update_data()

    with pytest.raises(ConfigEntryAuthFailed):
        await c._async_update_data()
