"""The white light has to reach the profile the camera is running (#647).

A camera on Day/Night moves between its two profiles by itself and never says
which is live. @roby-esc, on an HFW3449T-ZS-IL at night with `ConfigEx=Day`:

    Illuminator to 25%   Lighting_V2[0][0][1] changed, the Night row stayed at
                         3%, and the light did not change
    Illuminator off      only the Day row changed, and the light stayed on

`_Camera` is that camera: infrared at index 0, white at 1, and a lighting scheme
per profile. `lit()` is what it would do with its lamp, which needs both the
live profile's row on Manual and its scheme on WhiteMode (also measured there).
"""

import asyncio

import pytest

from custom_components.dahua import DahuaDataUpdateCoordinator
from custom_components.dahua.light import DahuaIlluminator

from .test_light import _light
from .test_the_camera_services import _camera

DAY, NIGHT = "0", "1"


class _Camera:
    """Both profiles of both tables. Every write is stored where it was sent.

    Every request gives way once, as one over a network does. Without that two
    tasks here would run one after the other whatever the code did.
    """

    def __init__(self, scheme=True):
        self.scheme = {DAY: "AIMode", NIGHT: "AIMode"} if scheme else {}
        self.row = {DAY: ("Auto", 100), NIGHT: ("Manual", 3)}
        self.live = NIGHT
        self.writes = []
        # A hook called before every write, to fail one or to act during it.
        self.before_write = lambda: None

    def state(self):
        return dict(self.row), dict(self.scheme)

    def lit(self):
        mode, level = self.row[self.live]
        chosen = self.scheme.get(self.live, "WhiteMode") == "WhiteMode"
        return level if mode == "Manual" and chosen else 0

    def tables(self):
        data = {}
        for profile, (mode, level) in self.row.items():
            base = f"table.Lighting_V2[0][{profile}]"
            data[f"{base}[0].LightType"] = "InfraredLight"
            data[f"{base}[0].Mode"] = "Auto"
            data[f"{base}[1].LightType"] = "WhiteLight"
            data[f"{base}[1].Mode"] = mode
            data[f"{base}[1].MiddleLight[0].Light"] = str(level)
        return data

    async def _store(self, *write):
        await asyncio.sleep(0)
        self.before_write()
        self.writes.append(write)

    async def async_get_lighting_v2_live_state(self, channel, profile, index):
        assert (channel, index) == (0, 1), "that is not the white light"
        await asyncio.sleep(0)
        mode, level = self.row[profile]
        return mode, "MiddleLight", level

    async def async_get_lighting_scheme_mode(self, channel, profile):
        await asyncio.sleep(0)
        if not self.scheme:
            return None
        if profile not in self.scheme:
            raise ValueError("LightingScheme has no LightingMode")
        return self.scheme[profile]

    async def async_get_lighting_scheme(self):
        return {}

    async def async_set_lighting_scheme(self, channel, profile, mode):
        if not self.scheme:
            raise ValueError("This device does not expose LightingScheme")
        await self._store("scheme", profile, mode)
        self.scheme[profile] = mode

    async def async_set_lighting_v2(
        self, channel, enabled, brightness, profile, index, bank
    ):
        assert (channel, enabled, index, bank) == (0, True, 1, "MiddleLight")
        await self._store("row", profile, "Manual", brightness)
        self.row[profile] = ("Manual", brightness)

    async def async_set_lighting_v2_raw(
        self, channel, profile, index, mode, bank, brightness=None
    ):
        assert (channel, index, bank) == (0, 1, "MiddleLight")
        await self._store("row", profile, mode, brightness)
        held = self.row[profile][1] if brightness is None else brightness
        self.row[profile] = (mode, held)

    async def async_set_lighting_v2_mode(
        self, channel, mode, brightness, profile, index, bank
    ):
        assert (channel, index, bank) == (0, 1, "MiddleLight")
        await self._store("row", profile, mode, int(brightness))
        self.row[profile] = (mode, int(brightness))


