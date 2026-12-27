"""Account change detection, stale-write protection and safe diagnostics."""
import json
import logging
from types import SimpleNamespace

import pytest


from custom_components.noma_connect.protocol import NomaDevice, merge_searchlist, parse_searchlist
from custom_components.noma_connect.local_cache import clean_assumed_state
from custom_components.noma_connect.diagnostics import _snapshot_status

MAC = "001122334455"
NOW = 1000.0


def snapshot(brightness=100, theme=6, rgb=(255, 255, 255)):
    return NomaDevice(MAC, online=True, brightness=brightness, theme=theme, rgb=rgb)


def commanded():
    device = merge_searchlist({}, [snapshot()], now=NOW)[MAC]
    device.brightness, device.theme, device.rgb = 80, 45, (0, 0, 255)
    device.mark_assumed(["brightness", "theme", "rgb"], now=NOW)
    return device


def test_new_app_snapshot_syncs_on_first_poll_without_waiting_11_minutes():
    d = commanded()
    changed = snapshot(40, 45, (255, 0, 0))
    d = merge_searchlist({MAC: d}, [changed], now=NOW + 300)[MAC]
    assert (d.brightness, d.theme, d.rgb) == (40, 45, (255, 0, 0))
    assert d.assumed_fields == []
    assert set(d.snapshot_decisions["new_snapshot"]) == {"brightness", "theme", "rgb"}


def test_repeated_known_stale_snapshot_does_not_undo_command():
    d = commanded()
    for elapsed in (1, 300, 600):
        d = merge_searchlist({MAC: d}, [snapshot()], now=NOW + elapsed)[MAC]
        assert (d.brightness, d.theme, d.rgb) == (80, 45, (0, 0, 255))
        assert set(d.snapshot_decisions["known_stale"]) == {"brightness", "theme", "rgb"}


def test_late_snapshot_of_previous_ha_command_is_not_an_app_change():
    d = commanded()
    d.brightness, d.rgb = 20, (255, 0, 0)
    d.mark_assumed(["brightness", "rgb"], now=NOW + 10)
    d = merge_searchlist({MAC: d}, [snapshot(80, 45, (0, 0, 255))], now=NOW + 300)[MAC]
    assert (d.brightness, d.rgb) == (20, (255, 0, 0))


def test_matching_theme_does_not_release_stale_rgb_protection():
    d = commanded()
    d = merge_searchlist({MAC: d}, [snapshot(80, 45)], now=NOW + 300)[MAC]
    assert d.theme == 45 and d.rgb == (0, 0, 255)
    assert "rgb" in d.assumed_fields and "theme" in d.assumed_fields


def test_missing_rgb_does_not_release_colour_guard_or_baseline_history():
    d = commanded()
    d = merge_searchlist({MAC: d}, [snapshot(80, 45, None)], now=NOW + 1)[MAC]
    assert "theme" in d.assumed_fields and "rgb" in d.assumed_fields
    assert "partial_snapshot" in d.snapshot_decisions
    d = merge_searchlist({MAC: d}, [snapshot(80, 6, None)], now=NOW + 2)[MAC]
    assert d.theme == 45 and d.rgb == (0, 0, 255)


def test_full_catchup_releases_guard_then_allows_later_app_change():
    d = commanded()
    d = merge_searchlist({MAC: d}, [snapshot(80, 45, (0, 0, 255))], now=NOW + 1)[MAC]
    assert not d.assumed_fields
    assert not d.snapshot_stale
    d = merge_searchlist({MAC: d}, [snapshot(10, 13, (255, 0, 0))], now=NOW + 2)[MAC]
    assert (d.brightness, d.theme, d.rgb) == (10, 13, (255, 0, 0))


def test_unknown_baseline_remains_conservative_and_explained():
    d = NomaDevice(MAC, brightness=80, theme=45, rgb=(0, 0, 255))
    d.mark_assumed(["brightness", "theme", "rgb"], now=NOW)
    d = merge_searchlist({MAC: d}, [snapshot(40, 21, (255, 0, 0))], now=NOW + 300)[MAC]
    assert d.brightness == 80
    assert "unknown_baseline" in d.snapshot_decisions


def test_json_roundtrip_normalizes_rgb_baselines_and_bounds_history():
    d = commanded()
    record = {"brightness": d.brightness, "rgb": d.rgb,
              "snapshot_values": d.snapshot_values,
              "snapshot_targets": d.snapshot_targets,
              "snapshot_stale": d.snapshot_stale}
    cleaned = clean_assumed_state(json.loads(json.dumps(record)))
    assert cleaned["snapshot_values"]["rgb"] == (255, 255, 255)
    assert cleaned["snapshot_targets"]["rgb"] == (0, 0, 255)
    assert clean_assumed_state({"brightness": 20, "snapshot_values": {"token": "private"}})["snapshot_values"] == {}
    history = clean_assumed_state({"brightness": 20, "snapshot_stale": {"brightness": list(range(100))}})
    assert len(history["snapshot_stale"]["brightness"]) == 32
    assert history["snapshot_overflow"] == ["brightness"]


