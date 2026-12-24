"""
Illuminator for for Dahua cameras that have white light illuminators.

See https://developers.home-assistant.io/docs/core/entity/light
"""

import asyncio
import logging

import aiohttp

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    LightEntity,
    LightEntityFeature,
    ColorMode,
)

from . import (
    DahuaDataUpdateCoordinator,
    dahua_utils,
    entry_coordinators,
    scheme_blocking_white_light,
)
from .entity import DahuaBaseEntity
from .late import async_add_and_keep_watching
from .client import SECURITY_LIGHT_TYPE
from .illuminator_restore import override_store_key
from .infrared import async_write_infrared_mode, infrared_has_usable_row

_LOGGER = logging.getLogger(__name__)


# One at a time, because every toggle is a write to the device and these devices are measurably intolerant of
# concurrent requests: MAX_CONCURRENT_REQUESTS_PER_HOST is 2 for the same reason,
# and the login storms behind #577 and #603 are what happens without it. A
# coordinator does not help here, since it only centralises inbound reads and
# leaves outbound actions uncontrolled.
PARALLEL_UPDATES = 1


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    """Setup light platform."""

    async def build(coordinator):
        """Which lights this channel warrants, as the device answers today.

        Called again when a capability turns up on a later poll, so a camera
        whose infrared probe timed out at setup gets its light when the device
        finally answers rather than at the next reload (#1057).
        """
        entities = []
        if coordinator.supports_infrared_light():
            entities.append(DahuaInfraredLight(coordinator, entry))

        if coordinator.supports_illuminator():
            entities.append(DahuaIlluminator(coordinator, entry))

        if coordinator.is_flood_light():
            entities.append(FloodLight(coordinator, entry))

        # The rule lives on the coordinator because the poll needs the same answer to decide
        # whether to fetch the status this entity reads. The Amcrest doorbell exclusion is
        # part of it: its Security Light is a select built in select.py.
        if coordinator.creates_security_light_entity():
            entities.append(
                DahuaSecurityLight(
                    coordinator,
                    entry,
                    translation_key=(
                        "warning_light"
                        if coordinator.uses_recorder_deterrence()
                        else "security_light"
                    ),
                )
            )

        if coordinator.is_amcrest_doorbell():
            entities.append(AmcrestRingLight(coordinator, entry))

        return entities

    await async_add_and_keep_watching(
        hass, entry, build, async_add_entities, entry_coordinators
    )


class DahuaInfraredLight(DahuaBaseEntity, LightEntity):
    """Representation of a Dahua infrared light (for cameras that have them)"""

    _attr_translation_key = "infrared"

    def __init__(self, coordinator: DahuaDataUpdateCoordinator, entry):
        super().__init__(coordinator, entry)
        self._coordinator = coordinator

    @property
    def unique_id(self):
        """
        A unique identifier for this entity. Needs to be unique within a platform (ie light.hue). Should not be configurable by the user or be changeable
        see https://developers.home-assistant.io/docs/entity_registry_index/#unique-id-requirements
        """
        return self._coordinator.get_serial_number() + "_infrared"

    @property
    def available(self) -> bool:
        """Unavailable while the active profile has no infrared emitter row."""
        return super().available and infrared_has_usable_row(self._coordinator)

    @property
    def is_on(self):
        """Return true if the light is on"""
        return self._coordinator.is_infrared_light_on()

    @property
    def _has_brightness(self) -> bool:
        """Whether this device's infrared emitter has a brightness to set.

        A doorbell's Lighting row is Mode only, with no brightness bank, so
        get_infrared_bank reports None (#963). There is nothing to dim, and
        advertising a slider that drives nothing is #966.
        """
        return self._coordinator.get_infrared_bank() is not None

    @property
    def brightness(self):
        """Return the brightness of this light between 0..255 inclusive, or None
        when the device has no brightness to report."""
        if not self._has_brightness:
            return None
        return self._coordinator.get_infrared_brightness()

    @property
    def color_mode(self) -> ColorMode | str | None:
        """Return the color mode of the light.

        On/off on a device with no brightness bank, dimmable otherwise, so Home
        Assistant draws a slider only where there is something to set.
        """
        return ColorMode.BRIGHTNESS if self._has_brightness else ColorMode.ONOFF

    @property
    def supported_color_modes(self) -> set[str]:
        """Flag supported color modes."""
        return {self.color_mode}

    @property
    def supported_features(self):
        """Flag supported features."""
        return LightEntityFeature.EFFECT

    @property
    def should_poll(self):
        """Don't poll."""
        return False

    @property
    def extra_state_attributes(self):
        """The mode and the level the device reports, whatever the state is.

        Home Assistant only publishes `brightness` while a light is on, and this
        light is on only when the mode is `Manual`. So on a camera left at `Auto`
        -- which is what they ship as, and what thirteen of fifteen channels on a
        DHI-NVR5464-16P-EI report -- the entity reads off with no brightness, and
        there was no way to see either the level the camera is using or that it
        is on `Auto` rather than `Off`.

        `mode` is passed through as the device spells it, including a mode the
        device chose that this integration never writes.
        """
        # Merged into the base's rather than returned alone. DahuaBaseEntity
        # supplies `id` and `integration` here, and replacing the dict dropped
        # both from every infrared light -- the shape of bug that reads as a
        # working feature until somebody's template stops resolving.
        return {
            **(super().extra_state_attributes or {}),
            "mode": self._coordinator.get_infrared_mode() or None,
            "brightness_level": self._coordinator.get_infrared_level(),
        }

    async def _async_write_mode(self, enabled: bool, **kwargs) -> None:
        """Turning this light on means Manual, and off means Off.

        `Auto` is not reachable from a light entity, which is what the mode
        select is for.
        """
        await async_write_infrared_mode(
            self._coordinator,
            "Manual" if enabled else "Off",
            dahua_utils.hass_brightness_to_dahua_brightness(
                kwargs.get(ATTR_BRIGHTNESS)
            ),
            level_given=kwargs.get(ATTR_BRIGHTNESS) is not None,
        )

    async def async_turn_on(self, **kwargs):
        """Turn the light on with the current brightness"""
        await self._async_write_mode(True, **kwargs)

    async def async_turn_off(self, **kwargs):
        """Turn the light off"""
        await self._async_write_mode(False, **kwargs)


