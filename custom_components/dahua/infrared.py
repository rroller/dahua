"""Writing the infrared light's mode, and checking the device actually took it.

Shared by the light entity, which can only say on or off, and the mode select,
which can also put a channel back to letting the camera decide. Both have to
handle the same device behaviours, and neither can be trusted to a status code
alone -- see the module docstring of
tests/dahua/test_the_infrared_write_is_not_silently_lost.py for the measurements.
"""

import asyncio
import logging

import aiohttp

from homeassistant.exceptions import HomeAssistantError

from . import dahua_utils, refusals
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# The three modes this integration writes. A device may report others it chose
# itself -- a DHI-NVR5464-16P-EI answers `ZoomPrio` on two of fifteen channels --
# and those are read back and shown, but never offered, because nothing here
# knows what they would mean to write.
INFRARED_MODES = ("Auto", "Manual", "Off")

# What Home Assistant asks for, and what the device calls it. Home Assistant
# looks a select option's label up under `entity.select.<key>.state.<option>`,
# and that lookup only works for a slug, so the options cannot be the device's
# own capitalised words.
MODE_BY_OPTION = {"auto": "Auto", "manual": "Manual", "off": "Off"}
OPTION_BY_MODE = {mode: option for option, mode in MODE_BY_OPTION.items()}

# The failures a device answers a lighting write with, as opposed to a bug here.
WRITE_FAILED = (aiohttp.ClientError, ConnectionError, asyncio.TimeoutError)

# What is recorded against a path that answered OK and then changed nothing. It
# is shown as the reason in the refusals warning, so it is phrased as one.
ACCEPTED_AND_IGNORED = "it accepted the write and the light did not move"

# Which control this is, in refusals.py's store. Named rather than inferred so a
# recorder refusing its infrared does not silence its siren on the same channel.
# Kept as the v1 name so nothing that imported it has to change.
CONTROL = refusals.INFRARED_V1

# The illumination modes under which the camera decides the infrared emitter
# itself and the `Lighting_V2` row is only a stored value. `AIMode` is what the
# web interface calls Smart Dual Light. Measured by @kmich in #1094 on an
# IPC-HDW2549TM-S-IL-0280B (2.880) and a DH-IPC-HDW3549H-AS-PV (3.140), in the
# dark, judged on the sensor's gain and the picture's brightness:
#
#     LightingScheme=InfraredMode   Off -> Manual/100   gain 96 -> 30, luma 42 -> 106
#     LightingScheme=AIMode         Off, Manual/20, Manual/100
#                                   each 200 'OK', each read back as written,
#                                   gain 38 and luma 102 throughout
#
# Only the mode that was measured. `WhiteMode` very probably holds the infrared
# emitter off as well, and nobody has measured it, so it is not listed.
SCHEMES_HOLDING_INFRARED = ("AIMode",)


def scheme_holding_infrared(data, channel: int, profile) -> str | None:
    """The illumination mode that has taken the infrared emitter, or None.

    The infrared counterpart of `scheme_blocking_white_light`, with the
    opposite default. That one treats every mode but `WhiteMode` as blocking;
    this one names only what was measured, because an Infrared light that
    stops working on a camera it drives today is worse than one that keeps a
    fault it already has.

    None when the table says nothing for this channel and profile, which is
    every camera that predates it: absent is not holding.
    """
    mode = (data or {}).get(
        "table.LightingScheme[{0}][{1}].LightingMode".format(channel, profile)
    )
    return mode if mode in SCHEMES_HOLDING_INFRARED else None


def _scheme_is_known(data, channel: int, profile) -> bool:
    """Whether `data` can say what this profile's illumination mode is.

    True as well for a channel with no modes at all: nothing there can hold the
    emitter. False where other profiles are reported and this one is not. The
    client accepts a list that stops short, and the profile it left out is a
    question that was not answered, not a mode that holds nothing (review of
    #1274).
    """
    prefix = "table.LightingScheme[{0}][".format(channel)
    if (data or {}).get("{0}{1}].LightingMode".format(prefix, profile)):
        return True
    return not any(
        key.startswith(prefix) and key.endswith("].LightingMode")
        for key in (data or {})
    )


