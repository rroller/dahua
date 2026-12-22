"""One switch on a recorder for every channel's title overlay.

Each channel has had a Channel Title Overlay switch of its own for some time.
A recorder with sixteen cameras has sixteen, and hiding the title everywhere
took sixteen presses or an automation that lists them. This is the one switch
for all of them, on the recorder's own device page.

What it must get right, and what each test below is for:

* **Only a recorder gets one.** A camera is a single channel, and a second
  switch beside its own would be two names for one setting.
* **It writes the field the per-channel switch writes**, to the channels that
  have that switch and to no others. A channel with no overlay has nothing to
  write to, and the device would answer `OK` to it anyway.
* **A channel that refuses does not stop the rest**, and the refusal is
  reported by the number the device prints for that channel.
* **Off means no channel is showing its title.** A channel the poll has no
  value for is left out rather than counted as hidden.
* **Its id is the box's**, so it does not change with the channel carrying it.

Reintroduced one at a time against the real source:

| reintroduced | caught by |
| --- | --- |
| a camera given the switch as well | `a_camera_gets_none` |
| the reporter not being the lowest channel | `the_lowest_channel_with_a_title_carries_it` |
| the timestamp field written instead | `turning_it_off_hides_the_title_on_every_channel`, `the_url_names_the_channel_title_of_each_channel` |
| a channel without the overlay written too | `a_channel_without_the_overlay_is_not_written` |
| the loop stopping at the first refusal | `a_refusal_does_not_stop_the_other_channels` |
| the refusal named by index rather than number | `a_refusal_does_not_stop_the_other_channels` |
| `all` in place of `any` | `it_is_on_while_any_channel_shows_its_title` |
| a channel with no value counted as an answer | `it_is_unavailable_until_some_channel_has_a_value` |
| the id taken from the carrying channel | `the_id_is_the_boxes` |
| no listener on the other channels | `it_follows_every_channel_not_only_its_own` |
| only the channels with a title at setup followed | `it_follows_every_channel_not_only_its_own`, `a_title_found_after_the_switch_was_added_is_shown_at_once` |
| filed under the carrying channel | `it_is_filed_on_the_recorder` |
| the channels not asked to poll again | `every_channel_is_asked_to_poll_again_even_after_a_refusal` |
| the refusals swallowed | `a_refusal_does_not_stop_the_other_channels` |
| the late answer not looked for | `a_title_that_answers_late_creates_the_switch` |

One that is not in the table, on purpose. Building a switch from every channel
instead of from the one reporter still adds a single entity, because they all
share the box's id and `async_add_and_keep_watching` adds an id once. So
`one_switch_for_the_whole_recorder` states the outcome and is not evidence for
the reporter; `the_lowest_channel_with_a_title_carries_it` is.
"""

from types import SimpleNamespace

import pytest
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua import switch as switch_module
from custom_components.dahua.client import DahuaClient
from custom_components.dahua.switch import DahuaAllChannelTitlesOverlaySwitch

SERIAL = "CC0000000000D2"
TITLE = "ChannelTitle.EncodeBlend"
TIMESTAMP = "TimeTitle.EncodeBlend"


