"""The snapshot page's card, run in Node with the responses held back.

The card is JavaScript, and nothing else here runs it. These cases cover what a
slow Home Assistant or a slow picture can do between picking a snapshot and
seeing it: the page has to describe the picture it is showing, not the one it
was asked for (the review of #1284).

Node has no page, so the harness gives the card plain objects for its elements
and an Image whose load it fires by hand. Only the card's own methods run.
"""

import json
import os
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
CARD = ROOT / "dashboard" / "person-alert-card.js"

PREFIX = "person_driveway_main_"
FIRST = PREFIX + "20261217_101500_aaa.jpg"
SECOND = PREFIX + "20261217_111500_bbb.jpg"
THIRD = PREFIX + "20261217_121500_ccc.jpg"

HARNESS = """
globalThis.HTMLElement = class {};
let Card;
globalThis.customElements = { define: (name, card) => { Card = card; } };
const images = [];
globalThis.Image = class { constructor() { images.push(this); } };

%(card)s

const asked = [];
const card = Object.create(Card.prototype);
card._config = { name: "Driveway", camera: "camera.driveway_main", prefix: %(prefix)s };
card._hass = {
  locale: { language: "en" },
  callWS: (message) => new Promise((resolve, reject) => asked.push({ message, resolve, reject })),
};
card._el = {
  img: { src: "", alt: "" },
  picture: { hidden: true },
  when: { textContent: "" },
  big: { src: "", alt: "" },
  caption: { textContent: "" },
  dialog: { open: false, showModal() { this.open = true; }, close() { this.open = false; } },
};
card._mark = () => {};
card._place = () => {};

const settle = () => new Promise((done) => setTimeout(done, 0));
const answer = async (url) => { asked.shift().resolve({ url }); await settle(); };
// Out of turn: the request at `at` among those still waiting.
const answerAt = async (at, url) => { asked.splice(at, 1)[0].resolve({ url }); await settle(); };
const refuseAt = async (at) => {
  asked.splice(at, 1)[0].reject(new Error("refused"));
  await settle();
};
const look = () => ({
  shown: card._el.img.src,
  described: card._el.img.alt,
  hidden: card._el.picture.hidden,
  zoomed: card._el.big.src,
  caption: card._el.caption.textContent,
  open: card._el.dialog.open,
});
const zoom = () => { card._el.dialog.close(); card._zoom(); return look(); };

const seen = {};
(async () => {
  card._show(%(first)s);
  await answer("/first");
  images.at(-1).onload();
  seen.first = look();

  %(steps)s

  seen.times = { first: card._time(%(first)s), second: card._time(%(second)s),
                 third: card._time(%(third)s) };
  process.stdout.write(JSON.stringify(seen));
})().catch((err) => { console.error(err); process.exit(1); });
"""


def _node():
    node = shutil.which("node") or shutil.which("node.exe")
    if node is None:
        # CI must run these: a skip there would leave the card untested, as
        # the ffmpeg cases once were everywhere (AGENTS.md).
        if os.environ.get("CI"):
            pytest.fail("Node is not installed, so the card cannot be tested")
        pytest.skip("Node is not installed")
    return node