async def _async_scheme_holding_infrared(coordinator) -> str | None:
    """Whether the camera's illumination mode makes this write a dead letter.

    Asked only of a channel with a `Lighting_V2` infrared row, and answered
    from the scenes the poll already holds, so a press on any camera that
    works today sends exactly the requests it always did. The profile is the
    row's own, because that is the one about to be written.

    **A refusal is never given on the poll's word alone.** The mode can be
    changed in the camera's own web page, and the poll may be two minutes
    old, so somebody who has just switched to Infrared and pressed again
    would be told the camera is still in the mode they left. When the held
    reading says the emitter is taken, the scenes are read once more and the
    fresh answer decides. If that read fails, or leaves this profile out, the
    held reading stands: it is the only evidence there is, and it says the
    write would do nothing.

    On a camera that switches between Day and Night by itself, the row asked
    about is Night's, as it is for what the light shows (#1230).
    """
    row = coordinator.get_infrared_v2_row()
    if row is None:
        return None
    channel = coordinator.get_channel()
    profile = row[0]
    held = scheme_holding_infrared(coordinator.data, channel, profile)
    if held is None:
        return None
    try:
        fresh = await coordinator.client.async_get_channel_lighting_scheme(channel)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.debug(
            "Could not read channel %s's illumination mode again; keeping the "
            "polled %s",
            channel,
            held,
            exc_info=True,
        )
        return held
    if not (fresh or {}).get(
        f"table.LightingScheme[{channel}][{profile}].LightingMode"
    ):
        return held
    return scheme_holding_infrared(fresh, channel, profile)


def _refreshed_schemes(coordinator, rows: list) -> tuple[bool, str | None]:
    """Read the current schemes for the profiles the write targeted."""
    if not coordinator.lighting_scheme_is_current():
        return False, None
    profiles = [profile for profile, _index, _bank in rows]
    if not profiles:
        row = coordinator.get_infrared_v2_row()
        if row is None:
            return True, None
        profiles = [row[0]]
    channel = coordinator.get_channel()
    data = coordinator.data
    known = all(_scheme_is_known(data, channel, profile) for profile in profiles)
    for profile in profiles:
        holding = scheme_holding_infrared(data, channel, profile)
        if holding is not None:
            return known, holding
    return known, None


async def _async_scheme_behind_a_refusal(coordinator) -> tuple[bool, str | None]:
    """Whether the illumination mode is known now, and the one holding the emitter.

    Asked when a path has just been refused outright, before that is remembered.
    The refusal may be the mode's and not the path's, the refresh that would
    otherwise say so has not run, and a path remembered as refused stays so
    until reload (review of #1274).

    One read, on a refusal only. A channel that reports no mode is not asked:
    nothing there can hold the emitter, and its refusals are learnt as they
    always were.

    Asked of every profile the write addresses. On a camera that switches
    between Day and Night by itself that is two, and either may be the one
    that was refused. An answer that leaves one out is not an answer.
    """
    row = coordinator.get_infrared_v2_row()
    if row is None:
        return True, None
    channel = coordinator.get_channel()
    prefix = "table.LightingScheme[{0}][".format(channel)
    if not any(key.startswith(prefix) for key in coordinator.data or {}):
        return True, None
    try:
        fresh = await coordinator.client.async_get_channel_lighting_scheme(channel)
    except Exception:  # pylint: disable=broad-except
        _LOGGER.debug(
            "Could not read channel %s's illumination mode after a refused write",
            channel,
            exc_info=True,
        )
        return False, None
    profiles = [row[0]]
    profiles += [other[0] for other in coordinator.get_infrared_other_v2_rows()]
    holding = [scheme_holding_infrared(fresh, channel, profile) for profile in profiles]
    known = all(
        fresh.get(prefix + "{0}].LightingMode".format(profile)) for profile in profiles
    )
    return known, next((scheme for scheme in holding if scheme), None)


def infrared_has_usable_row(coordinator) -> bool:
    """Whether the coordinator currently addresses a usable infrared row."""
    check = getattr(coordinator, "infrared_has_usable_row", None)
    if check is None:
        return True
    return check()


