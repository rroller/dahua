"""A doorbell speaking a dialect we do not read should say so.

Only states 1 and 2 count as ringing, and the comment beside that set has
always conceded the values vary by model. Everything else was treated as "not
ringing" **silently**: a doorbell reporting its ring as some other number
produced no button press, no error, and nothing in the log explaining it.

That is the missing piece in a long row of issues, all of the shape "my button
press does not work" with no way to tell whether the device is quiet or is
speaking a dialect we do not read: #175, #250, #329, #358, #417, #556, #564,
#593, #690. Every one needed this number, and the only way to get it was to
turn on debug logging and read raw events.

What must not change: the state is still treated as not-ringing. This adds
visibility, not new behaviour, because inventing a ring from a state nobody has
identified would raise false presses on every device that reports it.
"""

from types import SimpleNamespace

import pytest

from custom_components.dahua import (
    DOORBELL_RINGING_STATES,
    DOORBELL_KNOWN_QUIET_STATES,
    DOORBELL_MODEL_QUIET_STATES,
    DOORBELL_STATE_EVENTS,
    DahuaDataUpdateCoordinator,
)


def _coordinator():
    c = object.__new__(DahuaDataUpdateCoordinator)
    c._unknown_doorbell_states = set()
    c.get_device_name = lambda: "Front Door"
    return c


def _complaints(caplog):
    return [r for r in caplog.records if "does not recognise" in r.getMessage()]


# --- the gap ----------------------------------------------------------------


def test_an_unknown_state_is_reported(caplog):
    c = _coordinator()

    c._note_unknown_doorbell_state(3, "3")

    said = _complaints(caplog)
    assert len(said) == 1
    assert "3" in said[0].getMessage()
    assert "Front Door" in said[0].getMessage()


def test_the_message_says_where_to_report_it(caplog):
    c = _coordinator()

    c._note_unknown_doorbell_state(12, "12")

    assert "github.com/rroller/dahua/issues" in _complaints(caplog)[0].getMessage()


def test_a_state_that_is_not_a_number_is_still_reported(caplog):
    """Whatever the device sent is worth seeing, even if it is not an integer."""
    c = _coordinator()

    c._note_unknown_doorbell_state(None, "Ringing")

    assert "Ringing" in _complaints(caplog)[0].getMessage()


# --- not once per ring ------------------------------------------------------


def test_the_same_state_is_reported_only_once(caplog):
    """A doorbell reports its state on every call; a warning per ring would be
    worse than the bug."""
    c = _coordinator()

    for _ in range(5):
        c._note_unknown_doorbell_state(3, "3")

    assert len(_complaints(caplog)) == 1


def test_a_different_state_is_reported_separately(caplog):
    c = _coordinator()

    c._note_unknown_doorbell_state(3, "3")
    c._note_unknown_doorbell_state(12, "12")

    assert len(_complaints(caplog)) == 2


# --- what must stay quiet ---------------------------------------------------


def test_idle_is_not_worth_reporting(caplog):
    """0 is how a call normally ends. Complaining about it would fire on
    every doorbell in existence, every time."""
    c = _coordinator()

    c._note_unknown_doorbell_state(0, "0")

    assert _complaints(caplog) == []


@pytest.mark.parametrize("state", sorted(DOORBELL_STATE_EVENTS))
def test_the_unlock_states_are_handled_elsewhere(state, caplog):
    """8 and 9 are the unlock results and are dispatched as their own events,
    so they are neither a ring nor unknown."""
    c = _coordinator()

    c._note_unknown_doorbell_state(state, str(state))

    assert _complaints(caplog) == []


def test_the_state_sets_do_not_overlap():
    """The invariant this rests on.

    A state cannot be both a ring and an unlock result, and 0 cannot be either,
    or the guard above would swallow something real.
    """
    assert not (DOORBELL_RINGING_STATES & set(DOORBELL_STATE_EVENTS))
    assert 0 not in DOORBELL_RINGING_STATES
    assert 0 not in DOORBELL_STATE_EVENTS


# --- a state we can already name is not an unknown state ---------------------
#
# #872: a VTO2311R-WP reported 5 and the warning asked the reporter to tell us about it,
# although the comment beside that code already documents 5 as "answered from the VTH".
# Only 8, 9 and 0 were skipped, so every other documented value warned as though nobody
# had ever seen it.
#
# The sequence in that report settles what 5 is. It arrives after HungupPhone, Hangup and
# IgnoreInvite, immediately before idle, on a press that had already raised the sensor
# from States 1 and 2. It is the call ending, not a ring anybody missed.


