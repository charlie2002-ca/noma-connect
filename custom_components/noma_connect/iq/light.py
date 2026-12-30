"""Native color/white lights: hue and saturation, plus the app's white anchors."""

from homeassistant.components.light import (
    LightEntity,
    ColorMode,
    ATTR_HS_COLOR,
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_WHITE,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util.color import color_RGB_to_hs
from .light_commands import NomaLightCommands
from .model import boolean, decimal_to_rgb
from .profiles import LIGHT_MODELS
from .discovery import setup_entities

# App ExperienceActionsViewModel.setupTempBulbColorList, not guessed mireds.
WHITE_ANCHORS = ((0, 2000), (25, 2700), (40, 3000), (70, 4000), (100, 5000))
FAN_WHITES = (2700, 3500, 4000, 5000, 6500)


def interpolate(value, anchors):
    value = max(anchors[0][0], min(anchors[-1][0], value))
    for (a, x), (b, y) in zip(anchors, anchors[1:]):
        if a <= value <= b:
            return round(x + (value - a) * (y - x) / (b - a))
    return anchors[-1][1]


def light_profile(d):
    if d.model in LIGHT_MODELS:
        power = "power"
        brightness = "brightness"
    elif d.model in {"gdo", "ceiling-fan"}:
        power = "light_control"
        brightness = "light_rating"
    else:
        return None
    if not d.writable(power):
        return None
    return power, brightness


class NomaLight(NomaLightCommands, LightEntity):
    def __init__(self, coordinator, device):
        super().__init__(
            coordinator,
            device,
            "light",
            None if device.model not in {"gdo", "ceiling-fan"} else "Light",
        )
        self.power, self.bright = light_profile(device)
        modes = set()
        if device.writable(
            "color_select", "color_saturation", "mode"
        ) and device.model not in {"gdo", "ceiling-fan"}:
            modes.add(ColorMode.HS)
        if device.model == "5m-color":
            if device.writable("mode"):
                modes.add(ColorMode.WHITE)
        elif device.writable("color_temp") and not device.model.endswith("-grow"):
            modes.add(ColorMode.COLOR_TEMP)
            self._attr_min_color_temp_kelvin = 2000
            self._attr_max_color_temp_kelvin = 5000
        elif device.model == "ceiling-fan" and device.writable("light_color_index"):
            modes.add(ColorMode.COLOR_TEMP)
            self._attr_min_color_temp_kelvin = FAN_WHITES[0]
            self._attr_max_color_temp_kelvin = FAN_WHITES[-1]
        self._attr_supported_color_modes = modes or (
            {ColorMode.BRIGHTNESS}
            if device.writable(self.bright)
            else {ColorMode.ONOFF}
        )
        self.required = (self.power,)

    @property
    def color_mode(self):
        modes = self.supported_color_modes
        if self.value("mode") == "colour" and ColorMode.HS in modes:
            return ColorMode.HS
        if ColorMode.WHITE in modes:
            return ColorMode.WHITE
        if ColorMode.COLOR_TEMP in modes:
            return ColorMode.COLOR_TEMP
        return next(iter(modes))

    @property
    def is_on(self):
        return boolean(self.value(self.power))

    @property
    def brightness(self):
        prop = (
            "color_bright"
            if self.color_mode == ColorMode.HS and self.device.has("color_bright")
            else self.bright
        )
        value = self.value(prop)
        return (
            max(0, min(255, round(value * 255 / 100)))
            if isinstance(value, (int, float))
            else None
        )

    @property
    def hs_color(self):
        if self.color_mode != ColorMode.HS:
            return None
        hue = self.value("color_select")
        if type(hue) is not int:
            return None
        if not 0 <= hue <= 360:
            # Earlier releases stored packed RGB, which these bulbs ignore.
            return color_RGB_to_hs(*decimal_to_rgb(hue))
        saturation = self.value("color_saturation")
        if type(saturation) not in (int, float):
            saturation = 100
        return (hue % 360, max(0, min(100, saturation)))

    @property
    def color_temp_kelvin(self):
        if self.color_mode != ColorMode.COLOR_TEMP:
            return None
        if self.device.model == "ceiling-fan":
            index = self.value("light_color_index")
            return (
                FAN_WHITES[index - 1]
                if type(index) is int and 1 <= index <= 5
                else None
            )
        value = self.value("color_temp")
        return (
            interpolate(value, WHITE_ANCHORS) if type(value) in (int, float) else None
        )

    async def async_turn_on(self, **kwargs):
        d = self.device
        writes = []
        if ATTR_HS_COLOR in kwargs:
            if ColorMode.HS not in self.supported_color_modes:
                raise ServiceValidationError(
                    "This NOMA iQ light does not report RGB capability"
                )
            # color_select is a hue in degrees here, unlike the RGBIC strip's
            # packed RGB. Enter colour mode first so the bulb applies it.
            hue, saturation = kwargs[ATTR_HS_COLOR]
            writes.extend(
                [
                    ("mode", "colour"),
                    ("color_select", round(hue) % 360),
                    ("color_saturation", round(saturation)),
                ]
            )
        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            if ColorMode.COLOR_TEMP not in self.supported_color_modes:
                raise ServiceValidationError(
                    "This NOMA iQ light does not report adjustable white"
                )
            kelvin = kwargs[ATTR_COLOR_TEMP_KELVIN]
            if d.model == "ceiling-fan":
                writes.append(
                    (
                        "light_color_index",
                        min(range(5), key=lambda n: abs(FAN_WHITES[n] - kelvin)) + 1,
                    )
                )
            else:
                writes.append(
                    (
                        "color_temp",
                        interpolate(kelvin, tuple((k, v) for v, k in WHITE_ANCHORS)),
                    )
                )
                if d.writable("mode"):
                    writes.append(("mode", "white"))
        elif ATTR_WHITE in kwargs:
            if ColorMode.WHITE not in self.supported_color_modes:
                raise ServiceValidationError("White-channel control is not supported")
            writes.append(("mode", "white"))
        bright = kwargs.get(ATTR_BRIGHTNESS, kwargs.get(ATTR_WHITE))
        if bright is not None:
            if bright == 0:
                await self.async_turn_off()
                return
            percent = max(1, min(100, round(bright * 100 / 255)))
            writes.append((self.bright, percent))
            if self.bright == "brightness" and d.writable("color_bright"):
                writes.append(("color_bright", percent))
        writes.append((self.power, 1))
        await self.send(self._validated(writes))

    async def async_turn_off(self, **kwargs):
        await self.send([(self.power, 0)], replace=True)


async def async_setup_entry(hass, entry, async_add_entities):
    from .rgbic import NomaRGBIC

    def factory(coordinator, device):
        if device.model == "rgbic":
            return [NomaRGBIC(coordinator, device)] if device.writable("power") else []
        return [NomaLight(coordinator, device)] if light_profile(device) else []

    setup_entities(
        hass,
        entry,
        async_add_entities,
        factory,
    )