def _coordinator(camera, switches=True):
    """The real coordinator, so the real accessors decide the rows."""
    coordinator = object.__new__(DahuaDataUpdateCoordinator)
    coordinator._channel = 0
    coordinator._profile_mode = DAY
    coordinator._profile_switches_by_itself = switches
    coordinator.client = camera
    coordinator.data = camera.tables()
    coordinator.last_update_success = True
    coordinator.get_device_name = lambda: "Driveway"
    coordinator.get_camera_reboot_generation = lambda: 0

    async def refresh():
        coordinator.data = camera.tables()

    coordinator.async_refresh = refresh
    return coordinator


def _entity(camera, store=None, switches=True):
    light = _light(DahuaIlluminator, _coordinator(camera, switches))
    if store is not None:
        light._restore_store = store
    return light


# --- on and off -----------------------------------------------------------------


@pytest.mark.parametrize("live", [DAY, NIGHT])
async def test_it_comes_on_and_goes_off_whichever_profile_is_live(live):
    """The report: at night neither did."""
    camera = _Camera()
    camera.live = live
    before = camera.state()
    light = _entity(camera)

    await light.async_turn_on(brightness=64)
    assert light.is_on is True
    assert camera.lit() == 25

    await light.async_turn_off()
    assert light.is_on is False
    assert camera.lit() == 0
    assert camera.state() == before, "each profile gets its own original back"
    assert light._restore_store.data is None


async def test_it_stays_on_when_the_camera_changes_profile():
    camera = _Camera()
    camera.live = DAY
    await _entity(camera).async_turn_on(brightness=64)

    camera.live = NIGHT

    assert camera.lit() == 25


async def test_a_new_level_reaches_both_and_keeps_the_first_originals():
    camera = _Camera()
    before = camera.state()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)

    await light.async_turn_on(brightness=255)
    assert camera.row == {DAY: ("Manual", 100), NIGHT: ("Manual", 100)}

    await light.async_turn_off()
    assert camera.state() == before


async def test_the_next_time_on_saves_what_is_there_then():
    """Not the originals from the time before, which somebody has since changed."""
    camera = _Camera()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    await light.async_turn_off()
    camera.row = {DAY: ("Off", 60), NIGHT: ("Auto", 70)}
    before = camera.state()

    await light.async_turn_on(brightness=64)
    await light.async_turn_off()

    assert camera.state() == before


async def test_both_originals_are_on_disk_before_anything_is_written():
    camera = _Camera()
    light = _entity(camera)
    seen = []
    camera.before_write = lambda: seen.append(light._restore_store.data)

    await light.async_turn_on(brightness=64)

    first = seen[0]
    assert (first["profile_mode"], first["old_mode"]) == (DAY, "Auto")
    assert first["other"]["profile_mode"] == NIGHT
    assert (first["other"]["old_mode"], first["other"]["old_brightness"]) == (
        "Manual",
        3,
    )


async def test_a_camera_without_a_lighting_scheme_gets_both_rows_too():
    camera = _Camera(scheme=False)
    light = _entity(camera)

    await light.async_turn_on(brightness=64)
    assert camera.row == {DAY: ("Manual", 25), NIGHT: ("Manual", 25)}

    await light.async_turn_off()
    assert camera.row == {DAY: ("Off", 100), NIGHT: ("Off", 3)}


async def test_a_camera_that_does_not_switch_writes_one_row():
    """The control: every other camera is sent exactly what it always was."""
    camera = _Camera()
    light = _entity(camera, switches=False)

    await light.async_turn_on(brightness=64)
    assert camera.writes == [("row", DAY, "Manual", 25), ("scheme", DAY, "WhiteMode")]
    assert "other" not in light._restore_store.data

    await light.async_turn_off()
    assert {write[1] for write in camera.writes} == {DAY}


async def test_a_night_profile_with_no_scheme_does_not_take_day_away(caplog):
    camera = _Camera()
    del camera.scheme[NIGHT]
    light = _entity(camera)

    await light.async_turn_on(brightness=64)

    assert light.is_on is True
    assert camera.row == {DAY: ("Manual", 25), NIGHT: ("Manual", 3)}
    assert "one of its Day and Night profiles only" in caplog.text


# --- which second row -----------------------------------------------------------