class _Channel:
    """One channel of a recorder: what this switch asks, and what setup asks.

    Everything below the first block is `switch.py` deciding what else to
    create, answered "no" so that only the overlay switches are in play. It is
    written out rather than inherited from another file's double, because
    `test_setup_doubles_answer_every_capability` judges a double by what its
    own file says it answers.
    """

    subentry_id = None

    def __init__(self, channel, title=True, recorder=True, shown=True, refuses=False):
        self._channel = channel
        self.data = {}
        self._title = title
        self._recorder = recorder
        self.shown = shown
        self._refuses = refuses
        self.writes = []
        self.refresh_requests = 0
        self.listeners = []
        self.last_update_success = True

    def uses_separate_host_device(self):
        return self._recorder

    def supports_video_widget_overlay(self, field):
        # The timestamp is there on every channel, so a switch that asked
        # about the wrong field would still find channels to write to.
        return field == TIMESTAMP or (field == TITLE and self._title)

    def is_video_widget_overlay_on(self, field):
        return self.shown if field == TITLE else True

    def get_channel(self):
        return self._channel

    def get_channel_number(self):
        return self._channel + 1

    def get_device_serial_number(self):
        return SERIAL

    # Stated here as well as inherited: the base entity reads both, and
    # `test_a_double_provides_what_the_base_classes_read` judges a double by
    # what its own file says it answers.
    def get_serial_number(self):
        return "%s_%d" % (SERIAL, self._channel)

    def get_address(self):
        return "192.168.1.110"

    async def async_set_video_widget_overlay(self, field, enabled):
        if self._refuses:
            raise Exception("Could not set video overlay visibility")
        self.writes.append((field, enabled))

    async def async_request_refresh(self):
        self.refresh_requests += 1

    def async_add_listener(self, callback, context=None):
        self.listeners.append(callback)
        return lambda: self.listeners.remove(callback)

    # --- everything else setup asks, none of which this recorder has ---------

    def supports_audio_control(self, key):
        return False

    def supports_audio_input_volume(self):
        return False

    def supports_audio_output_volume(self):
        return False

    def supports_audio_in_denoise(self):
        return False

    def audio_control_owner(self, key):
        return None

    def supports_cloud_connection(self):
        return False

    def is_indoor_monitor_without_video(self):
        return False

    def creates_siren_entity(self):
        return False

    def uses_recorder_deterrence(self):
        return False

    def supports_smart_motion_detection(self):
        return False

    def supports_smart_motion_detection_amcrest(self):
        return False

    def supports_privacy_mode(self):
        return False

    def supports_alarm_output(self):
        return False

    def supports_disarming_linkage(self):
        return False

    def supports_intelli_tour(self):
        return False

    def supports_event_notifications(self):
        return False

    def supports_vth_phone_setting(self, field):
        return False

    def supports_video_image_control(self, field):
        return False

    def get_ivs_rules(self):
        return []


def _entry(coordinators):
    return type(
        "E",
        (),
        {
            "entry_id": "entry-1",
            "title": "Recorder",
            "runtime_data": {c.get_channel(): c for c in coordinators},
            "async_on_unload": staticmethod(lambda unsub: None),
        },
    )()


def _switch(coordinators, carried_by=None):
    """The entity, built without Home Assistant's own constructor."""
    switch = object.__new__(DahuaAllChannelTitlesOverlaySwitch)
    switch._coordinator = carried_by or coordinators[0]
    switch.coordinator = switch._coordinator
    switch.config_entry = _entry(coordinators)
    return switch


def _recording_add(added):
    def add(entities, update_before_add=False, *, config_subentry_id=None):
        added.extend((entity, config_subentry_id) for entity in entities)

    return add


def _all_titles(added):
    return [
        (entity, where)
        for entity, where in added
        if isinstance(entity, DahuaAllChannelTitlesOverlaySwitch)
    ]


# --- who gets one, and which channel carries it ------------------------------


def test_the_lowest_channel_with_a_title_carries_it():
    """Channel 0 has no overlay here, so it is not the lowest that counts."""
    channels = [_Channel(4), _Channel(0, title=False), _Channel(2), _Channel(9)]

    assert switch_module._all_titles_reporter(channels).get_channel() == 2


def test_a_camera_gets_none():
    """It has the overlay, and a switch for it already."""
    assert switch_module._all_titles_reporter([_Channel(0, recorder=False)]) is None


def test_a_recorder_with_no_title_overlay_gets_none():
    channels = [_Channel(0, title=False), _Channel(1, title=False)]

    assert switch_module._all_titles_reporter(channels) is None


async def test_one_switch_for_the_whole_recorder():
    added = []
    channels = [_Channel(channel) for channel in range(4)]

    await switch_module.async_setup_entry(
        SimpleNamespace(data={}), _entry(channels), _recording_add(added)
    )

    assert len(_all_titles(added)) == 1, "four channels, one switch for all of them"


async def test_it_is_filed_on_the_recorder():
    """`None` is the entry itself, which is where the recorder's device is.
    Channel 3 carries it here, and it is not filed under channel 3."""
    added = []
    channels = [_Channel(1, title=False), _Channel(3)]
    for channel in channels:
        channel.subentry_id = "subentry-%d" % channel.get_channel()

    await switch_module.async_setup_entry(
        SimpleNamespace(data={}), _entry(channels), _recording_add(added)
    )

    assert [where for _entity, where in _all_titles(added)] == [None]


async def test_a_camera_is_not_given_the_switch_at_setup():
    added = []

    await switch_module.async_setup_entry(
        SimpleNamespace(data={}),
        _entry([_Channel(0, recorder=False)]),
        _recording_add(added),
    )

    assert _all_titles(added) == []