def _stored_override(scheme_restore, light_restore) -> dict:
    """One row's original state, in the shape the Store keeps it."""
    scheme_channel, scheme_profile, previous_scheme = scheme_restore
    channel, profile_mode, index, field, old_mode, old_brightness = light_restore
    return {
        "scheme_channel": scheme_channel,
        "scheme_profile": scheme_profile,
        "previous_scheme": previous_scheme,
        "channel": channel,
        "profile_mode": profile_mode,
        "index": index,
        "field": field,
        "old_mode": old_mode,
        "old_brightness": old_brightness,
    }


def _loaded_override(data: dict) -> tuple:
    """`_stored_override` read back, as (scheme_restore, light_restore)."""
    previous_scheme = data["previous_scheme"]
    if previous_scheme is not None:
        previous_scheme = str(previous_scheme)
    return (
        (int(data["scheme_channel"]), str(data["scheme_profile"]), previous_scheme),
        (
            int(data["channel"]),
            str(data["profile_mode"]),
            int(data["index"]),
            str(data["field"]),
            data.get("old_mode"),
            data.get("old_brightness"),
        ),
    )


class DahuaIlluminator(DahuaBaseEntity, LightEntity):
    """Physical Dahua white-light illuminator.

    On a camera that switches between Day and Night by itself the light is two
    rows, one per profile, and either may be the live one (#647). Both are
    written, and each has its own original state to be put back. The first is in
    `_scheme_restore` and `_light_restore`, as on every camera, and the second
    in `_other_restore`.
    """

    _attr_translation_key = "illuminator"

    # Class level, not only set in __init__, because the tests here build this
    # entity with object.__new__ and set the handful of attributes each one needs.
    # A default on the class is one place rather than a getattr at every read.
    _scheme_unreadable = False
    _scheme_fallback = False
    # (scheme_restore, light_restore) for the second row, where there is one.
    _other_restore = None
    # Set while saved state is being put back, and left set when that failed
    # partway. What is on the camera then is ours, so a poll must not take it
    # for somebody else's change, and the next OFF has to finish it.
    _restore_unfinished = False

    def __init__(self, coordinator: DahuaDataUpdateCoordinator, entry):
        super().__init__(coordinator, entry)
        self._coordinator = coordinator
        self._scheme_unreadable = False
        # Set once a plain Lighting_V2 CGI write is refused with 400 on a
        # camera whose Lighting_V2 table is read-only over CGI (some OEM
        # firmware, e.g. Intelbras VIPW-1300). From then on this entity drives
        # the white light through the two-table LightingScheme path instead of
        # the CGI path, without a model list (#994).
        self._scheme_fallback = False
        self._entry = entry
        self._restore_store = None

        # (channel, profile, previous LightingScheme)
        self._scheme_restore = None

        # (channel, profile, index, field, old_mode, old_brightness)
        self._light_restore = None
        self._other_restore = None

        # Lighting_V2.Mode alone cannot tell us whether the physical
        # emitter is active while Smart Dual Light/AIMode is in use.
        self._manual_on = False

        # Last host reboot generation this entity has already seen.
        self._seen_reboot_generation = 0
        self._reboot_recovery_task = None

        # HA manual illuminator brightness is independent from the
        # camera's Smart Dual Light / Self-adaptive brightness.
        #
        # Default HA manual illuminator brightness. The most recently
        # requested brightness is preserved while the entity remains loaded
        # and may also be recovered from persistent state.
        self._last_brightness = 255

    @property
    def unique_id(self):
        """
        A unique identifier for this entity. Needs to be unique within a platform (ie light.hue). Should not be configurable by the user or be changeable
        see https://developers.home-assistant.io/docs/entity_registry_index/#unique-id-requirements
        """
        return self._coordinator.get_serial_number() + "_illuminator"

    @property
    def is_on(self):
        """Return true if the light is on"""
        return self._manual_on

    @property
    def brightness(self):
        """Return the brightness of this light between 0..255 inclusive"""
        return self._last_brightness

    @property
    def color_mode(self) -> ColorMode | str | None:
        """Return the color mode of the light."""
        return ColorMode.BRIGHTNESS

    @property
    def supported_color_modes(self) -> set[str]:
        """Flag supported color modes."""
        return {self.color_mode}

    @property
    def should_poll(self):
        """Don't poll."""
        return False

    async def async_added_to_hass(self):
        """Restore a lighting override left behind by an HA restart."""
        await super().async_added_to_hass()

        # A channel snapshot surviving a restart means a recorder channel may be
        # stranded in WhiteMode while HA shows this light off. OFF restores the
        # saved tables and is a no-op when nothing was owned, so running it
        # unconditionally here is safe (#959, the #983 restart lesson).
        if self._coordinator.uses_channel_scoped_illuminator():
            try:
                await self._coordinator.client.async_force_channel_scoped_white_light(
                    self._coordinator.get_channel(), False, 0
                )
            except Exception:  # pylint: disable=broad-except
                _LOGGER.warning(
                    "Dahua Illuminator: channel-scoped startup restore failed",
                    exc_info=True,
                )

        self._restore_store = Store(
            self.hass,
            1,
            override_store_key(self._entry.entry_id, self.unique_id),
        )

        try:
            await self._recover_persisted_override()
        except Exception:
            # Never destroy the saved snapshot when recovery fails.
            # It may still be required on the next restart.
            _LOGGER.warning(
                "Dahua Illuminator: startup restore recovery failed",
                exc_info=True,
            )

        # Whatever generation exists at entity startup is the baseline.
        # Only a later coordinator poll with a newer generation represents
        # a reboot that happened while this entity was alive.
        self._seen_reboot_generation = self._coordinator.get_camera_reboot_generation()

    @callback
    def _handle_coordinator_update(self):
        """React to camera reboot and external illuminator changes."""

        generation = self._coordinator.get_camera_reboot_generation()
        reboot_pending = False

        if generation > self._seen_reboot_generation:
            previous_generation = self._seen_reboot_generation

            _LOGGER.debug(
                "Dahua Illuminator: coordinator reported host reboot "
                "generation %s -> %s",
                previous_generation,
                generation,
            )

            if not self._manual_on:
                # No HA override is active, so there is nothing to recover.
                self._seen_reboot_generation = generation
            else:
                # A reboot can temporarily make the camera state differ from
                # our expected override. Do not mistake that for an external
                # configuration change; reboot recovery owns this update.
                reboot_pending = True

                if (
                    self._reboot_recovery_task is None
                    or self._reboot_recovery_task.done()
                ):
                    self._reboot_recovery_task = self.hass.async_create_background_task(
                        self._async_handle_camera_reboot(generation),
                        f"dahua_illuminator_reboot_recovery_{self.unique_id}",
                    )

        if self._manual_on and not reboot_pending:
            if self._rows_changed_outside():
                task = getattr(self, "_external_change_task", None)

                if task is None or task.done():
                    self._external_change_task = self.hass.async_create_background_task(
                        self._async_release_externally_changed_override(),
                        f"dahua_illuminator_external_change_{self.unique_id}",
                    )

        super()._handle_coordinator_update()

    async def _async_handle_camera_reboot(self, generation: int):
        """Restore an active persistent CGI override after camera reboot."""

        try:
            _LOGGER.info(
                "Dahua Illuminator: camera reboot detected by coordinator; "
                "recovering persistent override"
            )

            async with self._one_at_a_time():
                recovered = await self._recover_persisted_override()
                if recovered:
                    # In the same turn, or a press waiting for this one would
                    # have its own override forgotten.
                    self._reset_override_state()

            if not recovered:
                _LOGGER.warning(
                    "Dahua Illuminator: camera reboot detected, but "
                    "persistent override could not be safely recovered; "
                    "preserving HA restore state"
                )
                return

            # Consume this reboot generation only after recovery succeeded.
            # If recovery fails, the next coordinator update will retry it.
            self._seen_reboot_generation = max(
                self._seen_reboot_generation,
                generation,
            )

            self.async_write_ha_state()

        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.warning(
                "Dahua Illuminator: failed to recover override " "after camera reboot",
                exc_info=True,
            )
        finally:
            self._reboot_recovery_task = None

    async def _persist_current_restore_snapshot(self):
        """Persist original camera state before applying a CGI override."""

        if self._restore_store is None:
            raise RuntimeError("Illuminator restore Store is not initialized")

        if self._scheme_restore is None or self._light_restore is None:
            raise RuntimeError(
                "Cannot apply illuminator override without complete restore state"
            )

        _scheme_channel, _scheme_profile, previous_scheme = self._scheme_restore
        *_row, old_mode, old_brightness = self._light_restore

        data = {
            "active": True,
            "phase": "override",
            **_stored_override(self._scheme_restore, self._light_restore),
            "ha_brightness": self._last_brightness,
            "override_brightness": (
                dahua_utils.hass_brightness_to_dahua_brightness(self._last_brightness)
            ),
        }

        # A key of its own rather than a list of rows, so a snapshot written by
        # an earlier version, and one read by it, still mean what they did.
        if self._other_restore is not None:
            data["other"] = _stored_override(*self._other_restore)

        # IMPORTANT:
        # Save BEFORE writing WhiteMode to the camera.
        await self._restore_store.async_save(data)

        _LOGGER.debug(
            "Dahua Illuminator: persisted restore snapshot "
            "(scheme=%s mode=%s brightness=%s)",
            previous_scheme,
            old_mode,
            old_brightness,
        )

    async def _clear_persisted_restore_snapshot(self):
        """Remove the saved override snapshot after a successful restore."""

        if self._restore_store is not None:
            await self._restore_store.async_remove()

        self._reset_override_state()

    def _reset_override_state(self):
        """Release in-memory ownership only after persistent cleanup succeeds."""
        self._manual_on = False
        self._scheme_restore = None
        self._light_restore = None
        self._other_restore = None
        self._restore_unfinished = False

    def _one_at_a_time(self) -> asyncio.Lock:
        """Held by everything that changes what HA has overridden.

        A press is not the only one. A poll that finds one row changed by
        somebody puts the other back, and a reboot puts both back, each in a
        task of its own. Let in between the requests of a press, those restored
        one row and dropped the saved state of both, leaving a light on that
        this entity showed as off.

        The channel's own lock, because `dahua.set_illuminator_mode` writes the
        same rows and is not this entity.
        """
        return self._coordinator.illuminator_lock()

    def _owned_rows(self) -> list:
        """(scheme_restore, light_restore) for every row HA has overridden."""
        if self._light_restore is None:
            return []
        rows = [(self._scheme_restore, self._light_restore)]
        if self._other_restore is not None:
            rows.append(self._other_restore)
        return rows

    async def _keep_only(self, rows: list):
        """Let go of every row but these, on disk as well as in memory.

        On disk too, and first: once the phase is "restoring" a restart puts
        back every row the snapshot names, without asking whose it is.
        """
        if len(rows) == len(self._owned_rows()):
            return
        self._scheme_restore, self._light_restore = rows[0]
        self._other_restore = rows[1] if len(rows) > 1 else None
        await self._persist_current_restore_snapshot()

    async def _put_back(self, rows: list):
        """Restore these rows and then let go of them."""
        await self._mark_persisted_restore_phase()
        self._restore_unfinished = True
        for scheme_restore, light_restore in rows:
            await self._restore_camera_lighting(scheme_restore, light_restore)
        # Only after every camera write succeeded.
        await self._clear_persisted_restore_snapshot()

    async def _mark_persisted_restore_phase(self, data=None):
        """Mark that HA has started restoring its saved camera state."""

        if self._restore_store is None:
            raise RuntimeError("Illuminator restore Store is not initialized")

        if data is None:
            data = await self._restore_store.async_load()

        if not isinstance(data, dict) or not data.get("active"):
            raise RuntimeError("Illuminator restore snapshot is missing")

        data["phase"] = "restoring"
        if data.get("other") is not None:
            data["other"] = {**data["other"], "phase": "restoring"}
        await self._restore_store.async_save(data)

    def _override_matches(self, mode, brightness):
        """Compare a known WhiteLight mode with HA's last manual override."""
        if mode != "Manual":
            return False

        # Missing or unusable brightness is not evidence of external takeover.
        try:
            expected = dahua_utils.hass_brightness_to_dahua_brightness(
                self._last_brightness
            )
            return int(brightness) == expected
        except (TypeError, ValueError):
            return True

    def _rows_changed_outside(self) -> bool:
        """Whether the last poll shows a row of ours set to something else."""
        if self._restore_unfinished:
            return False
        return any(
            self._current_override_matches_coordinator_data(light_restore) is False
            for _scheme_restore, light_restore in self._owned_rows()
        )

    def _current_override_matches_coordinator_data(self, light_restore=None):
        """Return None when the coordinator has no usable WhiteLight mode."""
        light_restore = light_restore or self._light_restore
        if light_restore is None:
            return None

        channel, profile, index, field, *_ = light_restore
        base = f"table.Lighting_V2[{channel}][{profile}][{index}]"
        mode = self._coordinator.data.get(f"{base}.Mode")
        if mode is None:
            return None

        return self._override_matches(
            mode, self._coordinator.data.get(f"{base}.{field}[0].Light")
        )

    async def _live_override_matches_camera(self, scheme_restore, light_restore):
        """Check fresh camera state before OFF; never use a cached snapshot."""
        channel, profile, index, *_ = light_restore
        mode, _field, brightness = (
            await self._coordinator.client.async_get_lighting_v2_live_state(
                channel, profile, index
            )
        )
        if not self._override_matches(mode, brightness):
            return False

        if scheme_restore is not None and scheme_restore[2] is not None:
            scheme_channel, scheme_profile, previous_scheme = scheme_restore
            current_scheme = (
                await self._coordinator.client.async_get_lighting_scheme_mode(
                    scheme_channel, scheme_profile
                )
            )
            # Some cameras revert WhiteMode themselves while the HA Manual
            # override remains active. A third mode is an external change.
            if current_scheme not in ("WhiteMode", previous_scheme):
                return False

        return True

    async def _async_release_externally_changed_override(self):
        """Release HA ownership after another control path changes the light."""
        async with self._one_at_a_time():
            await self._async_release_what_changed()

    async def _async_release_what_changed(self):
        """Judge the rows again, now that nothing else is changing them."""

        try:
            if not self._manual_on:
                return

            # Re-check after the task gets CPU time. The camera may already
            # have changed again.
            if not self._rows_changed_outside():
                return

            # Asked of the camera as well as the poll, as OFF does, because this
            # is about to write to it.
            still_ours = [
                row
                for row in self._owned_rows()
                if self._current_override_matches_coordinator_data(row[1]) is not False
                and await self._live_override_matches_camera(*row)
            ]

            _LOGGER.info(
                "Dahua Illuminator: camera WhiteLight configuration changed "
                "outside the HA light entity; releasing the saved override "
                "without restoring the old camera state"
            )

            # Respect the new external configuration exactly as it is.
            # In particular, do not restore the state saved before HA ON.
            #
            # The other profile's row nobody touched, though. Left on Manual it
            # would switch the light on at the next dusk or dawn, with this
            # entity showing off.
            if still_ours:
                await self._keep_only(still_ours)
                await self._put_back(still_ours)
            else:
                await self._clear_persisted_restore_snapshot()

            self.async_write_ha_state()

        except asyncio.CancelledError:
            raise
        except Exception:
            # If Store cleanup fails, retain ownership state so a future
            # coordinator update can retry rather than losing recovery data.
            _LOGGER.warning(
                "Dahua Illuminator: failed to release externally changed " "override",
                exc_info=True,
            )
        finally:
            self._external_change_task = None

    async def _recover_persisted_override(self) -> bool:
        """Recover an unfinished CGI override.

        Return True when recovery is complete, when the original state was
        already restored, or when an external change has superseded HA's
        override. Return False when recovery cannot be performed safely.
        """

        if self._restore_store is None:
            return False

        data = await self._restore_store.async_load()

        if not isinstance(data, dict) or not data.get("active"):
            return False

        try:
            phase = str(data.get("phase", "override"))

            rows = [(*_loaded_override(data), phase)]
            other = data.get("other")
            if other is not None:
                rows.append((*_loaded_override(other), str(other.get("phase", phase))))

            for *_row, phase in rows:
                if phase not in ("override", "restoring"):
                    raise ValueError(f"unknown restore phase: {phase}")

            saved_ha_brightness = data.get("ha_brightness")
            if isinstance(saved_ha_brightness, int):
                self._last_brightness = saved_ha_brightness

            override_brightness = data.get("override_brightness")

            if override_brightness is None and isinstance(saved_ha_brightness, int):
                override_brightness = dahua_utils.hass_brightness_to_dahua_brightness(
                    saved_ha_brightness
                )

            if override_brightness is not None:
                override_brightness = int(override_brightness)

        except (KeyError, TypeError, ValueError):
            _LOGGER.warning(
                "Dahua Illuminator: invalid persisted restore snapshot; "
                "leaving it untouched"
            )
            return False

        to_restore = []
        unknown = []
        for row in rows:
            verdict = await self._judge_persisted_row(*row, override_brightness)
            if verdict == "restore":
                to_restore.append((*row[:2], "restoring"))
            elif verdict == "unknown":
                unknown.append(row)

        if to_restore:
            # Once restore writes begin, a crash/restart must continue recovery
            # rather than mistaking our own intermediate Off/InfraredMode state
            # for an external camera change. Only for the rows being written: a
            # row in that phase is put back without asking whose it is.
            await self._restore_store.async_save(
                self._snapshot_of(data, to_restore + unknown)
            )
            for scheme_restore, light_restore, _phase in to_restore:
                await self._restore_camera_lighting(scheme_restore, light_restore)

        if unknown:
            # Kept as it was, for the next start to judge again.
            if len(unknown) < len(rows):
                await self._restore_store.async_save(self._snapshot_of(data, unknown))
            return False

        # Only clear persistent state after every camera write succeeded.
        await self._clear_persisted_restore_snapshot()

        if to_restore:
            _LOGGER.info(
                "Dahua Illuminator: persisted override recovery complete; "
                "original camera lighting configuration restored"
            )

        return True

    @staticmethod
    def _snapshot_of(data: dict, rows: list) -> dict:
        """This snapshot, holding these (scheme, light, phase) rows only."""
        first, *rest = [
            {**_stored_override(scheme, light), "phase": phase}
            for scheme, light, phase in rows
        ]
        data = {**data, **first}
        data.pop("other", None)
        if rest:
            data["other"] = rest[0]
        return data

    async def _judge_persisted_row(
        self, scheme_restore, light_restore, phase, override_brightness
    ) -> str:
        """What recovery should do with one saved row.

        "done" when it needs nothing, because it is already back or because
        somebody has changed it since; "restore" when it is still ours; and
        "unknown" when that cannot be told.
        """
        scheme_channel, scheme_profile, previous_scheme = scheme_restore
        channel, profile_mode, index, _field, old_mode, old_brightness = light_restore

        current_scheme = (
            None
            if previous_scheme is None
            else (
                await self._coordinator.client.async_get_lighting_scheme_mode(
                    scheme_channel,
                    scheme_profile,
                )
            )
        )

        (
            current_mode,
            _current_field,
            current_brightness,
        ) = await self._coordinator.client.async_get_lighting_v2_live_state(
            channel,
            profile_mode,
            index,
        )

        light_restored = current_mode == old_mode and (
            old_brightness is None or current_brightness == old_brightness
        )

        # Both parts are already back to the saved original state.
        if current_scheme == previous_scheme and light_restored:
            _LOGGER.info(
                "Dahua Illuminator: persisted override already restored "
                "(LightingScheme=%s profile=%s)",
                previous_scheme,
                profile_mode,
            )
            return "done"

        # While phase=override, HA only owns the camera state if the
        # WhiteLight row still looks like the Manual override HA wrote.
        #
        # If a service, Web UI, or another client changed it to Auto/Off or
        # changed Manual brightness, that newer configuration wins. Do not
        # restore the older snapshot over it.
        if phase == "override":
            brightness_still_owned = (
                override_brightness is None
                or current_brightness is None
                or current_brightness == override_brightness
            )

            if current_mode != "Manual" or not brightness_still_owned:
                _LOGGER.info(
                    "Dahua Illuminator: persisted override was superseded "
                    "by an external camera change "
                    "(profile=%s mode=%s brightness=%s); preserving the current "
                    "camera configuration",
                    profile_mode,
                    current_mode,
                    current_brightness,
                )
                return "done"

        # WhiteMode is the state HA deliberately writes. Some tested cameras
        # may later report the saved scheme again while the Manual WhiteLight
        # override remains active, so that state is also safe to restore.
        # During restore, InfraredMode is also our own intermediate write.
        # Any other scheme may represent an unrelated external change.
        if (
            current_scheme != "WhiteMode"
            and current_scheme != previous_scheme
            and not (phase == "restoring" and current_scheme == "InfraredMode")
        ):
            _LOGGER.warning(
                "Dahua Illuminator: saved override exists, but current "
                "LightingScheme=%s is neither WhiteMode nor the saved "
                "LightingScheme=%s; not changing camera configuration "
                "automatically",
                current_scheme,
                previous_scheme,
            )
            return "unknown"

        _LOGGER.info(
            "Dahua Illuminator: recovering persisted CGI override; "
            "restoring LightingScheme=%s on profile %s",
            previous_scheme,
            profile_mode,
        )
        return "restore"

    async def _restore_camera_lighting(
        self,
        scheme_restore,
        light_restore,
    ):
        """Restore the camera lighting state saved before the HA override."""

        if light_restore is not None:
            (
                channel,
                profile_mode,
                index,
                field,
                old_mode,
                old_brightness,
            ) = light_restore
        else:
            channel = self._coordinator.get_channel()
            profile_mode = self._coordinator.get_profile_mode()
            index = self._coordinator.get_illuminator_index()
            field = self._coordinator.get_illuminator_bank()
            old_mode = None
            old_brightness = None

        # Explicitly release the physical white emitter first.
        await self._coordinator.client.async_set_lighting_v2_raw(
            channel,
            profile_mode,
            index,
            "Off",
            field,
        )

        _LOGGER.debug(
            "Dahua Illuminator: forced WhiteLight Off " "(channel=%s profile=%s)",
            channel,
            profile_mode,
        )

        if scheme_restore is None:
            return

        (
            scheme_channel,
            scheme_profile,
            previous_scheme,
        ) = scheme_restore

        if previous_scheme is None:
            # Ordinary white-light cameras have no emitter-selection scheme.
            # Restoring a Manual baseline would switch the light back on.
            # Keep OFF semantics while restoring its saved brightness.
            if old_brightness is not None:
                await self._coordinator.client.async_set_lighting_v2_raw(
                    channel, profile_mode, index, "Off", field, old_brightness
                )
            return

        # Restore Manual/Auto WhiteLight state behind InfraredMode so the
        # physical white emitter does not immediately turn back on.
        if old_mode:
            if old_mode != "Off":
                await self._coordinator.client.async_set_lighting_scheme(
                    scheme_channel,
                    scheme_profile,
                    "InfraredMode",
                )

                _LOGGER.debug(
                    "Dahua Illuminator: temporary InfraredMode "
                    "for safe WhiteLight restore "
                    "(channel=%s profile=%s)",
                    scheme_channel,
                    scheme_profile,
                )

            # Restore the complete original row even when Mode was Off.
            # The brightness value is still part of the saved camera config.
            await self._coordinator.client.async_set_lighting_v2_raw(
                channel,
                profile_mode,
                index,
                old_mode,
                field,
                old_brightness,
            )

            _LOGGER.debug(
                "Dahua Illuminator: restored WhiteLight "
                "Mode=%s brightness=%s "
                "(channel=%s profile=%s field=%s)",
                old_mode,
                old_brightness,
                channel,
                profile_mode,
                field,
            )

        await self._coordinator.client.async_set_lighting_scheme(
            scheme_channel,
            scheme_profile,
            previous_scheme,
        )

        _LOGGER.debug(
            "Dahua Illuminator: restored LightingScheme %s " "(channel=%s profile=%s)",
            previous_scheme,
            scheme_channel,
            scheme_profile,
        )

    async def async_turn_on(self, **kwargs):
        """Force the physical white illuminator on."""
        async with self._one_at_a_time():
            await self._async_override(**kwargs)

    async def _async_override(self, **kwargs):
        """`async_turn_on`, once it is its turn."""

        hass_brightness = kwargs.get(ATTR_BRIGHTNESS)

        if hass_brightness is None:
            hass_brightness = self._last_brightness

        if not hass_brightness or hass_brightness < 1:
            hass_brightness = 255

        self._last_brightness = hass_brightness

        dahua_brightness = dahua_utils.hass_brightness_to_dahua_brightness(
            hass_brightness
        )

        channel = self._coordinator.get_channel()
        profile_mode = self._coordinator.get_profile_mode()
        index = self._coordinator.get_illuminator_index()

        # IPC-Color4M-TZ uses the dedicated full-table LightingScheme API
        # introduced in 0.9.99. Its state is not a Lighting_V2 override. A camera
        # that taught us its Lighting_V2 is CGI read-only (_scheme_fallback, #994)
        # is driven the same way.
        if (
            self._coordinator.uses_lighting_scheme_illuminator()
            or self._scheme_fallback
        ):
            await self._coordinator.client.async_set_lighting_scheme_illuminator(
                channel, True, dahua_brightness, profile_mode, index
            )
            # This dedicated API has no polled state for the entity. Publish
            # ownership only after the camera accepts the complete-table write.
            self._manual_on = True
            await self._coordinator.async_refresh()
            self.async_write_ha_state()
            return

        # A recorder channel whose LightingScheme answers per channel (#959):
        # the same two-table contract, channel-scoped. Like the path above, it
        # has no polled override state, so ownership is published only after the
        # camera accepts the write.
        if self._coordinator.uses_channel_scoped_illuminator():
            await self._coordinator.client.async_force_channel_scoped_white_light(
                channel, True, dahua_brightness
            )
            self._manual_on = True
            await self._coordinator.async_refresh()
            self.async_write_ha_state()
            return

        field = self._coordinator.get_illuminator_bank()

        # Capture the original WhiteLight row only on the first ON.
        #
        # IMPORTANT:
        # Read this directly from the camera. coordinator.data can contain
        # an older Lighting_V2 snapshot and must not be used for restore
        # state.
        if self._light_restore is None:
            (
                old_mode,
                live_field,
                old_brightness,
            ) = await self._coordinator.client.async_get_lighting_v2_live_state(
                channel,
                profile_mode,
                index,
            )

            # Use the field actually reported by the live WhiteLight row.
            field = live_field

            self._light_restore = (
                channel,
                profile_mode,
                index,
                field,
                old_mode,
                old_brightness,
            )

            _LOGGER.debug(
                "Dahua Illuminator: LIVE saved WhiteLight "
                "Mode=%s brightness=%s "
                "(channel=%s profile=%s field=%s)",
                old_mode,
                old_brightness,
                channel,
                profile_mode,
                field,
            )

        # A brightness update may arrive after the coordinator has switched
        # profiles (for example at sunset). Keep writing the exact live row
        # captured by the first HA command so OFF can restore that same row.
        if self._light_restore is not None:
            (
                channel,
                profile_mode,
                index,
                field,
                _old_mode,
                _old_brightness,
            ) = self._light_restore

        if self._scheme_restore is None:
            current_scheme = (
                await self._coordinator.client.async_get_lighting_scheme_mode(
                    channel, profile_mode
                )
            )
            self._scheme_restore = (channel, profile_mode, current_scheme)
        else:
            scheme_channel, scheme_profile, _previous_scheme = self._scheme_restore
            current_scheme = (
                None
                if _previous_scheme is None
                else (
                    await self._coordinator.client.async_get_lighting_scheme_mode(
                        scheme_channel, scheme_profile
                    )
                )
            )

        # The other profile's row, on a camera that switches by itself. Asked on
        # every press rather than only the first, so a camera put on Day/Night
        # while the light is on gets its second row at the next one.
        if self._other_restore is None:
            self._other_restore = await self._capture_other_row(channel, profile_mode)

        # Persist the original state BEFORE the first CGI override.
        #
        # CGI setConfig survives an HA restart, so the restore snapshot
        # must already be on disk before WhiteMode is written.
        await self._persist_current_restore_snapshot()
        self._restore_unfinished = False

        # First set WhiteLight parameters.
        try:
            await self._coordinator.client.async_set_lighting_v2(
                channel,
                True,
                dahua_brightness,
                profile_mode,
                index,
                field,
            )
        except aiohttp.ClientResponseError as err:
            if err.status != 400:
                raise
            # This firmware refuses every CGI setConfig on Lighting_V2 (that
            # table is read-only over CGI), so the plain path cannot drive the
            # light. The refused write changed nothing. Switch to the two-table
            # LightingScheme path, which writes over RPC2, and remember it so
            # later commands skip the dead CGI write (#994).
            _LOGGER.info(
                "Dahua Illuminator: Lighting_V2 CGI write refused (400) on "
                "channel %s; switching to the LightingScheme two-table path",
                channel,
            )
            self._scheme_fallback = True
            # The plain path persisted a restore snapshot before this failed
            # write. It is for the CGI restore we are now abandoning, so clear it
            # or startup recovery would later try that same refused CGI write.
            await self._clear_persisted_restore_snapshot()
            await self._coordinator.client.async_set_lighting_scheme_illuminator(
                channel, True, dahua_brightness, profile_mode, index
            )
            self._manual_on = True
            await self._coordinator.async_refresh()
            self.async_write_ha_state()
            return

        # Then force WhiteMode. Some cameras later report AIMode again,
        # but the physical white-light override remains active.
        if current_scheme is not None and current_scheme != "WhiteMode":
            await self._coordinator.client.async_set_lighting_scheme(
                channel,
                profile_mode,
                "WhiteMode",
            )

            _LOGGER.debug(
                "Dahua Illuminator: %s -> WhiteMode "
                "(channel=%s profile=%s field=%s brightness=%s)",
                current_scheme,
                channel,
                profile_mode,
                field,
                dahua_brightness,
            )

        # #654 added this check at light-command time. The call was lost in a later
        # move and the method kept only its own tests, which call it directly, so
        # nothing went red and the check has been dead in production since.
        await self._warn_if_the_scheme_blocks_it(channel, profile_mode)

        if self._other_restore is not None:
            await self._write_other_row(dahua_brightness)

        self._manual_on = True

        await self._coordinator.async_refresh()
        self.async_write_ha_state()

    async def _capture_other_row(self, channel, profile_mode) -> tuple | None:
        """Read the original state of the second row, or None if there is none.

        Straight from the camera, for the reason the first row is.
        """
        row = self._coordinator.get_illuminator_other_row()
        if row is None or row[0] == str(profile_mode):
            return None
        profile, index, _bank = row
        client = self._coordinator.client
        old_mode, field, old_brightness = await client.async_get_lighting_v2_live_state(
            channel, profile, index
        )
        try:
            scheme = await client.async_get_lighting_scheme_mode(channel, profile)
        except ValueError:
            # It serves the table without this profile in it, so what would have
            # to be put back is not known. The first row still works.
            _LOGGER.warning(
                "The white light on %s is set for one of its Day and Night "
                "profiles only, because the camera reports no lighting scheme "
                "for profile %s",
                self._coordinator.get_device_name(),
                profile,
            )
            return None
        return (
            (channel, profile, scheme),
            (channel, profile, index, field, old_mode, old_brightness),
        )

    async def _write_other_row(self, dahua_brightness):
        """Override the second row as the first one was."""
        (_channel, _profile, previous_scheme), light_restore = self._other_restore
        channel, profile, index, field, *_ = light_restore
        await self._coordinator.client.async_set_lighting_v2(
            channel, True, dahua_brightness, profile, index, field
        )
        if previous_scheme is not None:
            # It sends nothing where the camera already reports WhiteMode.
            await self._coordinator.client.async_set_lighting_scheme(
                channel, profile, "WhiteMode"
            )

    async def _warn_if_the_scheme_blocks_it(self, channel, profile_mode):
        """Say something when the white light will not come on.

        Two ways that happens, and until now neither reached the user.

        The scheme reads a mode that stops the white light. That warning was here
        and never fired, because nothing called this.

        The scheme cannot be read at all. `scheme_blocking_white_light` treats an
        absent scheme as not blocking, which is right for a camera that predates the
        table and drives its white light from Lighting_V2 alone. It is wrong for a
        camera reached through a recorder, where the scheme is on the camera and the
        recorder does not serve it: measured on a DHI-NVR5464-16P-EI, where
        `getConfig&name=LightingScheme` is 400 on every channel, the Lighting_V2
        write is accepted and reads back `Manual`, and the emitter stays dark (#959).

        Those two cases cannot be told apart from here, so the message says what was
        and was not established rather than asserting the light is broken. Once per
        entity, and only when somebody actually used the control.
        """
        if self._scheme_unreadable:
            return
        try:
            data = await self._coordinator.client.async_get_lighting_scheme()
        except Exception:  # pylint: disable=broad-except
            self._scheme_unreadable = True
            _LOGGER.debug(
                "LightingScheme is not readable on this device; the white light "
                "scheme check is switched off for it",
                exc_info=True,
            )
            _LOGGER.warning(
                "The white light on %s was set, but this device does not serve "
                "LightingScheme, so whether the camera will use the white emitter "
                "could not be checked. If the light does not come on, the camera is "
                "choosing its own illumination; a directly connected camera can be "
                "switched to white light in its own web interface.",
                self._coordinator.get_device_name(),
            )
            return
        blocking = scheme_blocking_white_light(data, channel, profile_mode)
        if blocking is not None:
            _LOGGER.warning(
                "The white light on %s was set, but the camera's lighting scheme is "
                "%s, so the light will not physically come on. Switch that camera to "
                "white light in its own web interface to use this entity.",
                self._coordinator.get_device_name(),
                blocking,
            )

    async def async_turn_off(self, **kwargs):
        """Turn off white-light override and restore original Smart Dual Light config."""
        async with self._one_at_a_time():
            await self._async_let_go(**kwargs)

    async def _async_let_go(self, **kwargs):
        """`async_turn_off`, once it is its turn."""

        if (
            self._coordinator.uses_lighting_scheme_illuminator()
            or self._scheme_fallback
        ):
            channel = self._coordinator.get_channel()
            profile_mode = self._coordinator.get_profile_mode()
            index = self._coordinator.get_illuminator_index()
            hass_brightness = kwargs.get(ATTR_BRIGHTNESS)
            dahua_brightness = dahua_utils.hass_brightness_to_dahua_brightness(
                hass_brightness
            )
            await self._coordinator.client.async_set_lighting_scheme_illuminator(
                channel, False, dahua_brightness, profile_mode, index
            )
            self._manual_on = False
            await self._coordinator.async_refresh()
            self.async_write_ha_state()
            return

        # Recorder-channel channel-scoped path (#959). Brightness is unused on
        # off: the override restores the exact tables it captured.
        if self._coordinator.uses_channel_scoped_illuminator():
            channel = self._coordinator.get_channel()
            await self._coordinator.client.async_force_channel_scoped_white_light(
                channel, False, 0
            )
            self._manual_on = False
            await self._coordinator.async_refresh()
            self.async_write_ha_state()
            return

        # OFF must be idempotent.
        #
        # Once HA has already released the manual override, another
        # light.turn_off call must NOT write WhiteLight.Mode=Off again,
        # otherwise it destroys the camera's restored Self-adaptive
        # WhiteLight configuration.
        if (
            not self._manual_on
            and self._light_restore is None
            and self._scheme_restore is None
        ):
            _LOGGER.debug("Dahua Illuminator: already off; ignoring duplicate OFF")
            return

        # Do not rely only on coordinator.data here. Another HA service,
        # camera Web UI, or external client may have changed the WhiteLight
        # row after the last coordinator refresh.
        #
        # Re-read the camera immediately before restoring the saved baseline.
        # If our Manual override has already been superseded, respect the
        # newer camera configuration and only release HA ownership.
        #
        # Each row on its own: on a camera with one per profile, somebody can
        # have changed one and left the other as HA set it.
        rows = self._owned_rows() or [(self._scheme_restore, self._light_restore)]
        if (
            self._manual_on
            and self._light_restore is not None
            and not self._restore_unfinished
        ):
            rows = [
                row for row in rows if await self._live_override_matches_camera(*row)
            ]

            if not rows:
                _LOGGER.info(
                    "Dahua Illuminator: OFF found that the HA override "
                    "was already superseded externally; preserving the "
                    "current camera configuration"
                )

                await self._clear_persisted_restore_snapshot()

                await self._coordinator.async_refresh()
                self.async_write_ha_state()
                return

            await self._keep_only(rows)

        await self._put_back(rows)

        await self._coordinator.async_refresh()
        self.async_write_ha_state()