def test_snapshot_logs_explain_decisions_without_identifiers_or_values(caplog):
    with caplog.at_level(logging.DEBUG):
        d = merge_searchlist({MAC: commanded()}, [snapshot()], now=NOW + 300)[MAC]
    assert "known_stale" in caplog.text and "target_slot=" in caplog.text
    assert MAC not in caplog.text
    assert "255" not in caplog.text
    assert "snapshot_values" not in caplog.text
    diagnostics = _snapshot_status(SimpleNamespace(devices={MAC: d}))
    assert diagnostics[0]["decisions"] == d.snapshot_decisions
    assert MAC not in json.dumps(diagnostics)
    assert "snapshot_stale" not in json.dumps(diagnostics)


def test_fresh_parsed_account_list_initializes_raw_baseline():
    devices = parse_searchlist({"devices": [{"mac": MAC, "mode": 6, "brightness": 100}]})
    d = merge_searchlist({}, devices, now=NOW)[MAC]
    assert d.snapshot_values["theme"] == 6
    assert d.snapshot_values["brightness"] == 100


def test_snapshot_of_ha_command_cannot_undo_newer_genuine_app_report():
    from custom_components.noma_connect.api import NomaClient
    from custom_components.noma_connect.protocol import StateUpdate

    c = NomaClient(None, "", "")
    d = commanded()
    c.devices = {MAC: d}
    c._apply_updates([StateUpdate(MAC, {"brightness": 40, "theme": 45, "rgb": (255, 0, 0)})])
    # Reports apply immediately even while HA's prior command is protected.
    assert (d.brightness, d.rgb) == (40, (255, 0, 0))
    d = merge_searchlist(c.devices, [snapshot(80, 45, (0, 0, 255))])[MAC]
    assert (d.brightness, d.rgb) == (40, (255, 0, 0))


def test_previous_report_value_is_held_when_account_lags_newer_report():
    d = merge_searchlist({}, [snapshot()], now=NOW)[MAC]
    d.mark_reported(["brightness"], now=NOW)
    d.brightness = 50
    d.mark_reported(["brightness"], now=NOW + 1)
    d.brightness = 30
    d = merge_searchlist({MAC: d}, [snapshot(50)], now=NOW + 300)[MAC]
    assert d.brightness == 30
    assert "brightness" in d.snapshot_decisions["known_stale"]


def test_restored_baseline_holds_discovery_defaults_but_accepts_distinct_app_change():
    from custom_components.noma_connect.coordinator import NomaCoordinator
    from custom_components.noma_connect.api import NomaClient
    from custom_components.noma_connect.local_cache import assumed_device_key

    d = commanded()
    record = clean_assumed_state(json.loads(json.dumps({
        "brightness": d.brightness, "theme": d.theme, "rgb": d.rgb,
        "assumed_fields": d.assumed_fields,
        "snapshot_values": d.snapshot_values,
        "snapshot_targets": d.snapshot_targets,
        "snapshot_stale": d.snapshot_stale,
    })))
    c = NomaClient(None, "", "")
    c.devices = {MAC: snapshot()}
    coordinator = object.__new__(NomaCoordinator)
    coordinator.client = c
    coordinator._assumed_states = {assumed_device_key(MAC): record}
    coordinator._assumed_applied = set()
    coordinator._apply_assumed_state()
    c.devices = merge_searchlist(c.devices, [snapshot()])
    assert c.devices[MAC].brightness == 80
    c.devices = merge_searchlist(c.devices, [snapshot(40, 45, (255, 0, 0))])
    assert (c.devices[MAC].brightness, c.devices[MAC].rgb) == (40, (255, 0, 0))


@pytest.mark.asyncio
async def test_failed_command_restores_snapshot_guard_history(monkeypatch):
    import copy
    import custom_components.noma_connect.api as module

    monkeypatch.setattr(module, "CONTROL_VERIFY_TIMEOUT", 0.002)
    monkeypatch.setattr(module, "CONTROL_VERIFY_REASK_INTERVAL", 0.001)
    monkeypatch.setattr(module, "CONTROL_VERIFY_GRACE", 0)
    c = module.NomaClient(None, "", "")
    d = commanded()
    d.hub_mac = "AABBCCDDEEFF"
    c.devices = {MAC: d}
    c._mqtt = SimpleNamespace(connected=True, publish=lambda endpoint, payload: None)
    c.hub_status_path.interval = 0
    before = copy.deepcopy((d.snapshot_values, d.snapshot_targets, d.snapshot_stale))
    with pytest.raises(module.NomaApiError):
        await c.async_control(d, lambda target: c.set_brightness(target, 20))
    assert (d.snapshot_values, d.snapshot_targets, d.snapshot_stale) == before
    assert d.brightness == 80


def test_history_limit_does_not_misclassify_a_forgotten_command_as_app_change():
    from custom_components.noma_connect.protocol import SNAPSHOT_HISTORY_LIMIT

    d = commanded()
    for index in range(SNAPSHOT_HISTORY_LIMIT + 5):
        d.brightness = index
        d.mark_assumed(["brightness"], now=NOW + index)
    assert "brightness" in d.snapshot_overflow
    latest = d.brightness
    # Value 1 belonged to an older command but has fallen out of history.
    d = merge_searchlist({MAC: d}, [snapshot(1)], now=NOW + 300)[MAC]
    assert d.brightness == latest
    assert "brightness" in d.snapshot_decisions["history_limit"]