def infrared_transports(coordinator) -> list:
    """The write paths available for this channel, in the order to try them.

    v1 first, always: it is the table every working device uses today. v2 is
    appended only when the device serves a row there, and is reached only once v1
    has refused -- see `infrared_transport` in coordinator.py for why the rule is
    "what the device accepts" and not "what the device reports it has".

    Only v2 on a camera that switches between Day and Night by itself. v1 is one
    row there, and cannot reach both profiles. Nor can the check after it always
    tell: on a light already on, a new level written to a v1 row that drives
    nothing reads back `Manual` as asked, and v2 was never tried (#1230).
    With one row there, only where it is a declared emitter: a v2 write names a
    brightness bank, and a row without one declines it, so v1 has to stay.
    """
    if not infrared_has_usable_row(coordinator):
        return []
    if coordinator.get_infrared_other_v2_rows() or (
        getattr(coordinator, "_profile_switches_by_itself", False)
        and coordinator._declared_infrared_emitter() is True
        and coordinator.get_infrared_v2_row() is not None
    ):
        return [refusals.INFRARED_V2]
    paths = [refusals.INFRARED_V1]
    if coordinator.get_infrared_v2_row() is not None:
        paths.append(refusals.INFRARED_V2)
    return paths


def infrared_write_is_refused(coordinator) -> bool:
    """Whether every path available for this channel has been refused.

    Not just v1. A channel with a v2 row still has somewhere to go after v1 is
    refused, so reporting it as refused then would take the control away while a
    working path remained.
    """
    paths = infrared_transports(coordinator)
    return bool(paths) and all(refusals.is_refused(coordinator, path) for path in paths)


def _readback_is_fresh(coordinator, samples_before: int) -> bool:
    """Whether the completed refresh published a real Lighting_V2 reading.

    The check after a write compares what was asked against what the device
    reports, and that is only evidence when the reading is newer than the write.
    Three things give a reading that is not, and none of them shows in the data:

    * `_async_fetch_lighting_v2` catches a read failure and carries the previous
      table forward, deliberately, so one bad answer costs a stale value rather
      than the whole poll;
    * a refresh that fails outright leaves `data` exactly as it was;
    * a poll that did not want the table never read it.

    The coordinator counts the readings that really came from the device, so a
    count that has not moved means none of them was this one. Counted rather
    than timestamped because the question is "did one arrive", and a clock
    invites a tolerance nobody can choose correctly.

    The overall refresh must also succeed. A lighting read can increment the
    count before another branch fails, in which case Home Assistant keeps the
    previous data. That unpublished sample cannot validate the mode read from
    the old data, even though the count moved.

    Only meaningful where the check reads Lighting_V2. A channel whose mode
    comes from the v1 table is judged exactly as it always was, so no device
    that works today changes behaviour because of this.
    """
    return (
        coordinator.last_update_success
        and coordinator.lighting_v2_samples() > samples_before
    )


def _stored_level(coordinator, row: str, bank: str | None, otherwise: int):
    """The level this row holds now, or `otherwise` where it reports none."""
    held = coordinator.data.get(f"table.{row}.{bank}[0].Light")
    return otherwise if held in (None, "") else held


def _active_profile(coordinator) -> tuple:
    """Which profile the camera was last known to be on.

    Whether it switches between Day and Night by itself is part of the answer:
    a camera that starts to can go on naming the same profile.
    """
    return (
        coordinator.get_profile_mode(),
        getattr(coordinator, "_profile_switches_by_itself", False),
    )


async def _async_write_v2_rows(
    coordinator, mode: str, brightness: int, level_given: bool, known_row
) -> list:
    """Write the mode to every Lighting_V2 row this channel may be using.

    Answers the rows written, so that those are the ones checked.

    One row, except on a camera that switches between Day and Night by itself:
    see `get_infrared_other_v2_rows`. Each profile has its own level there, and
    @sdrapha's had Day at 100 and Night at 1 (#1230). So a press that named no
    level leaves each row the one it holds, and a press that named one sets both.

    `known_row` is the row held before anything was written. The reply that
    checked the v1 write may have left it out, and it is still the one to write.
    The caller has made sure the camera is still on the profile it belongs to.
    """
    channel = coordinator.get_channel()
    rows = [
        coordinator.get_infrared_v2_row() or known_row,
        *coordinator.get_infrared_other_v2_rows(),
    ]
    for profile, index, bank in rows:
        level = brightness
        if len(rows) > 1 and not level_given:
            level = _stored_level(
                coordinator,
                f"Lighting_V2[{channel}][{profile}][{index}]",
                bank,
                brightness,
            )
        await coordinator.client.async_set_lighting_v2_mode(
            channel, mode, level, profile, index, bank
        )
    return rows


