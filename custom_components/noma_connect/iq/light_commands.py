"""Latest-wins commands and immediate state for iQ lights.

HomeKit sends a stream of values while a colour wheel or brightness slider
moves. One batch is in flight per light; newer values replace the ones still
waiting, so the light follows the finger instead of replaying every position.
The requested values are shown at once and give way to reported ones after a
short hold, or immediately when a command fails.
"""

from __future__ import annotations

import asyncio
import time

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .entity import NomaEntity

# How long requested values outrank reports, which may predate the command.
HOLD_SECONDS = 6.0
# Read the account back once the light has been left alone this long.
REFRESH_DELAY = 2.0
# Within this window, values this entity just wrote are not sent again.
REPEAT_WINDOW = 10.0

# Properties made obsolete by a newer colour, white or effect request.
APPEARANCE = frozenset(
    {
        "color_select",
        "color_saturation",
        "color_temp",
        "light_color_index",
        "mode",
        "st_pat",
        "dyn_pat",
        "diy_pat",
        "mus_pat",
        "per_ic_pat",
    }
)


class NomaLightCommands(NomaEntity):
    """Write queue shared by the bulb and RGBIC strip entities."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._queued = None
        self._inflight = {}
        self._held = {}
        self._acked = {}
        self._worker = None
        self._timers = {}

    def value(self, prop, default=None):
        for values in (self._queued[0] if self._queued else {}, self._inflight):
            if prop in values:
                return values[prop]
        held = self._held.get(prop)
        if held and time.monotonic() < held[1]:
            return held[0]
        return super().value(prop, default)

    @property
    def extra_state_attributes(self):
        """Add the raw colour values, to check a model's encoding."""
        attrs = super().extra_state_attributes
        if (device := self.device) is not None:
            attrs["noma_model"] = device.model
            for name in ("mode", "color_select", "color_saturation"):
                if device.has(name):
                    attrs[f"raw_{name}"] = device.value(name)
        return attrs

    def _validated(self, writes):
        """Reject a bad value before it can be merged with other commands."""
        if (device := self.device) is not None:
            for name, value in writes:
                try:
                    device.validate(name, value)
                except ValueError as err:
                    raise ServiceValidationError(str(err)) from err
        return writes

    async def send(self, writes, *, replace=False):
        """Queue property writes; resolves when they, or newer ones, are sent."""
        device = self.device
        if device is None or not device.online:
            raise HomeAssistantError("NOMA iQ device is unavailable")
        new = dict(writes)
        if self._queued is None:
            future = asyncio.get_running_loop().create_future()
            # The error is still raised to callers; a cancelled caller must
            # not turn it into an unretrieved-exception warning.
            future.add_done_callback(lambda f: f.cancelled() or f.exception())
            merged = {}
        else:
            merged, future = self._queued
            if replace:
                merged = {}
        obsolete = set(new)
        if new.keys() & APPEARANCE:
            obsolete |= APPEARANCE
        merged = {k: v for k, v in merged.items() if k not in obsolete}
        self._queued = (merged | new, future)
        self._publish()
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run())
        await asyncio.shield(future)

    async def _run(self):
        while self._queued is not None:
            values, future = self._queued
            self._queued, self._inflight = None, values
            try:
                await self.coordinator.write(
                    self.serial, self._needed(values), refresh=False
                )
            except asyncio.CancelledError:
                future.cancel()
                raise
            except Exception as err:  # noqa: BLE001 - delivered to the caller
                self._inflight = {}
                # Part of the batch may have been applied: trust reports only.
                self._held.clear()
                self._acked.clear()
                future.set_exception(err)
            else:
                now = time.monotonic()
                device = self.device
                for name, value in values.items():
                    self._held[name] = (value, now + HOLD_SECONDS)
                    if device is not None and name in device.properties:
                        device.properties[name]["value"] = value
                self._inflight = {}
                future.set_result(None)
                self._later("hold", HOLD_SECONDS + 0.05, self._publish)
            self._publish()
            self._later("refresh", REFRESH_DELAY, self._refresh)

    def _needed(self, values):
        """Drop values this entity wrote moments ago that still read back."""
        now = time.monotonic()
        device = self.device
        needed = [
            (name, value)
            for name, value in values.items()
            if not (
                name in self._acked
                and self._acked[name][0] == value
                and now - self._acked[name][1] < REPEAT_WINDOW
                and device is not None
                and device.value(name) == value
            )
        ]
        for name, value in needed:
            self._acked[name] = (value, now)
        # A repeated command is deliberate; send it whole.
        return needed or list(values.items())

    def _publish(self):
        if self.hass is not None:
            self.async_write_ha_state()

    def _refresh(self):
        self.hass.async_create_task(self.coordinator.async_request_refresh())

    def _later(self, key, delay, action):
        if self.hass is None:
            return
        if timer := self._timers.pop(key, None):
            timer.cancel()
        self._timers[key] = self.hass.loop.call_later(delay, action)

    async def async_will_remove_from_hass(self):
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        if self._worker is not None and not self._worker.done():
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        if self._queued is not None:
            self._queued[1].cancel()
            self._queued = None
        await super().async_will_remove_from_hass()
