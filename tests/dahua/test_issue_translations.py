"""A mistyped translation key ships a card with raw keys on screen.

None of the behavioural tests can see that, because creating an issue does not
resolve its text. These are plain file assertions.
"""

import ast
import json
import re
from pathlib import Path

import pytest

TRANSLATIONS = (
    Path(__file__).resolve().parents[2] / "custom_components" / "dahua" / "translations"
)
EN = json.loads((TRANSLATIONS / "en.json").read_text(encoding="utf-8"))

# What the code actually passes to async_create_issue / async_show_form.
ISSUE_PLACEHOLDERS = {
    "device_unreachable": {"address", "entries", "minutes", "port"},
    "http_dead_https_available": {"address", "entries", "minutes", "port"},
    # Only the title's, for a fixable issue. Its flow fills its own form from
    # the issue's `data`, and a name listed here but not supplied there renders
    # literally as {removed} on screen.
    "siblings_remain": {"address", "count"},
    "removal_broke_things": {"removed", "dependents", "names"},
    "channel_not_added": {"address", "channel", "reason"},
    "duplicate_address": {"address", "port", "existing"},
    "webrtc_cannot_play": {"address", "channels", "count"},
    "motion_not_pushed": {"address", "channels"},
    # Title only, as siblings_remain above: the flow fills its own form, and it
    # recomputes the list rather than reading it out of the issue's data.
    "leftover_rows": {"name", "count"},
    # Title only again. Its flow recomputes what it would remove when the
    # button is pressed, so the count on the form is not the count here.
    "serial_conflict": {"name"},
    # All three, unlike every fixable issue above: this one has no flow to
    # fill a form, so its own description is the whole of what is on screen
    # and each name has to be supplied where the issue is raised.
    "serial_conflict_manual": {"name", "serial", "reason"},
}
FIX_FLOW_PLACEHOLDERS = {"address", "entries", "port"}

PACKAGE = TRANSLATIONS.parent


def _form_placeholders(class_name: str) -> set:
    """The keys a repair flow's own `async_show_form` supplies.

    Read from `repairs.py` rather than listed here. This was a hand-written set
    and it went stale the moment the form gained a placeholder: the string and
    the code agreed, and the test disagreed with both. A literal list of what
    another file does is a second source of truth, and the whole point of this
    file is that there should be one.
    """
    tree = ast.parse((PACKAGE / "repairs.py").read_text(encoding="utf-8"))
    flow = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == class_name
    )
    for node in ast.walk(flow):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg != "description_placeholders":
                continue
            return {
                key.value
                for key in keyword.value.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            }
    raise AssertionError(
        "%s no longer passes description_placeholders to async_show_form. If the "
        "form moved, point this at the new place: without it every placeholder "
        "check below passes vacuously." % class_name
    )


SIBLINGS_FLOW_PLACEHOLDERS = _form_placeholders("RemoveSiblingsRepairFlow")
LEFTOVER_FLOW_PLACEHOLDERS = _form_placeholders("RemoveLeftoverRowsRepairFlow")
CONFLICT_FLOW_PLACEHOLDERS = _form_placeholders("ClearSerialConflictRepairFlow")


def _placeholders(text: str) -> set:
    return set(re.findall(r"\{(\w+)\}", text))


def _validate_issue_translations(translated, english, locale: str) -> None:
    """Validate translated issue keys and placeholders; missing text uses English."""
    if translated is None:
        return

    assert isinstance(translated, dict), f"{locale}: issues must be an object"
    assert isinstance(english, dict)

    for key, value in translated.items():
        assert key in english, f"{locale}: unknown issue key {key!r}"
        english_value = english[key]
        if isinstance(value, dict):
            assert isinstance(
                english_value, dict
            ), f"{locale}.{key}: expected a translated string"
            _validate_issue_translations(value, english_value, f"{locale}.{key}")
            continue

        assert isinstance(value, str), f"{locale}.{key}: expected a string"
        assert isinstance(english_value, str), f"{locale}.{key}: expected English text"
        assert _placeholders(value) == _placeholders(
            english_value
        ), f"{locale}.{key}: placeholders differ from English"


# An issue key is one handed to `async_create_issue`. Read from the call rather
# than matched in the text: this was a regex with a lookbehind to keep an entity's
# `_attr_translation_key` out, which worked until `HomeAssistantError` learnt
# translation keys and four exception messages were reported as issues the code
# raises with no strings for them. A pattern cannot tell those apart. The callee
# can.
ISSUE_RAISER = "async_create_issue"


