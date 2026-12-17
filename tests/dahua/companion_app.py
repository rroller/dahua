"""The part of Home Assistant's phone app integration the blueprint uses.

A stand-in, because the real `mobile_app` imports the cloud integration, which
needs packages the test environment does not have.

`PhoneAction` is its device action, with the same lookup as
homeassistant/components/mobile_app/device_action.py: from the device to the
phone, then to the notify action that belongs to that phone, and an error where
there is none. `_House` in test_the_person_alert_blueprint.py decides by hand
which phones have an action; test_the_person_alert_reaches_the_phone_that_was_
picked.py lets Home Assistant's notify registry decide.
"""

from homeassistant.components.device_automation import InvalidDeviceAutomationConfig
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import template
from pytest_homeassistant_custom_component.common import (
    MockModule,
    mock_integration,
    mock_platform,
)


class PhoneAction:
    """Stands in for the `mobile_app.device_action` module."""

    # The device is plain text there too: a template would be taken literally.
    ACTION_SCHEMA = cv.DEVICE_ACTION_BASE_SCHEMA.extend(
        {
            "type": "notify",
            "title": cv.template,
            "message": cv.template,
            "data": cv.template_complex,
        }
    )

    def __init__(self, hass, notify_action_of):
        """`notify_action_of` gives a device's notify action, or None."""
        self._notify_action_of = notify_action_of
        mock_integration(hass, MockModule("mobile_app"))
        mock_platform(hass, "mobile_app.device_action", self)

    async def async_call_action_from_config(self, hass, config, variables, context):
        if (action := self._notify_action_of(config["device_id"])) is None:
            raise InvalidDeviceAutomationConfig(
                "Unable to find notify service for webhook ID"
            )
        await hass.services.async_call(
            "notify",
            action,
            {
                key: template.render_complex(config[key], variables)
                for key in ("title", "message", "data")
                if key in config
            },
            blocking=True,
            context=context,
        )