class AmcrestRingLight(DahuaBaseEntity, LightEntity):
    """Representation of a Amcrest ring light"""

    _attr_translation_key = "ring_light"

    def __init__(self, coordinator: DahuaDataUpdateCoordinator, entry):
        super().__init__(coordinator, entry)
        self._coordinator = coordinator

    @property
    def unique_id(self):
        """
        A unique identifier for this entity. Needs to be unique within a platform (ie light.hue).
        Should not be configurable by the user or be changeable
        see https://developers.home-assistant.io/docs/entity_registry_index/#unique-id-requirements
        """
        return self._coordinator.get_serial_number() + "_ring_light"

    @property
    def is_on(self):
        """Return true if the light is on"""
        return self._coordinator.is_ring_light_on()

    async def async_turn_on(self, **kwargs):
        """Turn the light on"""
        await self._coordinator.client.async_set_light_global_enabled(True)
        await self._coordinator.async_refresh()

    async def async_turn_off(self, **kwargs):
        """Turn the light off"""
        await self._coordinator.client.async_set_light_global_enabled(False)
        await self._coordinator.async_refresh()

    @property
    def color_mode(self) -> ColorMode | str | None:
        """Return the color mode of the light."""
        return ColorMode.ONOFF

    @property
    def supported_color_modes(self) -> set[str]:
        """Flag supported color modes."""
        return {self.color_mode}