@pytest.mark.parametrize("state", sorted(DOORBELL_KNOWN_QUIET_STATES))
def test_a_documented_non_ringing_state_is_not_worth_reporting(state, caplog):
    """The warning exists to surface a doorbell whose ring we cannot read. Asking about a
    number we can name spends the reporter's time and teaches them to ignore it."""
    c = _coordinator()

    c._note_unknown_doorbell_state(state, str(state))

    assert _complaints(caplog) == [], (
        "asked about state %d, which is documented" % state
    )


def test_a_state_nobody_has_identified_is_still_reported(caplog):
    """The half that must not be lost. 3 and 12 are not in any documented set, so a
    doorbell reporting its ring as one of those is exactly the case this is for."""
    for state in (3, 12):
        c = _coordinator()
        c._note_unknown_doorbell_state(state, str(state))
        assert _complaints(caplog), "went quiet about state %d" % state
        caplog.clear()


def test_the_quiet_states_raise_no_event_of_their_own():
    """They are reasons not to complain, not events. Folding them into
    DOORBELL_STATE_EVENTS would have each of them raise something on the bus."""
    assert not (DOORBELL_KNOWN_QUIET_STATES & set(DOORBELL_STATE_EVENTS))


def test_no_quiet_state_is_also_a_ring():
    """If one were, it would be silently swallowed by the guard instead of raising the
    button press, which is the bug this whole file exists to prevent."""
    assert not (DOORBELL_KNOWN_QUIET_STATES & DOORBELL_RINGING_STATES)


def test_the_state_five_from_872_is_covered():
    """Named explicitly, so the issue this came from stays findable from the test."""
    assert 5 in DOORBELL_KNOWN_QUIET_STATES


def test_the_message_still_lists_what_is_known(caplog):
    """The text names the states it knows, so adding some without saying so would make it
    wrong in a way nobody would notice."""
    c = _coordinator()

    c._note_unknown_doorbell_state(3, "3")

    message = _complaints(caplog)[0].getMessage()
    for state in sorted(DOORBELL_KNOWN_QUIET_STATES):
        assert str(state) in message, "the message does not mention %d" % state


# --- #1305: 15 on reconnect, on the AD110 only ---------------------------------
#
# An AD110 on 1.000.00AC006.0.R sends BackKeyLight State 15 each time the
# integration reconnects to it, with nobody at the button, and the warning asked
# its owner to report it. They did, and said it was not a ring.
#
# That is what one model does. Another model sending 15 is still a number nobody
# has identified, and the warning is the only way a doorbell that rings with it
# would be noticed, so these go through the event handler the way an event
# really arrives, and other models, codes and numbers must still warn.


def _doorbell(model):
    c = object.__new__(DahuaDataUpdateCoordinator)
    c.model = model
    c._channel = 0
    c._address = "10.0.0.5"
    c._dahua_event_listeners = {}
    c._dahua_event_timestamp = {}
    c._unknown_doorbell_states = set()
    c.hass = SimpleNamespace(
        bus=SimpleNamespace(fire=lambda *a, **k: None),
        async_create_task=lambda coro: coro.close(),
    )
    c.get_device_name = lambda: "Doorbell New"
    c._handle_anpr_plate = lambda event: None
    c.get_ivs_rules = lambda: []
    press = c.get_event_key("DoorbellPressed")
    c.add_dahua_event_listener("DoorbellPressed", lambda: None)
    return c, press


def _over_dhip(code, state, device_type=None):
    """As the doorbell listener hands it over: vto.py copies `deviceType` onto
    every message, which is how #1305's event carried `deviceType: AD110`."""
    event = {"Code": code, "Action": "Pulse", "Index": -1, "Data": {"State": state}}
    if device_type is not None:
        event["deviceType"] = device_type
    return event


def test_the_ad110_reconnect_from_1305_is_quiet(caplog):
    """The reported event, as it arrived."""
    c, press = _doorbell("AD110")

    c.on_receive_vto_event(_over_dhip("BackKeyLight", 15, "AD110"))

    assert _complaints(caplog) == []
    assert c._dahua_event_timestamp[press] == 0, "15 must not ring"


