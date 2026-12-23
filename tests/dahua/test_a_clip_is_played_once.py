"""A recorded clip is closed when it ends, not opened again (#1323).

Home Assistant's stream component takes the end of a source for a camera that
dropped out, and opens it again. For a clip that is the recorder playing it over
and over: one 14 second clip on a DHI-NVR5464 was opened again and again for as
long as it was watched, and a player left open showed it each time.

The stream here is a double, because the real one needs ffmpeg. It says what the
real one says when its source stops and starts, and the timers are real.
"""

import types
from datetime import timedelta

import pytest
from homeassistant.components.stream.const import STREAM_RESTART_INCREMENT
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.dahua.media_source import _close_when_played


class _Stream:
    def __init__(self):
        self.available = True
        # -1 until the first segment of video has come.
        self.output = types.SimpleNamespace(last_sequence=-1)
        self.stops = 0

    def outputs(self):
        return {} if self.output is None else {"hls": self.output}

    def set_update_callback(self, update_callback):
        self._update_callback = update_callback

    def source_starts(self):
        self.available = True
        self._update_callback()

    def source_stops(self):
        self.available = False
        self._update_callback()

    async def stop(self):
        self.stops += 1


@pytest.fixture
def stream(hass):
    clip = _Stream()
    _close_when_played(hass, clip)
    clip.source_starts()
    return clip


async def _after(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def test_a_clip_that_has_ended_is_closed_before_it_is_opened_again(hass, stream):
    stream.output.last_sequence = 6
    stream.source_stops()

    # Not at once: the player is still to fetch the last of the clip.
    await _after(hass, STREAM_RESTART_INCREMENT - 3)
    assert stream.stops == 0
    await _after(hass, STREAM_RESTART_INCREMENT - 0.5)
    assert stream.stops == 1


async def test_a_clip_that_is_playing_is_left_alone(hass, stream):
    stream.output.last_sequence = 6
    stream.source_starts()

    await _after(hass, STREAM_RESTART_INCREMENT)
    assert stream.stops == 0


async def test_a_clip_that_would_not_open_is_left_to_be_tried_again(hass, stream):
    """No video came, so this is a recorder that did not answer and not an end."""
    stream.source_stops()
    await _after(hass, STREAM_RESTART_INCREMENT)
    assert stream.stops == 0

    # The next try works, and that one has an end.
    stream.source_starts()
    stream.output.last_sequence = 0
    stream.source_stops()
    await _after(hass, STREAM_RESTART_INCREMENT)
    assert stream.stops == 1


async def test_a_clip_whose_output_is_already_gone_is_not_closed_again(hass, stream):
    """The output went idle first, and that has already stopped the stream."""
    stream.output = None
    stream.source_stops()

    await _after(hass, STREAM_RESTART_INCREMENT)
    assert stream.stops == 0