class FloodLight(DahuaBaseEntity, LightEntity):
    """
    Representation of a Amcrest, Dahua, and Lorex Flood Light (for cameras that have them)
    Unlike the 'Dahua Illuminator', Amcrest Flood Lights do not play nicely
    with adjusting the 'White Light' brightness.
    """

    _attr_translation_key = "flood_light"

    def __init__(self, coordinator: DahuaDataUpdateCoordinator, entry):
        super().__init__(coordinator, entry)
        self._coordinator = coordinator

    @property
    def unique_id(self):
        """
        A unique identifier for this entity. Needs to be unique within a platform (ie light.hue). Should not be configurable by the user or be changeable
        see https://developers.home-assistant.io/docs/entity_registry_index/#unique-id-requirements
        """
        return self._coordinator.get_serial_number() + "_flood_light"

    @property
    def is_on(self):
        """Return true if the light is on"""
        return self._coordinator.is_flood_light_on()

    @property
    def supported_features(self):
        """Flag supported features."""
        return LightEntityFeature.EFFECT

    @property
    def color_mode(self) -> ColorMode | str | None:
        """Return the color mode of the light."""
        return ColorMode.ONOFF

    @property
    def supported_color_modes(self) -> set[str]:
        """Flag supported color modes."""
        return {self.color_mode}

    @property
    def should_poll(self):
        """Don't poll."""
        return False

    async def async_turn_on(self, **kwargs):
        """Turn the light on"""
        if self._coordinator._supports_floodlightmode:
            channel = self._coordinator.get_channel()
            self._coordinator._floodlight_mode = (
                await self._coordinator.client.async_get_floodlightmode()
            )
            await self._coordinator.client.async_set_floodlightmode(2)
            if self._coordinator.is_nvr_channel():
                await self._coordinator.client.async_set_nvr_coaxial_control_state(
                    self._coordinator.get_channel_number(), SECURITY_LIGHT_TYPE, True
                )
            else:
                await self._coordinator.client.async_set_coaxial_control_state(
                    channel, SECURITY_LIGHT_TYPE, True
                )
            await self._coordinator.async_refresh()
        else:
            channel = self._coordinator.get_channel()
            profile_mode = self._coordinator.get_profile_mode()
            await self._coordinator.client.async_set_lighting_v2_for_flood_lights(
                channel, True, profile_mode
            )
            await self._coordinator.async_refresh()

    async def async_turn_off(self, **kwargs):
        """Turn the light off"""
        if self._coordinator._supports_floodlightmode:
            channel = self._coordinator.get_channel()
            if self._coordinator.is_nvr_channel():
                await self._coordinator.client.async_set_nvr_coaxial_control_state(
                    self._coordinator.get_channel_number(), SECURITY_LIGHT_TYPE, False
                )
            else:
                await self._coordinator.client.async_set_coaxial_control_state(
                    channel, SECURITY_LIGHT_TYPE, False
                )
            # Only restore a mode turn_on actually captured. Without this, a
            # turn_off with no turn_on this session -- the light already on when
            # Home Assistant started, or switched on from the Amcrest app --
            # wrote the seed default (manual) over whatever mode the camera was
            # really in, so a schedule or PIR flood light was left stuck on
            # manual. Cleared after restoring so a second turn_off cannot write
            # a stale mode over one the user has since changed on the device.
            if self._coordinator._floodlight_mode is not None:
                await self._coordinator.client.async_set_floodlightmode(
                    self._coordinator._floodlight_mode
                )
                self._coordinator._floodlight_mode = None
            await self._coordinator.async_refresh()
        else:
            channel = self._coordinator.get_channel()
            profile_mode = self._coordinator.get_profile_mode()
            await self._coordinator.client.async_set_lighting_v2_for_flood_lights(
                channel, False, profile_mode
            )
            await self._coordinator.async_refresh()