def test_the_second_row_is_the_other_profiles_white_light():
    coordinator = _coordinator(_Camera())

    assert coordinator.get_illuminator_other_row() == (NIGHT, 1, "MiddleLight")
    coordinator._profile_mode = NIGHT
    assert coordinator.get_illuminator_other_row() == (DAY, 1, "MiddleLight")


@pytest.mark.parametrize("what", ["does not switch", "no row", "infrared only"])
def test_there_is_no_second_row_to_write(what):
    coordinator = _coordinator(_Camera(), switches=what != "does not switch")
    if what == "no row":
        for key in [
            k for k in coordinator.data if k.startswith("table.Lighting_V2[0][1]")
        ]:
            del coordinator.data[key]
    elif what == "infrared only":
        coordinator.data["table.Lighting_V2[0][1][1].LightType"] = "AIMixLight"

    assert coordinator.get_illuminator_other_row() is None


# --- somebody else changes one of them ------------------------------------------


@pytest.mark.parametrize("theirs,ours", [(DAY, NIGHT), (NIGHT, DAY)])
async def test_off_leaves_a_row_somebody_changed_and_puts_back_the_other(theirs, ours):
    camera = _Camera()
    original = camera.row[ours], camera.scheme[ours]
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    camera.row[theirs] = ("Auto", 77)
    camera.writes.clear()

    await light.async_turn_off()

    assert camera.row[theirs] == ("Auto", 77)
    assert (camera.row[ours], camera.scheme[ours]) == original
    assert {write[1] for write in camera.writes} == {ours}
    assert light._restore_store.data is None


async def test_off_writes_nothing_when_both_were_changed():
    camera = _Camera()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    camera.row = {DAY: ("Auto", 77), NIGHT: ("Off", 10)}
    camera.writes.clear()

    await light.async_turn_off()

    assert camera.writes == []
    assert light.is_on is False


@pytest.mark.parametrize("theirs,ours", [(DAY, NIGHT), (NIGHT, DAY)])
async def test_a_change_seen_by_the_poll_puts_the_other_back(theirs, ours):
    """Left on Manual, it would light the lamp at the next dusk or dawn with the
    entity showing off."""
    camera = _Camera()
    original = camera.row[ours], camera.scheme[ours]
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    camera.row[theirs] = ("Auto", 77)
    await light._coordinator.async_refresh()

    assert light._rows_changed_outside() is True
    await light._async_release_externally_changed_override()

    assert camera.row[theirs] == ("Auto", 77)
    assert (camera.row[ours], camera.scheme[ours]) == original
    assert light.is_on is False
    assert light._restore_store.data is None


async def test_a_row_changed_since_the_poll_is_not_written_over():
    camera = _Camera()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    camera.row[DAY] = ("Auto", 77)
    await light._coordinator.async_refresh()
    camera.row[NIGHT] = ("Off", 10)
    camera.writes.clear()

    await light._async_release_externally_changed_override()

    assert camera.writes == []


async def test_our_own_restore_is_not_taken_for_somebody_elses_change():
    """A poll can land between the rows of a restore."""
    camera = _Camera()
    before = camera.state()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    original = light._restore_camera_lighting

    async def restore(*row):
        await original(*row)
        await light._coordinator.async_refresh()
        assert light._rows_changed_outside() is False

    light._restore_camera_lighting = restore
    await light.async_turn_off()

    assert camera.state() == before


# --- at the same time -----------------------------------------------------------
#
# A change somebody makes to one row has the poll put the other back, in a task
# of its own, and a press can arrive while it does.


async def _release_beside(press, first):
    """The light on, Night changed by somebody, and both tasks let go at once."""
    camera = _Camera()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    camera.row[NIGHT] = ("Auto", 77)
    await light._coordinator.async_refresh()
    tasks = [light._async_release_externally_changed_override(), press(light)]
    await asyncio.gather(*(tasks if first == "release" else reversed(tasks)))
    return camera, light


@pytest.mark.parametrize("first", ["release", "press"])
async def test_a_press_during_a_release_leaves_one_of_the_two_outcomes(first):
    """On and owned, with everything to put back, whichever went first."""
    camera, light = await _release_beside(
        lambda light: light.async_turn_on(brightness=255), first
    )

    assert light.is_on is True
    assert camera.row == {DAY: ("Manual", 100), NIGHT: ("Manual", 100)}
    assert light._restore_store.data is not None

    await light.async_turn_off()
    assert camera.row[DAY] == ("Auto", 100)
    assert camera.scheme[DAY] == "AIMode"
    assert light._restore_store.data is None


