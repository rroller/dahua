"""The add and reconfigure dialogs only send people to menus they can open (#1283).

Both told people to "use re-authentication" to change a password. Home Assistant
has no such menu: it starts that step itself, when the device refuses the
credentials. A reporter went looking for it and could not find it.

The "already added" message also sent people to Configure for the address and the
port, which are on Reconfigure.
"""

import json
from pathlib import Path

import pytest

TRANSLATIONS = (
    Path(__file__).resolve().parents[2] / "custom_components" / "dahua" / "translations"
)

# What Home Assistant calls its own Reconfigure menu item in each language that
# explains these steps. The others say only that the device is already there.
RECONFIGURE = {"en": "Reconfigure", "es": "Reconfigurar"}


def _strings(language):
    return json.loads((TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8"))


def _advice(language):
    config = _strings(language)["config"]
    return {
        "reconfigure": config["step"]["reconfigure"]["description"],
        "already_configured": config["abort"]["already_configured"],
    }


@pytest.mark.parametrize("language", RECONFIGURE)
def test_nobody_is_told_to_open_re_authentication(language):
    for where, text in _advice(language).items():
        assert "authenticat" not in text.lower(), where
        assert "autentic" not in text.lower(), where


@pytest.mark.parametrize("language,menu", RECONFIGURE.items())
def test_the_address_and_port_are_where_the_message_says(language, menu):
    strings = _strings(language)
    on_reconfigure = strings["config"]["step"]["reconfigure"]["data"]
    on_configure = strings["options"]["step"]["user"]["data"]

    assert {"address", "port"} <= set(on_reconfigure)
    assert not {"address", "port"} & set(on_configure)
    assert f" {menu} " in _advice(language)["already_configured"]