class DahuaSecurityLight(DahuaBaseEntity, LightEntity):
    """
    Representation of a Dahua light (for cameras that have them). This is the red/blue flashing lights.
    The camera will only keep this light on for a few seconds before it automatically turns off.
    """

    def __init__(
        self, coordinator: DahuaDataUpdateCoordinator, entry, *, translation_key
    ):
        """`translation_key` rather than a name, and keyword only.

        This light is called "Warning Light" on a recorder and "Security
        Light" otherwise, which the platform decides.

        Keyword only so a call site still passing the old display
        name positionally fails with a TypeError instead of setting a
        translation key that is not a slug and never matching.
        """
        super().__init__(coordinator, entry)
        self._coordinator = coordinator
        self._attr_translation_key = translation_key

    @property
    def unique_id(self):
        """
        A unique identifier for this entity. Needs to be unique within a platform (ie light.hue). Should not be configurable by the user or be changeable
        see https://developers.home-assistant.io/docs/entity_registry_index/#unique-id-requirements
        """
        return self._coordinator.get_serial_number() + "_security"

    @property
    def is_on(self):
        """Return true if the light is on"""
        return self._coordinator.is_security_light_on()

    @property
    def should_poll(self):
        """Don't poll."""
        return False

    async def async_turn_on(self, **kwargs):
        """Turn the light on"""
        if self._coordinator.uses_recorder_deterrence():
            await self._coordinator.client.async_set_nvr_coaxial_control_state(
                self._coordinator.get_channel_number(), SECURITY_LIGHT_TYPE, True
            )
        elif self._coordinator.uses_rpc2_deterrence(SECURITY_LIGHT_TYPE):
            await self._coordinator.client.async_set_coaxial_control_state_rpc2(
                SECURITY_LIGHT_TYPE, True
            )
        else:
            await self._coordinator.client.async_set_coaxial_control_state(
                self._coordinator.get_security_light_control_channel(),
                SECURITY_LIGHT_TYPE,
                True,
            )
        await self._coordinator.async_refresh()

    async def async_turn_off(self, **kwargs):
        """Turn the light off"""
        if self._coordinator.uses_recorder_deterrence():
            await self._coordinator.client.async_set_nvr_coaxial_control_state(
                self._coordinator.get_channel_number(), SECURITY_LIGHT_TYPE, False
            )
        elif self._coordinator.uses_rpc2_deterrence(SECURITY_LIGHT_TYPE):
            off_io = self._coordinator.get_security_light_off_io()
            if off_io == 2:
                await self._coordinator.client.async_set_coaxial_control_state_rpc2(
                    SECURITY_LIGHT_TYPE, False
                )
            else:
                await self._coordinator.client.async_set_coaxial_control_state_rpc2(
                    SECURITY_LIGHT_TYPE, False, off_io
                )
        else:
            channel = self._coordinator.get_security_light_control_channel()
            off_io = self._coordinator.get_security_light_off_io()
            if off_io == 2:
                await self._coordinator.client.async_set_coaxial_control_state(
                    channel, SECURITY_LIGHT_TYPE, False
                )
            else:
                await self._coordinator.client.async_set_coaxial_control_state(
                    channel, SECURITY_LIGHT_TYPE, False, off_io
                )
        await self._coordinator.async_refresh()

    @property
    def color_mode(self) -> ColorMode | str | None:
        """Return the color mode of the light."""
        return ColorMode.ONOFF

    @property
    def supported_color_modes(self) -> set[str]:
        """Flag supported color modes."""
        return {self.color_mode}