def _rows_after_write(coordinator, rows: list, mode: str) -> str | None:
    """What the rows that were written say now: `mode`, or what disagrees.

    The rows themselves, remembered from before the write, and not found again
    in the new reply. A reply that leaves one out would otherwise be judged on
    the one it kept, and the one it left out may be the live one (review of
    #1279). None means no row disagrees and at least one is not there to ask.
    """
    channel = coordinator.get_channel()
    held = [
        coordinator.data.get(f"table.Lighting_V2[{channel}][{profile}][{index}].Mode")
        for profile, index, _bank in rows
    ]
    wrong = next((value for value in held if value and value != mode), None)
    if wrong is not None:
        return wrong
    return mode if all(held) else None


def _active_rows_hold(coordinator, mode: str) -> bool:
    """Whether every row the camera may be using now reports `mode`.

    For a camera that changed profile under a write. The rows written may agree
    and not be the ones in use any more, or not all of them.
    """
    row = coordinator.get_infrared_v2_row()
    if row is None:
        return (
            infrared_has_usable_row(coordinator)
            and coordinator.get_infrared_mode() == mode
        )
    rows = [row, *coordinator.get_infrared_other_v2_rows()]
    return _rows_after_write(coordinator, rows, mode) == mode


def forget_refused_infrared_writes(coordinator=None) -> None:
    """Drop what was learnt, so the device is asked again.

    Both paths, because a reload should re-ask the question from the top rather
    than leave a channel pinned to the fallback it learnt last time.
    """
    if coordinator is None:
        refusals.forget()
        return
    for path in (refusals.INFRARED_V1, refusals.INFRARED_V2):
        refusals.forget(coordinator, path)


