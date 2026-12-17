"""Two phones of one name, through Home Assistant's own notify registry.

The app's notify action is named after the phone, and Home Assistant keeps one
action for each name. So an alert for one "Pixel" could arrive on the other,
picture and all (the second review of #1284). The doubles in
test_the_person_alert_blueprint.py cannot show that, because they are the
actions.

Here Home Assistant makes the actions, from names, as it does for the app. The
app itself is a stand-in: the real one imports the cloud integration, which
needs packages the test environment does not have.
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
        actions = _AppActions(names, self._pushes)
        await actions.async_setup(self.hass, "mobile_app", "mobile_app")
        await actions.async_register_services()
        await self.hass.async_block_till_done()
        return ids

    async def alert(self, picked):
        """Make the automation for these phones and let the camera see a person."""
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
        values.update({"camera": CAMERA, "phones": picked, "quiet": 0})
        assert await async_setup_component(
            self.hass,
            automation.DOMAIN,
            {automation.DOMAIN: [yaml_util.substitute(blueprint, values)]},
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


@pytest.mark.parametrize("picked", [0, 1])
@pytest.mark.parametrize("other", ["Pixel", "pixel", "Pixel!"])
async def test_only_the_phone_that_was_picked_is_told(phones, picked, other):
    """Names that make the same action name are the same name here."""
    ids = await phones.register(("a", "Pixel"), ("b", other))
    await phones.alert([ids[picked]])

    (phone,) = phones.sent
    assert phone == ("a", "b")[picked]
    push = phones.sent[phone]
    assert push["title"] == "Person at Driveway"
    assert "same name" in push["message"]
    assert "data" not in push


async def test_both_phones_of_one_name_are_each_told_once(phones):
    ids = await phones.register(("a", "Pixel"), ("b", "Pixel"))
    await phones.alert(ids)

    assert set(phones.sent) == {"a", "b"}


async def test_phones_with_their_own_names_get_the_picture(phones):
    ids = await phones.register(("a", "Pixel"), ("b", "Pixel 2"), ("c", "Tablet"))
    await phones.alert(ids[:2])

    assert set(phones.sent) == {"a", "b"}
    for push in phones.sent.values():
        assert push["data"]["image"].startswith("/media/local/person_driveway_main_")
        assert "same name" not in push["message"]


async def test_a_shared_name_does_not_cost_the_other_phones_their_picture(phones):
    ids = await phones.register(("a", "Pixel"), ("b", "Pixel"), ("c", "Tablet"))
    await phones.alert([ids[0], ids[2]])

    assert set(phones.sent) == {"a", "c"}
    assert "data" not in phones.sent["a"]
    assert "image" in phones.sent["c"]["data"]


async def test_a_phone_renamed_for_its_owner_still_gets_the_picture(hass, phones):
    """The action keeps the app's own name for the phone, not the one given here."""
    ids = await phones.register(("a", "Pixel"), ("b", "Tablet"))
    dr.async_get(hass).async_update_device(ids[0], name_by_user="Tablet")
    await phones.alert([ids[0]])

    assert set(phones.sent) == {"a"}
    assert "image" in phones.sent["a"]["data"]


async def test_a_phone_that_cannot_be_pushed_to_is_skipped(phones):
    ids = await phones.register(("a", "Old", False), ("b", "Tablet"))
    await phones.alert(ids)

    assert set(phones.sent) == {"b"}


async def _entry_with_an_entity(hass, title, domain="demo", name="Something else"):
    """Another integration, with a device and an entity of its own."""
    entry = MockConfigEntry(domain=domain, title=title)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(domain, "x")}, name=name
    )
    entity = er.async_get(hass).async_get_or_create(
        "sensor", domain, "x", device_id=device.id, config_entry=entry
    )
    hass.states.async_set(entity.entity_id, "1")


@pytest.mark.parametrize("picked", [0, 1])
@pytest.mark.parametrize("title", ["mobile_app", "Pixel"])
async def test_another_integrations_title_does_not_hide_the_other_phone(
    hass, phones, picked, title
):
    """Home Assistant finds an entry by its title before it tries the domain
    (the third review of #1284)."""
    ids = await phones.register(("a", "Pixel"), ("b", "Pixel"))
    await _entry_with_an_entity(hass, title)
    await phones.alert([ids[picked]])

    assert set(phones.sent) == {("a", "b")[picked]}
    (push,) = phones.sent.values()
    assert "data" not in push


@pytest.mark.parametrize("title", ["mobile_app", "Pixel"])
async def test_another_integrations_title_does_not_cost_the_picture(
    hass, phones, title
):
    ids = await phones.register(("a", "Pixel"), ("b", "Tablet"))
    await _entry_with_an_entity(hass, title)
    await phones.alert([ids[0]])

    assert set(phones.sent) == {"a"}
    assert "image" in phones.sent["a"]["data"]


async def test_a_device_without_the_app_may_have_the_phones_name(hass, phones):
    """A router often lists the phone too. It has no action to take the alert."""
    ids = await phones.register(("a", "Pixel"))
    await _entry_with_an_entity(hass, "Router", name="Pixel")
    await phones.alert(ids)

    assert "image" in phones.sent["a"]["data"]


async def test_a_phone_disabled_here_still_counts(hass, phones):
    """It has no states left, and the app keeps its action all the same."""
    ids = await phones.register(("a", "Pixel"), ("b", "Pixel"))
    registry = er.async_get(hass)
    for entity in er.async_entries_for_device(registry, ids[1]):
        registry.async_update_entity(
            entity.entity_id, disabled_by=er.RegistryEntryDisabler.DEVICE
        )
        hass.states.async_remove(entity.entity_id)
    await phones.alert([ids[0]])

    assert set(phones.sent) == {"a"}
    assert "data" not in phones.sent["a"]
