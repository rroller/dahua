"""The person alert blueprint, run by a real Home Assistant.

Home Assistant loads the file from the repository URL in the README, so nothing
else here would notice a fault in it. Its condition is a template over the raw
event, and a template that is wrong does not fail: it renders false, and the
alert never comes. So each case fires an event and looks at what was sent.

The sizes are measured on one driveway camera over 58 "Human" events checked
against the footage: a cat and insects stood 448 to 992 tall on the device's
8192 scale, people 1200 to 2480.
"""

import asyncio
import pathlib
import re
from datetime import timedelta

import pytest
from homeassistant.components import automation
from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint.models import Blueprint
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util import yaml as yaml_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
PATH = "blueprints/automation/dahua/person_alert.yaml"
CARD = "dashboard/person-alert-card.js"
CAMERA = "camera.driveway_main"

CAT = 992
PERSON = 1200


def _blueprint():
    return yaml_util.load_yaml(str(ROOT / PATH))


class _House:
    """A camera, two phones, and whatever the automation did with them."""

    def __init__(self, hass):
        self.hass = hass
        devices = dr.async_get(hass)
        dahua = MockConfigEntry(domain="dahua")
        dahua.add_to_hass(hass)
        self.camera, self.other = (
            devices.async_get_or_create(
                config_entry_id=dahua.entry_id,
                identifiers={("dahua", serial)},
                # The same name on purpose: cameras are told apart by device.
                name="Rear Driveway",
            ).id
            for serial in ("SERIAL_3", "SERIAL_4")
        )
        er.async_get(hass).async_get_or_create(
            "camera",
            "dahua",
            "SERIAL_3_main",
            suggested_object_id="driveway_main",
            device_id=self.camera,
            config_entry=dahua,
        )
        app = MockConfigEntry(domain="mobile_app")
        app.add_to_hass(hass)
        self.phones = [
            devices.async_get_or_create(
                config_entry_id=app.entry_id,
                identifiers={("mobile_app", name)},
                name=name,
            ).id
            for name in ("My Phone", "Tablet")
        ]
        self.snapshots = async_mock_service(hass, "camera", "snapshot")
        self.sent = async_mock_service(hass, "notify", "mobile_app_my_phone")
        self.sent_to_tablet = async_mock_service(hass, "notify", "mobile_app_tablet")

    async def start(self, **inputs):
        blueprint = _blueprint()
        declared = blueprint.pop("blueprint")["input"]
        values = {
            name: field["default"]
            for name, field in declared.items()
            if "default" in field
        }
        # No quiet minutes unless a test is about them: the run would still be
        # going, and async_block_till_done waits for it in real time.
        values.update({"camera": CAMERA, "phones": self.phones, "quiet": 0, **inputs})
        config = yaml_util.substitute(blueprint, values)
        assert await async_setup_component(
            self.hass, automation.DOMAIN, {automation.DOMAIN: config}
        )
        await self.hass.async_block_till_done()

    async def see(self, **event):
        self.hass.bus.async_fire(
            "dahua_event_received", {"device_id": self.camera, **event}
        )
        await self.hass.async_block_till_done()


@pytest.fixture
def house(hass):
    return _House(hass)


def _crossing(kind="Human", height=None, code="CrossRegionDetection"):
    seen = {"ObjectType": kind}
    if height is not None:
        seen["BoundingBox"] = [100, 200, 900, 200 + height]
    return {"Code": code, "action": "Start", "data": {"Object": seen}}


async def test_a_person_sends_the_picture_to_every_phone(house):
    await house.start()
    await house.see(**_crossing())

    (snapshot,) = house.snapshots
    assert snapshot.data["entity_id"] == [CAMERA]
    path = snapshot.data["filename"]
    assert re.fullmatch(r"/media/person_rear_driveway_\d{8}_\d{6}\.jpg", path)

    (sent,) = house.sent
    assert len(house.sent_to_tablet) == 1
    assert sent.data["title"] == "Person at Rear Driveway"
    assert sent.data["data"]["image"] == path.replace("/media/", "/media/local/")


async def test_a_tap_opens_the_live_camera_without_the_page(house):
    await house.start()
    await house.see(**_crossing())

    data = house.sent[0].data["data"]
    assert data["clickAction"] == data["url"] == f"entityId:{CAMERA}"
    assert data["actions"] == [
        {"action": "URI", "title": "Live view", "uri": f"entityId:{CAMERA}"}
    ]


