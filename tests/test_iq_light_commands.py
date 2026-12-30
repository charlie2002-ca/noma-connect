"""HomeKit-style command bursts on iQ lights."""
import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from custom_components.noma_connect.iq import light_commands
from custom_components.noma_connect.iq.light import NomaLight
from custom_components.noma_connect.iq.model import DeviceState


def make(**override):
    values = dict(power=1, brightness=50, color_select=0, color_saturation=100,
                  mode="colour", color_bright=50, color_temp=25) | override
    device = DeviceState("s", "a19-color", "Bulb", {
        k: {"value": v, "read_only": False,
            "base_type": "string" if isinstance(v, str) else "integer"}
        for k, v in values.items()})
    batches, gate, error = [], asyncio.Event(), []

    async def write(serial, writes, *, refresh=True):
        assert refresh is False
        batches.append(writes)
        await gate.wait()
        if error:
            raise HomeAssistantError(error.pop())

    c = SimpleNamespace(device=lambda _: device, write=write,
                        last_update_success=True, config_entry=None)
    return NomaLight(c, device), device, batches, gate, error


async def start(coro):
    task = asyncio.create_task(coro)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    return task


@pytest.mark.asyncio
async def test_drag_sends_first_and_last_only():
    light, _, batches, gate, _ = make()
    tasks = [await start(light.async_turn_on(hs_color=(n, 100))) for n in range(20)]
    assert light.hs_color == (19, 100)
    gate.set()
    await asyncio.gather(*tasks)
    assert len(batches) == 2
    # The second batch repeats nothing that was just acknowledged.
    assert batches[1] == [("color_select", 19)]


@pytest.mark.asyncio
async def test_colour_then_brightness_keeps_both():
    light, _, batches, gate, _ = make()
    tasks = [await start(light.async_turn_on(hs_color=(10, 100))),
             await start(light.async_turn_on(hs_color=(240, 100))),
             await start(light.async_turn_on(brightness=255))]
    gate.set()
    await asyncio.gather(*tasks)
    assert dict(batches[1]) == {"color_select": 240, "brightness": 100, "color_bright": 100}


@pytest.mark.asyncio
async def test_newer_white_drops_waiting_colour():
    light, _, batches, gate, _ = make()
    tasks = [await start(light.async_turn_on(hs_color=(10, 100))),
             await start(light.async_turn_on(hs_color=(240, 100))),
             await start(light.async_turn_on(color_temp_kelvin=2700))]
    assert light.color_mode == "color_temp" and light.color_temp_kelvin == 2700
    gate.set()
    await asyncio.gather(*tasks)
    assert batches[1] == [("color_temp", 25), ("mode", "white")]


@pytest.mark.asyncio
async def test_off_during_drag_wins():
    light, _, batches, gate, _ = make()
    tasks = [await start(light.async_turn_on(hs_color=(10, 100))),
             await start(light.async_turn_on(hs_color=(20, 100))),
             await start(light.async_turn_off())]
    assert light.is_on is False
    gate.set()
    await asyncio.gather(*tasks)
    assert batches[1] == [("power", 0)] and light.is_on is False


@pytest.mark.asyncio
async def test_failure_restores_reported_state_and_raises():
    light, _, _, gate, error = make()
    error.append("cloud down")
    gate.set()
    with pytest.raises(HomeAssistantError):
        await light.async_turn_on(hs_color=(240, 100))
    assert light.hs_color == (0, 100)
    await light.async_turn_on(hs_color=(120, 100))
    assert light.hs_color == (120, 100)


@pytest.mark.asyncio
async def test_stale_report_is_hidden_then_reports_win(monkeypatch):
    monkeypatch.setattr(light_commands, "HOLD_SECONDS", 0.05)
    light, device, _, gate, _ = make()
    gate.set()
    await light.async_turn_on(hs_color=(240, 100))
    device.properties["color_select"]["value"] = 0
    assert light.hs_color == (240, 100)
    await asyncio.sleep(0.06)
    assert light.hs_color == (0, 100)


@pytest.mark.asyncio
async def test_repeated_command_and_changed_report_are_resent():
    light, device, batches, gate, _ = make()
    gate.set()
    await light.async_turn_on()
    await light.async_turn_on()
    assert batches == [[("power", 1)]] * 2
    await light.async_turn_on(hs_color=(240, 100))
    device.properties["mode"]["value"] = "white"  # changed in the NOMA app
    await light.async_turn_on(hs_color=(241, 100))
    assert ("mode", "colour") in batches[-1]


@pytest.mark.asyncio
async def test_invalid_write_is_rejected_before_queueing():
    light, device, batches, gate, _ = make()
    device.properties["color_bright"]["base_type"] = "string"
    with pytest.raises(ServiceValidationError):
        await light.async_turn_on(brightness=10)
    assert batches == []


def test_reads_hue_and_values_left_by_packed_rgb():
    light, device, _, _, _ = make(color_select=210, color_saturation=35)
    assert light.hs_color == (210, 35)
    device.properties["color_select"]["value"] = 0x00FF00
    assert light.hs_color == (120, 100)
    attrs = light.extra_state_attributes
    assert attrs["raw_color_select"] == 0x00FF00 and attrs["noma_model"] == "a19-color"
