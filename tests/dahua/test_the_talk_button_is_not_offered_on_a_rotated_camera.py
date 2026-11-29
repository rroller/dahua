"""A camera Home Assistant rotates has no talk button (#1254).

A camera entity has an Orientation setting. With anything but "No transform",
Home Assistant's go2rtc integration hands go2rtc an ffmpeg source built from
the camera's RTSP address, and the talk-back track of the RTSP session is not
part of that. @mrhteriyaki measured it on a DH-IPC-HDW3849H-AS-PV: the button
was shown, the microphone was captured, and nothing reached the camera.

The setting lives in the entity registry's options, so the entity is given a
registry entry the way Home Assistant gives it one and its own hooks are
called.
"""

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua import camera as camera_module
from custom_components.dahua.camera import (
    NO_TRANSFORM,
    DahuaCamera,
    stream_is_transformed,
    two_way_audio_supported,
)


@dataclass(frozen=True, kw_only=True)
class _Capabilities:
    two_way_audio: bool = False


@pytest.fixture(autouse=True)
def capabilities(monkeypatch):
    monkeypatch.setattr(camera_module, "CameraEntityCapabilities", _Capabilities)


class _Client:
    @staticmethod
    def to_stream_name(subtype):
        return "Main" if subtype == 0 else "Sub"

    @staticmethod
    def get_rtsp_stream_url(channel, subtype):
        return "rtsp://host/cam?channel=%s&subtype=%s" % (channel, subtype)


class _Coordinator:
    """A device that can be talked to: the rotation is the only thing varied."""

    client = _Client()
    channel_option = DahuaDataUpdateCoordinator.channel_option
    data: dict = {}
    last_update_success = True

    def __init__(self, talks=True):
        self.config_entry = SimpleNamespace(title="Porch", data={}, options={})
        self._channel_config = {}
        self._talks = talks
        self.listeners = []

    def supports_talking(self):
        return self._talks

    def async_add_listener(self, update, context=None):
        self.listeners.append(update)
        return lambda: None

    def get_channel(self):
        return 0

    def get_channel_number(self):
        return 1

    def get_serial_number(self):
        return "SERIAL"


def _entry(orientation=None):
    """A registry entry as Home Assistant's camera integration leaves it."""
    options = {} if orientation is None else {"camera": {"orientation": orientation}}
    return SimpleNamespace(options=options)


def _camera(talks=True):
    coordinator = _Coordinator(talks)
    return DahuaCamera(coordinator, 0, coordinator.config_entry)


def _talks(camera):
    return camera._attr_camera_entity_capabilities.two_way_audio


# --- what counts as transformed ---------------------------------------------------------


def test_the_value_matches_home_assistants_own():
    """Ours is a copy of a number, so it is checked against the original."""
    from homeassistant.components.stream import Orientation

    assert NO_TRANSFORM == Orientation.NO_TRANSFORM


@pytest.mark.parametrize("orientation", [2, 3, 4, 5, 6, 7, 8])
def test_every_orientation_but_the_first_is_a_transform(orientation):
    """All seven go through ffmpeg: mirror and flip as well as the rotations."""
    assert stream_is_transformed(_entry(orientation)) is True


def test_home_assistants_own_enum_is_read_the_same_way():
    """Fresh from the settings dialog the option holds the enum, and after a
    restart the number it was saved as."""
    from homeassistant.components.stream import Orientation

    assert stream_is_transformed(_entry(Orientation.ROTATE_RIGHT)) is True
    assert stream_is_transformed(_entry(Orientation.NO_TRANSFORM)) is False


@pytest.mark.parametrize(
    "entry",
    [
        None,
        SimpleNamespace(options={}),
        SimpleNamespace(options={"camera": {}}),
        SimpleNamespace(options={"camera": {"preload_stream": True}}),
        SimpleNamespace(options=None),
        _entry(1),
    ],
)
def test_a_camera_nobody_turned_is_not_transformed(entry):
    assert stream_is_transformed(entry) is False


def test_a_value_that_is_not_a_number_is_not_taken_for_no_transform():
    assert stream_is_transformed(_entry("sideways")) is True


def test_a_transform_takes_talking_away():
    assert two_way_audio_supported(True, False, True) is False
    assert two_way_audio_supported(True, False, False) is True
    assert two_way_audio_supported(True, False) is True, "and it defaults to none"


# --- the entity ------------------------------------------------------------------------


def test_before_it_has_a_registry_entry_the_camera_offers_talking():
    assert _talks(_camera()) is True


async def test_joining_home_assistant_rotated_takes_the_button_away():
    """The entity is built before it is registered, so the answer handed over
    at build cannot know. This is the first moment it can."""
    camera = _camera()
    camera.registry_entry = _entry(8)

    await camera.async_added_to_hass()

    assert _talks(camera) is False


async def test_joining_home_assistant_unrotated_keeps_it():
    camera = _camera()
    camera.registry_entry = _entry()

    await camera.async_added_to_hass()

    assert _talks(camera) is True


async def test_joining_still_listens_to_the_coordinator():
    """The hook is overridden, and what it overrode is what subscribes the
    entity to polls."""
    camera = _camera()
    camera.registry_entry = _entry()

    await camera.async_added_to_hass()

    assert len(camera.coordinator.listeners) == 1


def test_turning_the_picture_takes_the_button_away_at_once():
    camera = _camera()
    camera.registry_entry = _entry()
    camera.async_registry_entry_updated()
    assert _talks(camera) is True

    camera.registry_entry = _entry(6)
    camera.async_registry_entry_updated()

    assert _talks(camera) is False


def test_putting_it_back_brings_the_button_back():
    camera = _camera()
    camera.registry_entry = _entry(3)
    camera.async_registry_entry_updated()
    assert _talks(camera) is False

    camera.registry_entry = _entry(1)
    camera.async_registry_entry_updated()

    assert _talks(camera) is True


def test_a_poll_does_not_bring_the_button_back_to_a_rotated_camera(monkeypatch):
    """The poll refreshes the same answer, for a camera whose audio output was
    answered late. It must reach the same conclusion about the rotation."""
    camera = _camera()
    camera.registry_entry = _entry(8)
    camera.async_registry_entry_updated()
    monkeypatch.setattr(camera, "async_write_ha_state", lambda: None)

    camera._handle_coordinator_update()

    assert _talks(camera) is False


def test_a_camera_that_cannot_be_talked_to_gains_nothing_from_being_upright():
    camera = _camera(talks=False)
    camera.registry_entry = _entry(1)
    camera.async_registry_entry_updated()

    assert _talks(camera) is False


def test_the_readme_says_a_rotated_camera_has_no_button():
    import pathlib

    readme = (pathlib.Path(__file__).resolve().parents[2] / "README.md").read_text(
        encoding="utf-8"
    )
    section = readme[readme.index("### Talking from Home Assistant") :]
    section = section[: section.index("\n## ")]

    assert "Orientation" in section
    assert "No transform" in section