async def test_a_title_that_answers_late_creates_the_switch(hass):
    """A recorder too busy to answer VideoWidget at setup gets the switch when
    a channel finally does, the way the per-channel switches arrive (#1057)."""
    from custom_components.dahua import late

    added = []
    channel = _Channel(0, title=False)
    entry = _entry([channel])
    await switch_module.async_setup_entry(hass, entry, _recording_add(added))
    assert _all_titles(added) == []

    channel._title = True
    late.async_notify_capability_discovered(
        hass, entry.entry_id, channel.get_serial_number()
    )
    await hass.async_block_till_done()

    assert len(_all_titles(added)) == 1


# --- what it is --------------------------------------------------------------


def test_the_id_is_the_boxes():
    """Channel 7 carries it, and the id says nothing about channel 7."""
    channels = [_Channel(7), _Channel(8)]

    switch = _switch(channels)

    assert switch.unique_id == SERIAL + "_channel_title_overlay_all"


def test_it_is_configuration_and_names_itself_through_the_translation_file():
    """Read from an instance: on the class these are Home Assistant's
    descriptors, which are truthy whatever the entity set."""
    switch = _switch([_Channel(0)])

    assert switch.entity_category is EntityCategory.CONFIG
    assert switch.translation_key == "channel_title_overlay_all"
    assert "_attr_name" not in vars(DahuaAllChannelTitlesOverlaySwitch)


# --- what it reads -----------------------------------------------------------


def test_it_is_on_while_any_channel_shows_its_title():
    channels = [_Channel(0, shown=False), _Channel(1, shown=True)]

    assert _switch(channels).is_on is True


def test_it_is_off_when_no_channel_shows_its_title():
    channels = [_Channel(0, shown=False), _Channel(1, shown=False)]

    assert _switch(channels).is_on is False


def test_a_channel_with_no_value_is_left_out_of_the_reading():
    """The reading is whatever the channels that answered say. This states the
    behaviour and does not by itself prove the filter: `any` reads a missing
    value as false too. The filter's own effect is the next test, where no
    channel answered and the switch must be unavailable rather than off."""
    assert _switch([_Channel(0, shown=None), _Channel(1, shown=False)]).is_on is False
    assert _switch([_Channel(0, shown=None), _Channel(1, shown=True)]).is_on is True


def test_it_is_unavailable_until_some_channel_has_a_value():
    channels = [_Channel(0, shown=None), _Channel(1, shown=None)]
    switch = _switch(channels)

    assert switch.is_on is None
    assert switch.available is False

    channels[1].shown = False
    assert switch.available is True


def test_a_channel_without_the_overlay_is_not_read():
    """It reports "shown" for anything asked, and has no title to show."""
    channels = [_Channel(0, title=False, shown=True), _Channel(1, shown=False)]

    assert _switch(channels, carried_by=channels[1]).is_on is False


# --- what it writes ----------------------------------------------------------


async def test_turning_it_off_hides_the_title_on_every_channel():
    channels = [_Channel(0), _Channel(1), _Channel(5)]

    await _switch(channels).async_turn_off()

    assert [c.writes for c in channels] == [[(TITLE, False)]] * 3


async def test_turning_it_on_shows_the_title_on_every_channel():
    channels = [_Channel(0, shown=False), _Channel(1, shown=False)]

    await _switch(channels).async_turn_on()

    assert [c.writes for c in channels] == [[(TITLE, True)]] * 2


async def test_a_channel_without_the_overlay_is_not_written():
    channels = [_Channel(0), _Channel(1, title=False), _Channel(2)]

    await _switch(channels).async_turn_off()

    assert channels[1].writes == []
    assert channels[0].writes == channels[2].writes == [(TITLE, False)]


async def test_a_refusal_does_not_stop_the_other_channels():
    """Channel index 1 refuses. The device prints it as channel 2, and that is
    the number the message gives. Index 3 after it is still written."""
    channels = [_Channel(0), _Channel(1, refuses=True), _Channel(3)]

    with pytest.raises(HomeAssistantError) as raised:
        await _switch(channels).async_turn_off()

    assert channels[0].writes == channels[2].writes == [(TITLE, False)]
    assert raised.value.translation_key == "channel_title_overlay_all_refused"
    assert raised.value.translation_placeholders == {"channels": "2"}