def issue_keys_in(source: str) -> set:
    """Literal translation keys passed to async_create_issue in one module."""
    keys = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != ISSUE_RAISER:
            continue
        for keyword in node.keywords:
            if keyword.arg == "translation_key" and isinstance(
                keyword.value, ast.Constant
            ):
                keys.add(keyword.value.value)
    return keys


def test_the_map_above_covers_every_issue_the_code_raises():
    """ISSUE_PLACEHOLDERS is hand written, and everything else in this file is
    parametrized over it, so an issue missing from it is not checked at all.

    That is a silent gap rather than a failure, which is the worst kind: adding
    channel_not_added left it untested here and every test in this file still passed.
    Deriving the set from the source makes the drift impossible instead.
    """
    # Every module, not the three that happened to raise an issue when this was
    # written. Two of them moved to host.py and this reported them as being in the
    # map but not the code, which is exactly backwards.
    from .integration_source import modules

    raised = set()
    for text in modules().values():
        raised |= issue_keys_in(text)

    assert raised == set(
        ISSUE_PLACEHOLDERS
    ), "in the code but not the map: %s; in the map but not the code: %s" % (
        sorted(raised - set(ISSUE_PLACEHOLDERS)),
        sorted(set(ISSUE_PLACEHOLDERS) - raised),
    )


def test_only_a_created_issue_counts_as_an_issue():
    """Three unrelated things pass `translation_key=` and they read identically.

    An entity is handed the key the platform chose, a HomeAssistantError names a
    message, and only `async_create_issue` raises a repair. The regex this replaced
    could not tell them apart, and the day HomeAssistantError learnt translation
    keys it reported four exception messages as issues with no strings. So the
    control is all three kinds at once.
    """
    sample = (
        'ir.async_create_issue(hass, DOMAIN, key, translation_key="device_unreachable")\n'
        "raise HomeAssistantError(translation_domain=DOMAIN,\n"
        '                         translation_key="cancel_call_refused")\n'
        'DahuaSirenBinarySwitch(c, e, translation_key="siren")\n'
        '_attr_translation_key = "firmware_version"\n'
    )

    assert issue_keys_in(sample) == {"device_unreachable"}
    # And the sample really does carry the other three kinds, or this proves
    # nothing. Named rather than counted: the first version of this line asserted
    # a count I worked out by hand, and got it wrong.
    for confusable in ("cancel_call_refused", "siren", "firmware_version"):
        assert confusable in sample
        assert confusable not in issue_keys_in(sample)


@pytest.mark.parametrize("key", sorted(ISSUE_PLACEHOLDERS))
def test_every_issue_the_code_raises_has_a_title(key):
    assert EN["issues"][key]["title"].strip()


def test_a_fixable_issue_has_a_fix_flow_and_no_description():
    """hassfest treats description and fix_flow as mutually exclusive.

    An issue is either something you read (title + description) or something
    you act on (title + fix_flow). Supplying both fails validation with
    "two or more values in the same group of exclusion 'fixable'", so the
    explanation has to live in the fix flow's own step.
    """
    issue = EN["issues"]["http_dead_https_available"]
    assert "fix_flow" in issue
    assert "description" not in issue

    step = issue["fix_flow"]["step"]["confirm"]
    assert {"title", "description"} <= set(step)
    assert step["description"].strip()


def test_an_unfixable_issue_has_a_description_and_no_fix_flow():
    # This was device_unreachable until that card gained its "check now"
    # button. motion_not_pushed is raised is_fixable=False.
    issue = EN["issues"]["motion_not_pushed"]
    assert issue["description"].strip()
    assert "fix_flow" not in issue


CHECK_AGAIN_FLOW_PLACEHOLDERS = _form_placeholders("CheckAgainRepairFlow")


def test_the_unreachable_card_moved_its_text_into_its_flow():
    """The card's explanation has to be somewhere once it has a button, and
    hassfest refuses it on the card itself next to a fix_flow."""
    issue = EN["issues"]["device_unreachable"]
    assert "fix_flow" in issue and "description" not in issue

    flow = issue["fix_flow"]
    assert flow["step"]["confirm"]["description"].strip()
    assert flow["error"]["still_unreachable"].strip()
    assert "not_configured" in flow["abort"]


def test_the_check_again_placeholders_were_really_read_from_the_code():
    # minutes is the one this form supplies that the HTTPS form does not, so
    # it is what shows the right form was found rather than its abort.
    assert {"address", "entries", "minutes"} <= CHECK_AGAIN_FLOW_PLACEHOLDERS


