"""Two phones of one name, through Home Assistant's own notify registry.

The app's notify action is named after the phone, and Home Assistant keeps one
action for each name. So an alert for one "Pixel" could arrive on the other,
picture and all. Three reviews of #1284 each found another way to miss that a
name was shared, the last a disabled phone called "Pixel!", so the blueprint no
longer asks: it uses the action that is tied to the phone itself.

Here Home Assistant makes the notify actions, from names, as it does for the app.
The app is a stand-in (see companion_app.py).
"""

import pathlib

import pytest
from homeassistant.components import automation
from homeassistant.components.notify import (
    BaseNotificationService,
    NotifyEntity,
    NotifyEntityFeature,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.setup import async_setup_component
from homeassistant.util import yaml as yaml_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
    async_mock_service,
)

from .companion_app import PhoneAction

ROOT = pathlib.Path(__file__).resolve().parents[2]
BLUEPRINT = ROOT / "blueprints/automation/dahua/person_alert.yaml"
CAMERA = "camera.driveway_main"


class _AppActions(BaseNotificationService):
    """The app's actions: one target for each name, the last phone to have it."""

    def __init__(self, names, pushes):
        self._names = names
        self._pushes = pushes

    @property
    def targets(self):
        return {name: phone for phone, name in self._names.items()}

    async def async_send_message(self, message="", **kwargs):
        for phone in kwargs["target"]:
            self._pushes.append((phone, {"message": message, **kwargs}))


class _AppEntity(NotifyEntity):
    """The app's notify entity: words only, and tied to its own phone."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = NotifyEntityFeature.TITLE

    def __init__(self, phone, name, pushes):
        self._phone = phone
        self._pushes = pushes
        self._attr_unique_id = phone
        self._attr_device_info = DeviceInfo(
            identifiers={("mobile_app", phone)}, name=name
        )

    async def async_send_message(self, message, title=None):
        self._pushes.append((self._phone, {"message": message, "title": title}))


class _Phones:
    def __init__(self, hass):
        self.hass = hass
        self._pushes = []
        self._actions = None

    def _notify_action_of(self, device_id):
        """The action whose target is this phone, as the app looks it up."""
        ((_, phone),) = dr.async_get(self.hass).async_get(device_id).identifiers
        for action, target in self._actions.registered_targets.items():
            if target == phone:
                return action
        return None

    async def register(self, *phones):
        """Register (id, name) or (id, name, can_push) and give the device ids."""
        assert await async_setup_component(self.hass, "notify", {})
        ids = []
        names = {}
        for phone, name, *push in phones:
            entry = MockConfigEntry(domain="mobile_app", title=name)
            entry.add_to_hass(self.hass)
            if push != [False]:
                names[phone] = name
                platform = MockEntityPlatform(
                    self.hass, domain="notify", platform_name="mobile_app"
                )
                platform.config_entry = entry
                await platform.async_add_entities(
                    [_AppEntity(phone, name, self._pushes)]
                )
            device = dr.async_get(self.hass).async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={("mobile_app", phone)},
                name=name,
            )
            ids.append(device.id)
        self._actions = _AppActions(names, self._pushes)
        await self._actions.async_setup(self.hass, "mobile_app", "mobile_app")
        await self._actions.async_register_services()
        PhoneAction(self.hass, self._notify_action_of)
        await self.hass.async_block_till_done()
        return ids

    async def alert(self, picked):
        """Make an automation for each phone and let the camera see a person."""
        dahua = MockConfigEntry(domain="dahua")
        dahua.add_to_hass(self.hass)
        camera = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=dahua.entry_id,
            identifiers={("dahua", "SERIAL")},
            name="Driveway",
        )
        er.async_get(self.hass).async_get_or_create(
            "camera",
            "dahua",
            "SERIAL_main",
            suggested_object_id="driveway_main",
            device_id=camera.id,
            config_entry=dahua,
        )
        async_mock_service(self.hass, "camera", "snapshot")
        blueprint = yaml_util.load_yaml(str(BLUEPRINT))
        declared = blueprint.pop("blueprint")["input"]
        values = {n: f["default"] for n, f in declared.items() if "default" in f}
        values.update({"camera": CAMERA, "quiet": 0})
        assert await async_setup_component(
            self.hass,
            automation.DOMAIN,
            {
                automation.DOMAIN: [
                    yaml_util.substitute(blueprint, {**values, "phone": phone})
                    for phone in picked
                ]
            },
        )
        await self.hass.async_block_till_done()
        self.hass.bus.async_fire(
            "dahua_event_received",
            {"device_id": camera.id, "Code": "SmartMotionHuman", "action": "Start"},
        )
        await self.hass.async_block_till_done()

    @property
    def sent(self):
        """What each phone got. A phone told twice fails here."""
        by_phone = dict(self._pushes)
        assert len(by_phone) == len(self._pushes)
        return by_phone


@pytest.fixture
def phones(hass):
    return _Phones(hass)


def _has_the_picture(push):
    return push.get("data", {}).get("image", "").startswith("/media/local/person_")


@pytest.mark.parametrize("picked", [0, 1])
@pytest.mark.parametrize("other", ["Pixel", "pixel", "Pixel!"])
async def test_only_the_phone_that_was_picked_is_told(phones, picked, other):
    """Names that make the same action name are the same name here. The phone that
    registered last has the action, so only that one can be sent the picture."""
    ids = await phones.register(("a", "Pixel"), ("b", other))
    await phones.alert([ids[picked]])

    (phone,) = phones.sent
    assert phone == ("a", "b")[picked]
    push = phones.sent[phone]
    assert push["title"] == "Person at Driveway"
    assert _has_the_picture(push) is (phone == "b")
    assert ("same name" in push["message"]) is (phone == "a")


async def test_both_phones_of_one_name_are_each_told_once(phones):
    ids = await phones.register(("a", "Pixel"), ("b", "Pixel"))
    await phones.alert(ids)

    assert set(phones.sent) == {"a", "b"}


async def test_phones_with_their_own_names_get_the_picture(phones):
    ids = await phones.register(("a", "Pixel"), ("b", "Pixel 2"), ("c", "Tablet"))
    await phones.alert(ids[:2])

    assert set(phones.sent) == {"a", "b"}
    for push in phones.sent.values():
        assert _has_the_picture(push)
        assert "same name" not in push["message"]


async def test_a_phone_renamed_for_its_owner_still_gets_the_picture(hass, phones):
    """The action keeps the app's own name for the phone, not the one given here."""
    ids = await phones.register(("a", "Pixel"), ("b", "Tablet"))
    dr.async_get(hass).async_update_device(ids[0], name_by_user="Tablet")
    await phones.alert([ids[0]])

    assert set(phones.sent) == {"a"}
    assert _has_the_picture(phones.sent["a"])


