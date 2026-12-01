"""A discovered device that was ignored is not offered again (#1266).

Ignore works by storing an entry whose source is `ignore` and whose unique id is
the id the discovery flow had when the button was pressed. For a device found
by DHCP that id is its MAC. The DHCP step set that id and then never asked
whether an entry already held it: it compared the device's serial with the
configured entries, and the address with their data, and an ignored entry has
neither. So the card came back on the next announcement.

Reported on a DH-CS4006-4GT-60, a router that shares an OUI with the cameras
and is not one, which is the device Ignore exists for.

These run the real flow manager and Home Assistant's own ignore step, because
the fault was in what the step did not ask Home Assistant.
"""

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.dahua.config_flow as flow_module
from custom_components.dahua.const import CONF_ADDRESS, DOMAIN

MAC = "30ddaa000001"
FORMATTED_MAC = "30:dd:aa:00:00:01"
ADDRESS = "10.0.0.9"


@pytest.fixture(autouse=True)
def _integration(enable_custom_integrations):
    """The manager loads the handler by domain, so the component must exist."""
    yield


@pytest.fixture
def probes(monkeypatch):
    """Every unauthenticated identity probe the DHCP step sends, by address."""
    asked = []

    async def says_nothing(address):
        asked.append(address)
        return {}

    monkeypatch.setattr(flow_module, "async_probe_identity", says_nothing)
    return asked


def _announcement(mac=MAC, ip=ADDRESS):
    return DhcpServiceInfo(ip=ip, hostname="router", macaddress=mac)


async def _announce(hass, **kwargs):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_DHCP},
        data=_announcement(**kwargs),
    )


async def test_ignoring_a_card_stops_it_coming_back(hass, probes):
    """The report, start to finish, with Home Assistant's own Ignore."""
    offered = await _announce(hass)
    assert offered["type"] is FlowResultType.FORM, "first it is offered"

    ignored = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_IGNORE},
        data={"unique_id": FORMATTED_MAC, "title": "A router"},
    )
    assert ignored["type"] is FlowResultType.CREATE_ENTRY
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.source == config_entries.SOURCE_IGNORE
    assert entry.unique_id == FORMATTED_MAC, "the MAC is what Ignore records"

    again = await _announce(hass)

    assert again["type"] is FlowResultType.ABORT
    assert again["reason"] == "already_configured"
    assert hass.config_entries.flow.async_progress() == [], "and no card is left"


async def test_an_ignored_device_is_not_even_probed(hass, probes):
    """It announces itself every lease renewal, for as long as it is ignored."""
    MockConfigEntry(
        domain=DOMAIN,
        unique_id=FORMATTED_MAC,
        source=config_entries.SOURCE_IGNORE,
        data={},
    ).add_to_hass(hass)

    result = await _announce(hass)

    assert result["type"] is FlowResultType.ABORT
    assert probes == []


async def test_another_device_is_still_offered(hass, probes):
    MockConfigEntry(
        domain=DOMAIN,
        unique_id=FORMATTED_MAC,
        source=config_entries.SOURCE_IGNORE,
        data={},
    ).add_to_hass(hass)

    result = await _announce(hass, mac="30ddaa000002", ip="10.0.0.10")

    assert result["type"] is FlowResultType.FORM
    assert probes == ["10.0.0.10"]


async def test_a_configured_device_is_judged_as_it_was_before(hass, probes):
    """A configured entry's id is its serial, never a MAC, so the new question
    cannot match one. The address is still what stops this card."""
    MockConfigEntry(
        domain=DOMAIN, unique_id="SERIAL1", data={CONF_ADDRESS: ADDRESS}
    ).add_to_hass(hass)

    result = await _announce(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert probes == [ADDRESS], "reached by the address check, after the probe"