def test_the_ad110_is_known_from_the_event_alone(caplog):
    """The report shows the event's deviceType, not what the device answered at
    setup, so the event naming the model is enough."""
    c, _ = _doorbell(None)

    c.on_receive_vto_event(_over_dhip("BackKeyLight", 15, "AD110"))

    assert _complaints(caplog) == []


def test_the_ad110_is_known_from_setup_alone(caplog):
    """The CGI stream carries no deviceType, so the model read at setup is
    enough on that path."""
    c, press = _doorbell("AD110")

    c._dispatch_event(
        {"Code": "BackKeyLight", "action": "Pulse", "data": {"State": 15}}, "Pulse"
    )

    assert _complaints(caplog) == []
    assert c._dahua_event_timestamp[press] == 0


@pytest.mark.parametrize("model", ["VTO2311R-WP", "VTO2000A", "AD410", "AD110X"])
def test_another_model_sending_15_still_warns(model, caplog):
    """rroller's case on #1306: a VTO2311R-WP sending the same value must
    still be told about. AD410 and AD110X because the match is the whole name,
    not a prefix."""
    c, press = _doorbell(model)

    c.on_receive_vto_event(_over_dhip("BackKeyLight", 15, model))

    said = _complaints(caplog)
    assert len(said) == 1
    assert "state 15," in said[0].getMessage()
    assert c._dahua_event_timestamp[press] == 0


def test_another_model_on_the_cgi_stream_still_warns(caplog):
    c, _ = _doorbell("VTO2311R-WP")

    c._dispatch_event(
        {"Code": "BackKeyLight", "action": "Pulse", "data": {"State": 15}}, "Pulse"
    )

    assert len(_complaints(caplog)) == 1


def test_15_on_another_call_code_still_warns_on_the_ad110(caplog):
    """The report is BackKeyLight. PhoneCallDetect is a different code that
    is also judged on its State, and nothing says 15 means the same there."""
    c, _ = _doorbell("AD110")

    c.on_receive_vto_event(_over_dhip("PhoneCallDetect", 15, "AD110"))

    assert len(_complaints(caplog)) == 1


@pytest.mark.parametrize("state", [13, 14, 16])
def test_the_ad110s_other_unknown_states_still_warn(state, caplog):
    """Only the number that was reported goes quiet, not a range around it."""
    c, _ = _doorbell("AD110")

    c.on_receive_vto_event(_over_dhip("BackKeyLight", state, "AD110"))

    said = _complaints(caplog)
    assert len(said) == 1
    assert "state %d," % state in said[0].getMessage()


ODD_DEVICE_TYPES = [["AD110"], {"type": "AD110"}, 110, b"AD110"]


@pytest.mark.parametrize("device_type", ODD_DEVICE_TYPES)
def test_a_device_type_that_is_not_text_still_warns(device_type, caplog):
    """rroller's second review of #1306: vto.py copies whatever the type answer
    held into `deviceType`, so a list or dict arrives there. It names no model:
    the handler must finish and the unknown state must still be reported."""
    c, press = _doorbell(None)

    c.on_receive_vto_event(_over_dhip("BackKeyLight", 15, device_type))

    said = _complaints(caplog)
    assert len(said) == 1
    assert "state 15," in said[0].getMessage()
    assert c._dahua_event_timestamp[press] == 0


@pytest.mark.parametrize("device_type", ODD_DEVICE_TYPES)
def test_an_ad110_with_an_odd_device_type_is_still_known_from_setup(
    device_type, caplog
):
    """The odd value is passed over, not taken as a reason to give up: the
    model read at setup still decides."""
    c, _ = _doorbell("AD110")

    c.on_receive_vto_event(_over_dhip("BackKeyLight", 15, device_type))

    assert _complaints(caplog) == []


@pytest.mark.parametrize("model", [["AD110"], {"type": "AD110"}, 110])
def test_a_setup_model_that_is_not_text_leaves_the_event_to_decide(model, caplog):
    c, _ = _doorbell(model)

    c.on_receive_vto_event(_over_dhip("BackKeyLight", 15, "AD110"))

    assert _complaints(caplog) == []


def test_15_is_not_known_for_every_model():
    """The shape of the fix: 15 lives in the AD110's row, never in the shared
    set, and is neither a ring nor an unlock."""
    assert 15 not in DOORBELL_KNOWN_QUIET_STATES
    assert DOORBELL_MODEL_QUIET_STATES == {("BackKeyLight", "AD110"): {15}}
    assert 15 not in DOORBELL_RINGING_STATES
    assert 15 not in DOORBELL_STATE_EVENTS