def test_the_check_again_flow_only_uses_its_own_placeholders():
    step = EN["issues"]["device_unreachable"]["fix_flow"]["step"]["confirm"]
    used = _placeholders(step["title"]) | _placeholders(step["description"])
    assert (
        used <= CHECK_AGAIN_FLOW_PLACEHOLDERS
    ), f"unsupplied: {used - CHECK_AGAIN_FLOW_PLACEHOLDERS}"


def test_the_fix_flow_can_abort():
    abort = EN["issues"]["http_dead_https_available"]["fix_flow"]["abort"]
    assert "not_configured" in abort


@pytest.mark.parametrize("key", sorted(ISSUE_PLACEHOLDERS))
def test_no_text_uses_a_placeholder_the_code_does_not_supply(key):
    """An unsupplied placeholder renders literally as {whatever}."""
    issue = EN["issues"][key]
    used = _placeholders(issue["title"]) | _placeholders(issue.get("description", ""))
    assert (
        used <= ISSUE_PLACEHOLDERS[key]
    ), f"unsupplied: {used - ISSUE_PLACEHOLDERS[key]}"


def test_the_placeholders_were_really_read_from_the_code():
    """A derivation that quietly returned nothing would make the next test pass
    whatever the string said."""
    assert {"address", "count", "titles", "removed"} <= SIBLINGS_FLOW_PLACEHOLDERS


def test_the_siblings_flow_only_uses_its_own_placeholders():
    """The one that caught a real bug: the confirm text named {removed}, which
    async_show_form did not supply, so it would have rendered literally."""
    step = EN["issues"]["siblings_remain"]["fix_flow"]["step"]["confirm"]
    used = _placeholders(step["title"]) | _placeholders(step["description"])
    assert (
        used <= SIBLINGS_FLOW_PLACEHOLDERS
    ), f"unsupplied: {used - SIBLINGS_FLOW_PLACEHOLDERS}"


def test_the_leftover_placeholders_were_really_read_from_the_code():
    assert {"name", "count", "entities"} <= LEFTOVER_FLOW_PLACEHOLDERS


def test_the_leftover_flow_only_uses_its_own_placeholders():
    """Same trap as the siblings flow, and it matters more here: this card
    names the entities it is about to delete, so a placeholder that renders
    literally would ask somebody to confirm a list they cannot see."""
    step = EN["issues"]["leftover_rows"]["fix_flow"]["step"]["confirm"]
    used = _placeholders(step["title"]) | _placeholders(step["description"])
    assert (
        used <= LEFTOVER_FLOW_PLACEHOLDERS
    ), f"unsupplied: {used - LEFTOVER_FLOW_PLACEHOLDERS}"


def test_the_leftover_card_lists_what_it_will_remove():
    """Not decoration. The one irreversible action a repair card can take is
    deleting registry rows, and the #827 merge card did exactly that while
    describing something else. The entity list has to be on the screen."""
    step = EN["issues"]["leftover_rows"]["fix_flow"]["step"]["confirm"]

    assert "{entities}" in step["description"]
    assert "cannot be undone" in step["description"]


def test_the_siblings_issue_is_fixable_and_the_notice_is_not():
    """hassfest treats description and fix_flow as mutually exclusive, so an
    issue is either read or acted on -- never both."""
    offer = EN["issues"]["siblings_remain"]
    assert "fix_flow" in offer and "description" not in offer
    assert "not_configured" in offer["fix_flow"]["abort"]

    notice = EN["issues"]["removal_broke_things"]
    assert notice["description"].strip() and "fix_flow" not in notice


def test_the_removal_offer_says_it_cannot_be_undone():
    """It deletes config entries, which is the one irreversible thing any of
    these flows do."""
    text = EN["issues"]["siblings_remain"]["fix_flow"]["step"]["confirm"]["description"]
    assert "cannot be undone" in text.lower()


def test_the_fix_flow_only_uses_its_own_placeholders():
    """Step text is filled from async_show_form, not from the issue's set."""
    step = EN["issues"]["http_dead_https_available"]["fix_flow"]["step"]["confirm"]
    used = _placeholders(step["title"]) | _placeholders(step["description"])
    assert used <= FIX_FLOW_PLACEHOLDERS, f"unsupplied: {used - FIX_FLOW_PLACEHOLDERS}"