async def test_two_refusals_are_both_named():
    channels = [_Channel(0, refuses=True), _Channel(1), _Channel(6, refuses=True)]

    with pytest.raises(HomeAssistantError) as raised:
        await _switch(channels).async_turn_on()

    assert raised.value.translation_placeholders == {"channels": "1, 7"}
    assert channels[1].writes == [(TITLE, True)]


def test_the_refusal_has_its_words_in_the_translation_file():
    """The key the raise names, with the placeholder it fills."""
    import json
    from pathlib import Path

    strings = json.loads(
        (Path(switch_module.__file__).parent / "translations" / "en.json").read_text(
            encoding="utf-8"
        )
    )

    message = strings["exceptions"]["channel_title_overlay_all_refused"]["message"]
    assert "{channels}" in message


async def test_every_channel_is_asked_to_poll_again_even_after_a_refusal():
    channels = [_Channel(0), _Channel(1, refuses=True), _Channel(2, title=False)]

    with pytest.raises(HomeAssistantError):
        await _switch(channels).async_turn_off()

    # The two with a title, and not the one this switch never touched.
    assert [c.refresh_requests for c in channels] == [1, 1, 0]


class _Sent:
    def __init__(self):
        self.urls = []

    async def get(self, url, verify_response=False):
        self.urls.append(url)
        return "OK"


async def test_the_url_names_the_channel_title_of_each_channel():
    """Through the real coordinator and the real client, down to the request.

    Channels 0 and 3 share one device, as a recorder's do, and the two
    requests differ only in the row they name.
    """
    sent = _Sent()
    client = object.__new__(DahuaClient)
    client.get = sent.get
    channels = []
    for index in (0, 3):
        coordinator = object.__new__(DahuaDataUpdateCoordinator)
        coordinator.client = client
        coordinator._channel = index
        coordinator._channel_number = index + 1
        coordinator._video_widget_fields = {TITLE, TIMESTAMP}
        coordinator.reads_video_widget_overlay = lambda: True
        coordinator.data = {}

        async def _no_refresh():
            return None

        coordinator.async_request_refresh = _no_refresh
        channels.append(coordinator)

    await _switch(channels).async_turn_off()

    assert sent.urls == [
        "/cgi-bin/configManager.cgi?action=setConfig"
        "&VideoWidget[0].ChannelTitle.EncodeBlend=false",
        "/cgi-bin/configManager.cgi?action=setConfig"
        "&VideoWidget[3].ChannelTitle.EncodeBlend=false",
    ]


# --- staying current ---------------------------------------------------------


async def test_it_follows_every_channel_not_only_its_own(monkeypatch):
    """Its own coordinator is followed by the base class. The others are
    followed here, the one with no title included: it may find one later."""
    channels = [_Channel(0), _Channel(1), _Channel(2, title=False), _Channel(3)]
    switch = _switch(channels)
    removed = []
    switch.async_on_remove = removed.append

    async def _base_added(self):
        return None

    monkeypatch.setattr(
        switch_module.DahuaHostEntity, "async_added_to_hass", _base_added, raising=False
    )

    await switch.async_added_to_hass()

    assert [len(c.listeners) for c in channels] == [0, 1, 1, 1]
    assert len(removed) == 3, "each listener is removed with the entity"


async def test_a_title_found_after_the_switch_was_added_is_shown_at_once(monkeypatch):
    """rroller's case on #1317. Channel 1 has no overlay when the switch is
    added and finds one on a later poll. That poll turns `is_on` true, so that
    poll has to write it: channel 0, which carries the switch, has not moved."""
    first, second = _Channel(0, shown=False), _Channel(1, title=False, shown=True)
    switch = _switch([first, second])
    switch.async_on_remove = lambda unsubscribe: None
    written = []
    switch.async_write_ha_state = lambda: written.append(switch.is_on)

    async def _base_added(self):
        return None

    monkeypatch.setattr(
        switch_module.DahuaHostEntity, "async_added_to_hass", _base_added, raising=False
    )
    await switch.async_added_to_hass()
    assert switch.is_on is False

    def _poll(channel):
        for listener in list(channel.listeners):
            listener()

    # Followed is not the same as counted: with no overlay it is not read.
    _poll(second)
    assert written == [False]

    second._title = True
    _poll(second)
    assert written == [False, True]