@pytest.mark.parametrize("first", ["release", "press"])
async def test_off_during_a_release_puts_the_row_back_once(first):
    camera, light = await _release_beside(lambda light: light.async_turn_off(), first)

    assert light.is_on is False
    assert camera.row == {DAY: ("Auto", 100), NIGHT: ("Auto", 77)}
    assert camera.scheme[DAY] == "AIMode"
    assert light._restore_store.data is None


async def test_off_pressed_while_it_is_still_turning_on():
    camera = _Camera()
    before = camera.state()
    light = _entity(camera)

    await asyncio.gather(light.async_turn_on(brightness=64), light.async_turn_off())

    assert light.is_on is False
    assert camera.state() == before
    assert light._restore_store.data is None


async def test_a_press_during_reboot_recovery_waits_for_it():
    camera = _Camera()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)

    await asyncio.gather(
        light._async_handle_camera_reboot(1), light.async_turn_on(brightness=255)
    )

    assert light.is_on is True
    assert camera.row == {DAY: ("Manual", 100), NIGHT: ("Manual", 100)}
    await light.async_turn_off()
    assert camera.row == {DAY: ("Auto", 100), NIGHT: ("Manual", 3)}


# --- interrupted ----------------------------------------------------------------


def _drop_at(camera, number):
    """The camera stops answering at this write, counted from here."""
    left = [number]

    def before_write():
        left[0] -= 1
        if left[0] == 0:
            raise ConnectionError("gone")

    camera.before_write = before_write


@pytest.mark.parametrize("number", range(1, 9))
@pytest.mark.parametrize("how", ["off again", "restart"])
async def test_a_restore_cut_off_anywhere_is_finished(number, how):
    camera = _Camera()
    before = camera.state()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    _drop_at(camera, number)
    with pytest.raises(ConnectionError):
        await light.async_turn_off()
    camera.before_write = lambda: None
    await light._coordinator.async_refresh()

    # A poll in between must not let go of what is still to be put back.
    await light._async_release_externally_changed_override()
    assert light._restore_store.data is not None

    if how == "restart":
        assert await _entity(camera, light._restore_store)._recover_persisted_override()
    else:
        await light.async_turn_off()

    assert camera.state() == before
    assert light._restore_store.data is None


@pytest.mark.parametrize("theirs,ours", [(DAY, NIGHT), (NIGHT, DAY)])
@pytest.mark.parametrize("how", ["off again", "restart"])
async def test_finishing_a_restore_still_leaves_the_row_somebody_changed(
    theirs, ours, how
):
    """That row was let go of before the first write, so nothing finishes it."""
    camera = _Camera()
    original = camera.row[ours], camera.scheme[ours]
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    camera.row[theirs] = ("Auto", 77)
    _drop_at(camera, 2)
    with pytest.raises(ConnectionError):
        await light.async_turn_off()
    camera.before_write = lambda: None

    if how == "restart":
        assert await _entity(camera, light._restore_store)._recover_persisted_override()
    else:
        await light.async_turn_off()

    assert camera.row[theirs] == ("Auto", 77)
    assert (camera.row[ours], camera.scheme[ours]) == original


async def test_turning_on_again_after_a_failed_off_starts_afresh():
    """A change made after that is somebody else's again, and is respected."""
    camera = _Camera()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    _drop_at(camera, 2)
    with pytest.raises(ConnectionError):
        await light.async_turn_off()
    camera.before_write = lambda: None
    await light.async_turn_on(brightness=64)
    camera.row[NIGHT] = ("Auto", 77)

    await light.async_turn_off()

    assert camera.row == {DAY: ("Auto", 100), NIGHT: ("Auto", 77)}


async def test_marking_a_restore_marks_both_rows():
    """A recovery cut off can leave the second with a phase of its own."""
    light = _entity(_Camera())
    await light.async_turn_on(brightness=64)
    light._restore_store.data["other"]["phase"] = "override"

    await light._mark_persisted_restore_phase()

    assert light._restore_store.data["phase"] == "restoring"
    assert light._restore_store.data["other"]["phase"] == "restoring"


