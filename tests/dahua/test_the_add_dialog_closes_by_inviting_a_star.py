"""The add dialog's closing message invites a star, once.

Home Assistant shows `config.create_entry.default` on the dialog that says a
device was added. The message names the repository through a placeholder,
because hassfest refuses a URL written into a translation string, so the two
halves are in different files and each is useless without the other: a string
with no placeholder supplied shows a raw `{repository_url}`, and a placeholder
with no string shows nothing.
"""

import json
import pathlib
import string
from types import SimpleNamespace

import pytest

from custom_components.dahua.config_flow import DahuaFlowHandler
from custom_components.dahua.const import (
    CONF_ADDRESS,
    CONF_CHANNEL,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_RTSP_PORT,
    CONF_USERNAME,
    REPOSITORY_URL,
)

COMPONENT = pathlib.Path(__file__).resolve().parents[2] / "custom_components" / "dahua"


def _closing_message() -> str:
    strings = json.loads(
        (COMPONENT / "translations" / "en.json").read_text(encoding="utf-8")
    )
    return strings["config"]["create_entry"]["default"]


def _placeholders(message: str) -> set:
    return {name for _, name, _, _ in string.Formatter().parse(message) if name}


async def _what_the_name_step_hands_over() -> dict:
    flow = DahuaFlowHandler()
    flow.init_info = {
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "x",
        CONF_ADDRESS: "192.0.2.1",
        CONF_PORT: "80",
        CONF_RTSP_PORT: "554",
        CONF_CHANNEL: 0,
    }
    flow._preview_markdown = ""
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda *args, **kwargs: [])
    )
    passed = {}
    flow.async_create_entry = lambda **kwargs: passed.update(kwargs)

    await flow.async_step_name({"name": "Front Door"})

    return passed


def _languages() -> list:
    return sorted(p.stem for p in (COMPONENT / "translations").glob("*.json"))


def _closing_message_in(language: str) -> str:
    strings = json.loads(
        (COMPONENT / "translations" / ("%s.json" % language)).read_text(
            encoding="utf-8"
        )
    )
    return strings["config"]["create_entry"]["default"]


def test_there_are_other_languages_to_check():
    assert len(_languages()) > 1 and "en" in _languages()


@pytest.mark.parametrize("language", _languages())
def test_every_language_closes_with_the_same_link(language):
    """A placeholder English does not supply shows as raw braces, and Home
    Assistant fails a translation whose placeholders differ from English."""
    message = _closing_message_in(language)

    assert _placeholders(message) == _placeholders(_closing_message())
    assert "\u2b50" in message
    assert "[GitHub]({repository_url})" in message
    assert "http" not in message
    assert message.count("\n\n") == 1, "two paragraphs, as in English"


@pytest.mark.parametrize("language", [l for l in _languages() if l != "en"])
def test_a_translation_is_not_the_english_sentence(language):
    assert _closing_message_in(language) != _closing_message()


def test_the_closing_message_invites_a_star_on_github():
    message = _closing_message()

    assert "[GitHub]({repository_url})" in message
    assert "⭐" in message


def test_the_message_holds_no_address_of_its_own():
    """hassfest fails a translation string with a URL in it."""
    assert "http" not in _closing_message()


async def test_the_name_step_supplies_every_placeholder_the_message_uses():
    passed = await _what_the_name_step_hands_over()

    supplied = passed.get("description_placeholders") or {}
    assert _placeholders(_closing_message()) == set(supplied)


async def test_the_link_is_the_repository():
    passed = await _what_the_name_step_hands_over()

    assert passed["description_placeholders"]["repository_url"] == REPOSITORY_URL
    assert REPOSITORY_URL == "https://github.com/rroller/dahua"


async def test_the_default_message_is_the_one_shown():
    """A `description` would point the dialog at another key, and there is
    only this one."""
    passed = await _what_the_name_step_hands_over()

    assert passed.get("description") is None


def test_the_repository_is_the_one_the_manifest_names():
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["documentation"] == REPOSITORY_URL


def test_the_readme_invites_one_before_its_first_heading():
    """The Marketplace shows the README (`render_readme` in hacs.json), so the
    line near its top is what the install dialog opens on."""
    root = COMPONENT.parents[1]
    assert json.loads((root / "hacs.json").read_text(encoding="utf-8"))["render_readme"]

    readme = (root / "README.md").read_text(encoding="utf-8")
    opening = readme[: readme.index("\n## ")]

    assert "⭐ on [GitHub](%s)" % REPOSITORY_URL in opening
