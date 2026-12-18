"""The doorbell chime blueprint is a file somebody imports, so it has to be right as shipped.

It is not part of the integration's code: Home Assistant loads it from the
repository URL in the README and runs it as an ordinary automation. Nothing
else here would notice a typo in it, an input it reads and never declares, or
a README link that points at a path the file is not at.

Asked for by an owner who wanted to choose which speakers ring when the door
station's button is pressed. Measured on Home Assistant 2026.11.3 with a
VTO2000A's Button Pressed sensor and a Sonos Arc: five plays, three seconds
apart, heard five times.
"""

import pathlib
import re

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
PATH = "blueprints/automation/dahua/doorbell_chime.yaml"


class _Input(str):
    """What `!input name` reads as here: the name, marked as an input."""


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_constructor(
    "!input", lambda loader, node: _Input(loader.construct_scalar(node))
)


@pytest.fixture(scope="module")
def blueprint():
    return yaml.load((ROOT / PATH).read_text(encoding="utf-8"), Loader=_Loader)


def _inputs_read(node):
    if isinstance(node, _Input):
        yield str(node)
    elif isinstance(node, dict):
        for value in node.values():
            yield from _inputs_read(value)
    elif isinstance(node, list):
        for value in node:
            yield from _inputs_read(value)


def test_it_is_an_automation_blueprint(blueprint):
    assert blueprint["blueprint"]["domain"] == "automation"
    assert blueprint["blueprint"]["name"]


def test_every_input_it_reads_is_one_it_declares(blueprint):
    """An undeclared one fails at import, on somebody else's machine."""
    declared = set(blueprint["blueprint"]["input"])
    body = {key: value for key, value in blueprint.items() if key != "blueprint"}

    assert set(_inputs_read(body)) <= declared


def test_every_input_it_declares_is_one_it_reads(blueprint):
    """A field on the form that changes nothing is worse than no field."""
    declared = set(blueprint["blueprint"]["input"])
    body = {key: value for key, value in blueprint.items() if key != "blueprint"}

    assert declared <= set(_inputs_read(body))


def test_the_doorbell_is_chosen_from_this_integrations_binary_sensors(blueprint):
    selector = blueprint["blueprint"]["input"]["doorbell"]["selector"]["entity"]

    assert selector["filter"] == [{"integration": "dahua", "domain": "binary_sensor"}]
    assert "multiple" not in selector


def test_more_than_one_speaker_can_be_chosen(blueprint):
    """The whole of what was asked for."""
    selector = blueprint["blueprint"]["input"]["speakers"]["selector"]["entity"]

    assert selector["multiple"] is True
    assert selector["filter"] == [{"domain": "media_player"}]


def test_it_runs_when_the_button_goes_on(blueprint):
    (trigger,) = blueprint["triggers"]

    assert trigger["trigger"] == "state"
    assert trigger["entity_id"] == "doorbell"
    assert trigger["to"] == "on"


def test_a_press_during_the_chime_does_not_start_a_second_one(blueprint):
    assert blueprint["mode"] == "single"
    assert blueprint["max_exceeded"] == "silent"


def test_the_sound_goes_to_the_chosen_speakers_as_chosen(blueprint):
    (step,) = blueprint["actions"]
    play, wait = step["repeat"]["sequence"]

    assert play["action"] == "media_player.play_media"
    assert play["target"] == {"entity_id": "speakers"}
    assert play["data"] == {
        "media_content_id": "sound",
        "media_content_type": "music",
        "announce": "announce",
    }
    assert wait["then"] == [{"delay": {"seconds": "gap"}}]


def test_the_repeat_count_is_a_whole_number_whatever_the_slider_hands_over(blueprint):
    """A number selector gives 3.0, and `repeat: count:` wants 3."""
    assert blueprint["variables"] == {"times": "repeat_count"}
    assert "int" in blueprint["actions"][0]["repeat"]["count"]


def test_there_is_no_wait_after_the_last_play(blueprint):
    """Or the automation is still running, and deaf to the next press, for a
    gap after the sound has finished."""
    wait = blueprint["actions"][0]["repeat"]["sequence"][1]

    assert "repeat.last" in wait["if"][0]["value_template"]


def test_the_defaults_are_one_play_as_an_announcement(blueprint):
    inputs = blueprint["blueprint"]["input"]

    assert inputs["repeat_count"]["default"] == 1
    assert inputs["announce"]["default"] is True
    assert "default" not in inputs["sound"], "there is no sound every install has"
    assert "default" not in inputs["speakers"]


def test_the_readme_links_to_where_the_file_is():
    """Every import button, not only the first: the README has one in the
    Blueprints section near the top and one in the doorbell section."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    links = re.findall(r"blueprint_import/\?blueprint_url=(\S+?)\)", readme)

    base = "https%3A%2F%2Fgithub.com%2Frroller%2Fdahua%2Fblob%2Fmain%2F"

    assert links.count(base + PATH.replace("/", "%2F")) == 2
    # And every button, whichever blueprint it is for, names a file that is here.
    for link in links:
        assert link.startswith(base)
        assert (ROOT / link.removeprefix(base).replace("%2F", "/")).is_file(), link