async def async_write_infrared_mode(
    coordinator, mode: str, brightness: int, *, level_given: bool = True
) -> None:
    """Write one infrared mode and brightness, and raise if it did not take.

    `mode` is the device's own spelling: `Auto`, `Manual` or `Off`.

    `level_given` is whether somebody asked for `brightness`, as opposed to the
    caller filling it in for a change of mode. The number cannot say: turning
    the light off arrives here as 100, and a level asked for can equal the one
    already held. Only a camera with a level per profile treats them apart.

    Refreshes before checking, because the check is against what the device
    reports rather than what it was asked, and reads the *mode* rather than
    `is_on`: an ignored turn-off leaves a channel on `Auto`, which is not
    `Manual` either, so `is_on` would agree with the write that failed.

    The check runs per path rather than once at the end, because a device has two
    ways of saying no and only one of them raises. The second is to answer `OK`,
    store the value and leave the light alone, and a path that does that is
    remembered and stepped over exactly as an outright refusal is. The last
    remaining path is exempt: see the comment on that branch.

    A third way has no check that can catch it afterwards, so it is asked
    about first: under Smart Dual Light the write is stored, reads back as
    written, and the camera goes on deciding the emitter itself (#1094). See
    `SCHEMES_HOLDING_INFRARED`.

    It is asked again after each write, of the refresh that checks it. The
    first answer comes from the last poll, and a camera put into Smart Dual
    Light since then passes it. Where the refresh could not read the mode,
    the write is judged on its readback alone, as on a camera that reports no
    mode at all, but nothing is learnt against a path. And it is asked when a
    write is refused outright, which never reaches that refresh.
    """
    device = coordinator.get_device_name()
    channel = coordinator.get_channel()

    if not infrared_has_usable_row(coordinator):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="infrared_not_in_active_profile",
            translation_placeholders={"device": device},
        )

    if mode != "Auto":
        # `Manual` and `Off` are the two that were measured to do nothing.
        # `Auto` hands the emitter to the camera, which under this mode already
        # has it, so that write claims nothing false and is left alone.
        holding = await _async_scheme_holding_infrared(coordinator)
        if holding is not None:
            # Nothing is sent, and nothing is learnt about either path: the
            # tables are fine and would drive the emitter under another mode,
            # so a refusal recorded here would outlive its cause. Without this
            # the v1 write is found ignored and condemned, the v2 write reads
            # back as asked, and the press is reported as a success.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="infrared_held_by_lighting_scheme",
                translation_placeholders={
                    "device": device,
                    "wanted": mode,
                    "scheme": holding,
                },
            )

    untried = [
        path
        for path in infrared_transports(coordinator)
        if not refusals.is_refused(coordinator, path)
    ]
    if not untried:
        # Nothing is sent. Every path this channel has was refused, and a second
        # identical request is a round trip to hear the same answer.
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="infrared_write_already_refused",
            translation_placeholders={"device": device},
        )

    # Held from before the first write, because the reply that checks one can
    # leave the row out.
    known_row = coordinator.get_infrared_v2_row()
    known_profile = _active_profile(coordinator)
    mode_was_known = bool(coordinator.get_infrared_mode())
    last = None
    reported = None
    for position, path in enumerate(untried):
        # What the warnings below may promise. None means this is the last path
        # there is, so a refusal here really does end the control.
        instead = untried[position + 1] if position + 1 < len(untried) else None
        rows = []
        written_on = _active_profile(coordinator)
        if (
            path == refusals.INFRARED_V2
            and written_on != known_profile
            and coordinator.get_infrared_v2_row() is None
        ):
            # Not a reply that left the row out: the camera has moved to a
            # profile with no infrared row, and `known_row` is in the one it
            # left. Asked here so that a poll during a refused write counts too.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="infrared_profile_changed",
                translation_placeholders={"device": device, "wanted": mode},
            )
        try:
            if path == refusals.INFRARED_V2:
                rows = await _async_write_v2_rows(
                    coordinator, mode, brightness, level_given, known_row
                )
            else:
                await coordinator.client.async_set_lighting_v1_mode(
                    channel,
                    mode,
                    brightness,
                    coordinator.get_infrared_profile(),
                    coordinator.get_infrared_bank(),
                )
        except WRITE_FAILED as err:
            last = err
            if refusals.refusal_is_outright(err):
                known, holding = await _async_scheme_behind_a_refusal(coordinator)
                if mode != "Auto" and holding is not None:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="infrared_taken_by_lighting_scheme",
                        translation_placeholders={
                            "device": device,
                            "wanted": mode,
                            "scheme": holding,
                        },
                    ) from err
                if known and holding is None:
                    # Learnt, and the next path is tried in the same press rather
                    # than making the user click again to discover the fallback.
                    refusals.remember(
                        coordinator,
                        path,
                        dahua_utils.describe_write_refusal(err),
                        instead=instead,
                    )
                continue
            # Not a refusal -- a timeout or a dropped connection says nothing
            # about whether this path works, so do not burn the fallback on it.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="infrared_write_refused",
                translation_placeholders={
                    "device": device,
                    "reason": dahua_utils.describe_write_refusal(err),
                },
            ) from err

        # Only where the check will read Lighting_V2, because that is the only
        # reading whose freshness this can establish, and asking a question
        # whose answer is never used is how a coordinator ends up required to
        # answer it.
        reads_v2 = coordinator.infrared_reads_lighting_v2()
        samples_before = coordinator.lighting_v2_samples() if reads_v2 else 0
        await coordinator.async_refresh()
        missing = False
        if len(rows) > 1:
            reported = _rows_after_write(coordinator, rows, mode)
            missing = reported is None
        else:
            reported = coordinator.get_infrared_mode()
            # The row the light follows was there and is not, or says nothing.
            # v1 agreeing with what was just written to it is not an answer.
            missing = known_row is not None and (
                not reported or coordinator.get_infrared_v2_row() is None
            )

        # Before the readback is believed in either direction. Under Smart Dual
        # Light a match does not mean the light moved, and a mismatch does not
        # mean this path is broken. Only a current reading may refuse: an old
        # `AIMode` would otherwise be held against somebody who has just left it.
        scheme_is_known, holding = _refreshed_schemes(coordinator, rows)
        if mode != "Auto" and holding is not None:
            if len(rows) > 1:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="infrared_profile_held_by_lighting_scheme",
                    translation_placeholders={
                        "device": device,
                        "wanted": mode,
                        "scheme": holding,
                    },
                )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="infrared_taken_by_lighting_scheme",
                translation_placeholders={
                    "device": device,
                    "wanted": mode,
                    "scheme": holding,
                },
            )

        moved = _active_profile(coordinator) != written_on
        if moved and instead is not None:
            # What was read is another profile's row, which says nothing about
            # the write, for or against. Nothing is learnt, and the next path is
            # tried on the profile the camera is on now.
            continue
        if moved:
            if _active_rows_hold(coordinator, mode):
                return
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="infrared_profile_changed",
                translation_placeholders={"device": device, "wanted": mode},
            )

        if not missing and (not reported or reported == mode):
            # Empty means no Lighting row for this channel at all, so there is
            # nothing to compare against, and raising would put an error on
            # every press for a device this entity should not exist on.
            return

        if reads_v2 and not _readback_is_fresh(coordinator, samples_before):
            # The reading that disagrees with the write may predate it, so it is
            # not evidence about this path. The poll carries the previous
            # Lighting_V2 table when its read fails, and leaves `data` alone
            # entirely when the whole refresh fails; neither is distinguishable
            # from a real answer in the data itself.
            #
            # Nothing is learnt, and nothing is raised. A check that could not
            # run has not found a fault, and "it still reports Off" would be
            # quoting a reading the device never gave. Learning here condemned a
            # working v1 because its verification read timed out, and a refused
            # v2 behind it then blocked the control until reload.
            #
            # The remaining paths are still tried, because the write may really
            # have been ignored and the user asked for the light.
            _LOGGER.debug(
                "%s could not confirm %s mode %s on channel %s against a fresh "
                "reading, so nothing is learnt about that path",
                device,
                path,
                mode,
                channel,
            )
            if instead is None:
                return
            continue

        if missing and instead is not None:
            # Nothing is learnt: the path may have worked. The next one is tried
            # because it may equally not have.
            continue

        if missing and not mode_was_known:
            # A row that never reports its mode has nothing to be checked by.
            return

        if missing:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="infrared_write_unconfirmed",
                translation_placeholders={"device": device, "wanted": mode},
            )

        if instead is None:
            # The last path there is. Nothing is learnt here: a write can be
            # ignored for a reason that does not last, and marking the only
            # remaining path refused would take the control away on the strength
            # of a single press. Say so instead.
            break

        # Accepted, and nothing moved. That is the device saying no in the other
        # voice it has, so it is remembered exactly as an outright refusal is and
        # the next path is tried in the same press. Measured on the
        # IPC-T5442TM-AS-6mm in #647, whose v1 table stores the mode, answers
        # `OK` and drives nothing, while its v2 row drives the emitter.
        _LOGGER.debug(
            "%s accepted %s mode %s on channel %s and still reports %s, trying %s",
            device,
            path,
            mode,
            channel,
            reported,
            instead,
        )
        if scheme_is_known and holding is None:
            # Not while the camera has the emitter, which `Auto` can reach, nor
            # when the mode could not be read: the path may work under another
            # mode, and this would outlast the one it was tried under.
            refusals.remember(coordinator, path, ACCEPTED_AND_IGNORED, instead=instead)
    else:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="infrared_write_refused",
            translation_placeholders={
                "device": device,
                "reason": dahua_utils.describe_write_refusal(last),
            },
        ) from last

    _LOGGER.debug(
        "%s accepted Lighting mode %s on channel %s and still reports %s",
        device,
        mode,
        channel,
        reported,
    )
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="infrared_write_ignored",
        translation_placeholders={
            "device": device,
            "wanted": mode,
            "reported": reported,
        },
    )