@pytest.mark.parametrize("number", range(1, 5))
async def test_turning_on_cut_off_anywhere_can_be_undone(number):
    camera = _Camera()
    before = camera.state()
    light = _entity(camera)
    _drop_at(camera, number)
    with pytest.raises(ConnectionError):
        await light.async_turn_on(brightness=64)
    camera.before_write = lambda: None

    await light.async_turn_off()

    assert camera.state() == before


# --- after a restart ------------------------------------------------------------


async def test_a_restart_puts_both_back():
    camera = _Camera()
    before = camera.state()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)

    assert await _entity(camera, light._restore_store)._recover_persisted_override()

    assert camera.state() == before
    assert light._restore_store.data is None


@pytest.mark.parametrize("theirs,ours", [(DAY, NIGHT), (NIGHT, DAY)])
async def test_a_restart_leaves_the_row_somebody_changed(theirs, ours):
    camera = _Camera()
    original = camera.row[ours], camera.scheme[ours]
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    camera.row[theirs] = ("Auto", 77)

    assert await _entity(camera, light._restore_store)._recover_persisted_override()

    assert camera.row[theirs] == ("Auto", 77)
    assert (camera.row[ours], camera.scheme[ours]) == original


@pytest.mark.parametrize("theirs,ours", [(DAY, NIGHT), (NIGHT, DAY)])
async def test_a_row_nobody_can_judge_is_kept_and_the_other_put_back(theirs, ours):
    """A lighting scheme that is neither ours nor the saved one, as for a single
    row: left alone, and still on disk to be judged again."""
    camera = _Camera()
    original = camera.row[ours], camera.scheme[ours]
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    camera.scheme[theirs] = "InfraredMode"
    store = light._restore_store

    assert await _entity(camera, store)._recover_persisted_override() is False

    assert (camera.row[ours], camera.scheme[ours]) == original
    assert camera.scheme[theirs] == "InfraredMode"
    assert store.data["profile_mode"] == theirs
    assert store.data["phase"] == "override"
    assert "other" not in store.data
    # And again at the next start, with the same answer.
    assert await _entity(camera, store)._recover_persisted_override() is False
    assert camera.scheme[theirs] == "InfraredMode"


async def test_a_cut_off_recovery_does_not_claim_the_row_it_could_not_judge():
    """InfraredMode is also our own halfway write, so a row saved as being put
    back would have the user's own choice replaced at the next start."""
    camera = _Camera()
    light = _entity(camera)
    await light.async_turn_on(brightness=64)
    camera.scheme[NIGHT] = "InfraredMode"
    _drop_at(camera, 2)
    store = light._restore_store
    with pytest.raises(ConnectionError):
        await _entity(camera, store)._recover_persisted_override()
    camera.before_write = lambda: None

    assert await _entity(camera, store)._recover_persisted_override() is False

    assert camera.row[DAY] == ("Auto", 100)
    assert camera.scheme == {DAY: "AIMode", NIGHT: "InfraredMode"}


async def test_a_snapshot_from_an_earlier_version_is_still_put_back():
    """It names the Day row alone, and has no key for another."""
    camera = _Camera()
    light = _entity(camera, switches=False)
    await light.async_turn_on(brightness=64)
    snapshot = light._restore_store.data
    assert set(snapshot) == {
        "active",
        "phase",
        "scheme_channel",
        "scheme_profile",
        "previous_scheme",
        "channel",
        "profile_mode",
        "index",
        "field",
        "old_mode",
        "old_brightness",
        "ha_brightness",
        "override_brightness",
    }

    assert await _entity(camera, light._restore_store)._recover_persisted_override()

    assert camera.row[DAY] == ("Auto", 100)


# --- the service ----------------------------------------------------------------


@pytest.mark.parametrize(
    "fields,levels",
    [({}, (100, 3)), ({"brightness": 40}, (40, 40))],
    ids=["no brightness", "brightness 40"],
)
async def test_the_service_hands_both_profiles_back(fields, levels):
    camera = _Camera()
    entity = _camera(_coordinator(camera))
    entity._logical_channel = 0

    await entity.async_set_illuminator_mode(mode="Auto", **fields)

    assert camera.row == {DAY: ("Auto", levels[0]), NIGHT: ("Auto", levels[1])}