async def test_a_phone_that_cannot_be_pushed_to_is_told_nothing(phones):
    ids = await phones.register(("a", "Old", False), ("b", "Tablet"))
    await phones.alert([ids[0]])

    assert phones.sent == {}


@pytest.mark.parametrize("other", ["Pixel", "Pixel!"])
@pytest.mark.parametrize("picked", [0, 1])
async def test_a_phone_disabled_here_never_gets_anothers_alert(
    hass, phones, picked, other
):
    """The other phone has no states left, and the app keeps its action all the
    same. "Pixel!" is the fourth review: its name isn't even the one looked for."""
    ids = await phones.register(("a", "Pixel"), ("b", other))
    registry = er.async_get(hass)
    for entity in er.async_entries_for_device(registry, ids[1 - picked]):
        registry.async_update_entity(
            entity.entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )
        hass.states.async_remove(entity.entity_id)
    await phones.alert([ids[picked]])

    assert set(phones.sent) == {("a", "b")[picked]}


async def test_a_disabled_phone_without_an_action_is_told_nothing(hass, phones):
    """No picture and no entity to send words through: still not the other one."""
    ids = await phones.register(("a", "Pixel"), ("b", "Pixel!"))
    registry = er.async_get(hass)
    for entity in er.async_entries_for_device(registry, ids[0]):
        registry.async_update_entity(
            entity.entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )
        hass.states.async_remove(entity.entity_id)
    await phones.alert([ids[0]])

    assert phones.sent == {}