async def test_a_tap_opens_that_alerts_own_snapshot_with_the_page(house):
    await house.start(page="/person-alerts/driveway")
    await house.see(**_crossing())

    data = house.sent[0].data["data"]
    file = house.snapshots[0].data["filename"].removeprefix("/media/")
    assert data["clickAction"] == data["url"] == f"/person-alerts/driveway?file={file}"
    # Live stays one tap away.
    assert data["actions"][0]["uri"] == f"entityId:{CAMERA}"


@pytest.mark.parametrize(
    "event",
    [
        _crossing(code="CrossLineDetection"),
        _crossing(kind="human"),
        {"Code": "SmartMotionHuman", "action": "Start", "data": {}},
        {"Code": "SmartMotionHuman", "action": "Pulse"},
        # The other stream's spelling of the keys.
        {
            "Code": "CrossRegionDetection",
            "Action": "Start",
            "Data": {"Object": {"ObjectType": "Human"}},
        },
    ],
)
async def test_every_way_a_person_is_reported_alerts(house, event):
    await house.start()
    await house.see(**event)

    assert len(house.sent) == 1


@pytest.mark.parametrize(
    "event",
    [
        _crossing(kind="Vehicle"),
        {**_crossing(), "action": "Stop"},
        {"Code": "VideoMotion", "action": "Start", "data": {}},
        # A truncated payload arrives as text, and a device sends a null object.
        {"Code": "CrossRegionDetection", "action": "Start", "data": "{trunc"},
        {"Code": "CrossRegionDetection", "action": "Start", "data": {"Object": None}},
    ],
)
async def test_nothing_else_does(house, event):
    await house.start()
    await house.see(**event)

    assert house.snapshots == house.sent == []
    # And it is still listening: the condition said no rather than breaking.
    await house.see(**_crossing())
    assert len(house.sent) == 1


async def test_another_camera_of_the_same_name_does_not_alert(house):
    await house.start()
    await house.see(**{**_crossing(), "device_id": house.other})

    assert house.sent == []


async def test_something_small_is_left_out_only_when_asked(house):
    await house.start(smallest=13)
    await house.see(**_crossing(height=CAT))
    assert house.sent == []

    await house.see(**_crossing(height=PERSON))
    assert len(house.sent) == 1


@pytest.mark.parametrize("event", [_crossing(height=CAT), _crossing()])
async def test_by_default_no_size_is_too_small(house, event):
    await house.start()
    await house.see(**event)

    assert len(house.sent) == 1


async def test_a_person_of_no_stated_size_alerts_whatever_the_limit(house):
    await house.start(smallest=50)
    await house.see(**_crossing())

    assert len(house.sent) == 1


async def test_a_second_person_waits_for_the_quiet_minutes(house, freezer):
    hass = house.hass

    async def see_one():
        hass.bus.async_fire(
            "dahua_event_received", {"device_id": house.camera, **_crossing()}
        )
        # Enough turns to reach the delay, without waiting for it to end.
        for _ in range(100):
            await asyncio.sleep(0)

    await house.start(quiet=2)
    await see_one()
    await see_one()
    assert len(house.sent) == 1

    freezer.tick(timedelta(minutes=2, seconds=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    await see_one()
    assert len(house.sent) == 2


def test_the_form_offers_only_this_integrations_cameras_and_app_devices():
    fields = _blueprint()["blueprint"]["input"]

    assert fields["camera"]["selector"]["entity"]["filter"] == [
        {"integration": "dahua", "domain": "camera"}
    ]
    assert fields["phones"]["selector"]["device"] == {
        "multiple": True,
        "filter": [{"integration": "mobile_app"}],
    }


def test_only_the_camera_and_the_phones_have_to_be_chosen():
    fields = _blueprint()["blueprint"]["input"]

    assert {n: f["default"] for n, f in fields.items() if "default" in f} == {
        "smallest": 0,
        "quiet": 2,
        "page": "",
    }


def test_home_assistant_accepts_it_as_an_automation_blueprint():
    """The check an import makes, and `start` above goes around."""
    Blueprint(
        _blueprint(),
        expected_domain=automation.DOMAIN,
        schema=AUTOMATION_BLUEPRINT_SCHEMA,
    )


def test_every_input_is_declared_and_read():
    blueprint = _blueprint()
    declared = set(blueprint.pop("blueprint")["input"])

    assert yaml_util.extract_inputs(blueprint) == declared


def test_the_readme_links_to_where_the_files_are():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    link = "https%3A%2F%2Fgithub.com%2Frroller%2Fdahua%2Fblob%2Fmain%2F" + PATH.replace(
        "/", "%2F"
    )
    assert f"blueprint_url={link})" in readme
    assert f"https://raw.githubusercontent.com/rroller/dahua/main/{CARD}" in readme
    assert (ROOT / CARD).is_file()