def test_adding_issues_did_not_disturb_config_or_options():
    assert "config" in EN and "options" in EN
    assert "scan_interval" in EN["options"]["step"]["user"]["data"]
    assert "reconfigure" in EN["config"]["step"]


@pytest.mark.parametrize(
    "path",
    sorted(path for path in TRANSLATIONS.glob("*.json") if path.name != "en.json"),
    ids=lambda path: path.stem,
)
def test_localized_issues_match_english_or_use_fallback(path):
    """Any locale may translate any subset of issues; omitted text falls back."""
    locale = json.loads(path.read_text(encoding="utf-8"))
    _validate_issue_translations(locale.get("issues"), EN["issues"], path.stem)


def test_translated_issues_with_matching_placeholders_pass():
    english = {
        "sample": {
            "title": "Device {device}",
            "description": "Problem: {reason}",
        }
    }
    translated = {
        "sample": {
            "title": "Dispositivo {device}",
            "description": "Problema: {reason}",
        }
    }

    _validate_issue_translations(translated, english, "synthetic")


def test_missing_issue_is_allowed_for_english_fallback():
    english = {
        "translated": {"title": "English title {device}"},
        "omitted": {"title": "English fallback title"},
    }
    translated = {"translated": {"title": "Título traducido {device}"}}

    _validate_issue_translations(translated, english, "synthetic")
    assert "omitted" not in translated
    assert english["omitted"]["title"] == "English fallback title"


def test_unknown_issue_key_is_rejected():
    with pytest.raises(AssertionError, match="unknown issue key"):
        _validate_issue_translations(
            {"not_in_english": {"title": "Unknown"}},
            {"known": {"title": "Known"}},
            "synthetic",
        )


def test_placeholder_mismatch_is_rejected():
    with pytest.raises(AssertionError, match="placeholders differ from English"):
        _validate_issue_translations(
            {"sample": {"title": "Device {channel}"}},
            {"sample": {"title": "Device {device}"}},
            "synthetic",
        )


def test_missing_placeholder_is_rejected():
    with pytest.raises(AssertionError, match="placeholders differ from English"):
        _validate_issue_translations(
            {"sample": {"title": "Device"}},
            {"sample": {"title": "Device {device}"}},
            "synthetic",
        )


SERIAL_CONFLICT_FLOW_PLACEHOLDERS = _form_placeholders("ClearSerialConflictRepairFlow")


def test_the_serial_conflict_placeholders_were_really_read_from_the_code():
    assert {"name", "serial", "count", "removals", "kept"} <= (
        SERIAL_CONFLICT_FLOW_PLACEHOLDERS
    )


def test_the_serial_conflict_flow_only_uses_its_own_placeholders():
    """The two flows above have had this guard since each shipped a literal
    {removed} on screen. This one never did, and it is the card with the
    widest blast radius: it deletes whole devices."""
    step = EN["issues"]["serial_conflict"]["fix_flow"]["step"]["confirm"]
    used = _placeholders(step["title"]) | _placeholders(step["description"])
    assert (
        used <= SERIAL_CONFLICT_FLOW_PLACEHOLDERS
    ), f"unsupplied: {used - SERIAL_CONFLICT_FLOW_PLACEHOLDERS}"


def test_the_serial_conflict_card_lists_what_it_will_remove():
    """Same claim as the leftover card's, and it has to hold for devices too.
    The count has always included blocked devices while the list was built
    from entity rows alone, so @pathia's device-only collision asked to
    remove one thing and printed none (#1143)."""
    step = EN["issues"]["serial_conflict"]["fix_flow"]["step"]["confirm"]
    assert "{removals}" in step["description"]
    assert "{kept}" in step["description"]


@pytest.mark.parametrize(
    "path", sorted(p.name for p in TRANSLATIONS.glob("*.json")), ids=lambda n: n
)
def test_no_string_contains_an_escaped_newline(path):
    """A doubled escape renders as the two characters \n on screen instead of
    a paragraph break. json.loads cannot see it, black cannot see it, and
    hassfest cannot see it: the file is valid JSON either way. A scripted
    edit of en.json put ten of them into the serial conflict card, which is
    the one that asks to delete things.
    """
    strings = json.loads((TRANSLATIONS / path).read_text(encoding="utf-8"))
    bad = []

    def walk(node, where):
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, where + "." + key)
        elif isinstance(node, str) and chr(92) + "n" in node:
            bad.append((where, node.count(chr(92) + "n")))

    walk(strings, "")
    assert not bad, bad