async def test_the_service_sends_one_row_at_full_elsewhere():
    camera = _Camera()
    camera.row[DAY] = ("Manual", 60)
    entity = _camera(_coordinator(camera, switches=False))
    entity._logical_channel = 0

    await entity.async_set_illuminator_mode(mode="Auto")

    assert camera.writes == [("row", DAY, "Auto", 100)]


async def test_the_service_on_a_second_sensor_keeps_to_its_own_row():
    """The SDT4E425's second sensor is an entity on another channel, and the
    second row the coordinator names is the first channel's."""
    camera = _Camera()
    sent = []

    async def write(channel, mode, brightness, profile, index, bank):
        sent.append((channel, mode, brightness, profile))

    camera.async_set_lighting_v2_mode = write
    entity = _camera(_coordinator(camera))
    entity._logical_channel = 1

    await entity.async_set_illuminator_mode(mode="Auto")

    assert sent == [(1, "Auto", 100, DAY)]


# --- the service at the same time as anything else ----------------------------------
#
# Found by @rroller in review: two calls overlapping left Day Off and Night On,
# and both returned as if they had worked.


def _service(coordinator, channel=0):
    entity = _camera(coordinator)
    entity._logical_channel = channel
    return entity


async def test_two_service_calls_do_not_split_the_profiles():
    camera = _Camera()
    entity = _service(_coordinator(camera))

    await asyncio.gather(
        entity.async_set_illuminator_mode(mode="On", brightness=50),
        entity.async_set_illuminator_mode(mode="Off", brightness=50),
    )

    assert camera.row == {DAY: ("Off", 50), NIGHT: ("Off", 50)}
    assert [(profile, mode) for _, profile, mode, _ in camera.writes] == [
        (DAY, "On"),
        (NIGHT, "On"),
        (DAY, "Off"),
        (NIGHT, "Off"),
    ]


@pytest.mark.parametrize("first", ["press", "service"])
async def test_the_service_and_the_light_take_turns(first):
    """The light entity and the service are two objects on one channel."""
    camera = _Camera()
    light = _entity(camera)
    entity = _service(light._coordinator)
    tasks = [
        light.async_turn_on(brightness=64),
        entity.async_set_illuminator_mode(mode="Auto", brightness=40),
    ]

    await asyncio.gather(*(tasks if first == "press" else reversed(tasks)))

    last = ("Auto", 40) if first == "press" else ("Manual", 25)
    assert camera.row == {DAY: last, NIGHT: last}


async def test_a_failed_service_call_does_not_hold_the_next_one_up():
    camera = _Camera()
    entity = _service(_coordinator(camera))

    def fail():
        raise TimeoutError

    camera.before_write = fail
    with pytest.raises(TimeoutError):
        await entity.async_set_illuminator_mode(mode="On")

    camera.before_write = lambda: None
    await asyncio.wait_for(entity.async_set_illuminator_mode(mode="Off"), 1)
    assert camera.row[DAY][0] == camera.row[NIGHT][0] == "Off"


def test_each_channel_has_its_own_turn():
    """The second sensor's light is another light, and need not wait."""
    coordinator = _coordinator(_Camera())

    assert coordinator.illuminator_lock() is coordinator.illuminator_lock(0)
    assert coordinator.illuminator_lock(1) is not coordinator.illuminator_lock(0)
    assert _coordinator(_Camera()).illuminator_lock() is not (
        coordinator.illuminator_lock()
    ), "nor shared between devices"


async def test_the_second_sensors_service_does_not_wait_for_the_first():
    camera = _Camera()
    sent = []

    async def write(channel, *_rest):
        sent.append(channel)

    camera.async_set_lighting_v2_mode = write
    coordinator = _coordinator(camera)

    async with coordinator.illuminator_lock(0):
        await asyncio.wait_for(
            _service(coordinator, channel=1).async_set_illuminator_mode(mode="Auto"), 1
        )

    assert sent == [1]