def _run(steps):
    program = HARNESS % {
        "card": CARD.read_text(encoding="utf-8"),
        "prefix": json.dumps(PREFIX),
        "first": json.dumps(FIRST),
        "second": json.dumps(SECOND),
        "third": json.dumps(THIRD),
        "steps": steps,
    }
    done = subprocess.run(
        [_node(), "-"],
        input=program,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=8,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_shown_picture_is_described_as_itself():
    seen = _run("")

    assert seen["first"] == {
        "shown": "/first",
        "described": f"Driveway, {seen['times']['first']}",
        "hidden": False,
        "zoomed": "",
        "caption": "",
        "open": False,
    }


def test_zoomed_while_the_next_is_being_found_it_shows_the_last_as_itself():
    """rroller's case: Home Assistant slow to say where the next one is."""
    seen = _run(f"""
        card._show({json.dumps(SECOND)});
        await settle();
        seen.zoomed = zoom();
        """)

    assert seen["zoomed"]["zoomed"] == "/first"
    assert seen["zoomed"]["caption"] == seen["times"]["first"]
    assert seen["times"]["first"] != seen["times"]["second"]


def test_zoomed_while_the_next_is_downloading_it_shows_the_last_as_itself():
    """The second window: its address is known and it has not arrived."""
    seen = _run(f"""
        card._show({json.dumps(SECOND)});
        await answer("/second");
        seen.zoomed = zoom();
        """)

    assert seen["zoomed"]["shown"] == "/first"
    assert seen["zoomed"]["described"] == f"Driveway, {seen['times']['first']}"
    assert seen["zoomed"]["zoomed"] == "/first"
    assert seen["zoomed"]["caption"] == seen["times"]["first"]


def test_once_it_arrives_the_open_full_screen_view_moves_to_it():
    seen = _run(f"""
        card._show({json.dumps(SECOND)});
        await answer("/second");
        zoom();
        images.at(-1).onload();
        seen.after = look();
        """)

    assert seen["after"] == {
        "shown": "/second",
        "described": f"Driveway, {seen['times']['second']}",
        "hidden": False,
        "zoomed": "/second",
        "caption": seen["times"]["second"],
        "open": True,
    }


def test_one_picked_and_then_another_only_the_last_arrives():
    """The neighbour: a picture that finishes after a newer pick is dropped."""
    seen = _run(f"""
        card._show({json.dumps(SECOND)});
        await answer("/second");
        const second = images.at(-1);
        card._show({json.dumps(THIRD)});
        await answer("/third");
        const third = images.at(-1);
        third.onload();
        second.onload();
        seen.after = look();
        """)

    assert seen["after"]["shown"] == "/third"
    assert seen["after"]["described"] == f"Driveway, {seen['times']['third']}"


def test_a_picture_that_will_not_load_is_reported_and_hidden():
    seen = _run(f"""
        card._show({json.dumps(SECOND)});
        await answer("/second");
        images.at(-1).onerror();
        seen.after = look();
        seen.said = card._el.when.textContent;
        """)

    assert seen["after"]["hidden"] is True
    assert seen["said"] == (
        f"The snapshot from {seen['times']['second']} isn't available."
        " It may have been deleted."
    )


# Picked, left and picked again while the first request is still out. The file
# name is the same, so only the request can tell them apart (the second review
# of #1284).


def test_a_late_failure_of_an_earlier_request_for_it_does_not_hide_it():
    """rroller's case: A, B, A, and the first A's picture fails last."""
    seen = _run(f"""
        card._show({json.dumps(SECOND)});
        await answer("/second");
        const earlier = images.at(-1);
        card._show({json.dumps(THIRD)});
        card._show({json.dumps(SECOND)});
        await answerAt(1, "/second");
        images.at(-1).onload();
        earlier.onerror();
        seen.after = look();
        seen.said = card._el.when.textContent;
        """)

    assert seen["after"]["shown"] == "/second"
    assert seen["after"]["hidden"] is False
    assert seen["said"] == f"Seen {seen['times']['second']}"


def test_a_late_refusal_of_an_earlier_request_for_it_does_not_hide_it():
    """The same, in the other window: Home Assistant refuses the first one
    late, while the second has already arrived."""
    seen = _run(f"""
        card._show({json.dumps(SECOND)});
        card._show({json.dumps(THIRD)});
        card._show({json.dumps(SECOND)});
        await answerAt(2, "/second");
        images.at(-1).onload();
        await refuseAt(0);
        seen.after = look();
        seen.said = card._el.when.textContent;
        """)

    assert seen["after"]["shown"] == "/second"
    assert seen["after"]["hidden"] is False
    assert seen["said"] == f"Seen {seen['times']['second']}"


def test_the_one_picked_in_between_does_not_arrive_late_either():
    """The neighbour: A, B, A, and B's answer comes after A is on screen."""
    seen = _run(f"""
        card._show({json.dumps(SECOND)});
        card._show({json.dumps(THIRD)});
        card._show({json.dumps(SECOND)});
        await answerAt(2, "/second");
        images.at(-1).onload();
        await answerAt(1, "/third");
        seen.waiting = images.length;
        seen.after = look();
        """)

    assert seen["after"]["shown"] == "/second"
    # Nothing was even fetched for it: the first picture and the last A.
    assert seen["waiting"] == 2
