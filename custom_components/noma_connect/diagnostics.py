"""Diagnostics for NOMA Advanced Christmas.

Redaction policy: the account email, the password and any tokens are
fully redacted; device MAC addresses are partially masked (first 4 and
last 2 hex digits kept) because on this platform a MAC is effectively a
control credential.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import NomaCoordinator

REDACT_CONFIG_KEYS = {
    CONF_EMAIL,
    CONF_PASSWORD,
    "iq_email",
    "iq_password",
    "access_token",
    "refresh_token",
}


def _mask_mac(mac_key: str) -> str:
    if len(mac_key) <= 6:
        return "**"
    return f"{mac_key[:4]}****{mac_key[-2:]}"


def _snapshot_status(client):
    """Expose decision reasons/field names, never raw baseline histories."""
    from .protocol import SEARCHLIST_FIELDS, packet_identity

    reasons = {"initial", "unprotected", "caught_up", "new_snapshot",
               "known_stale", "unknown_baseline", "protection_expired", "partial_snapshot", "history_limit"}
    result = []
    for device in getattr(client, "devices", {}).values():
        decisions = {
            reason: [name for name in fields if name in SEARCHLIST_FIELDS]
            for reason, fields in getattr(device, "snapshot_decisions", {}).items()
            if reason in reasons and isinstance(fields, list)
        }
        if decisions:
            session, slot = packet_identity(device.key)
            result.append({"session": session, "target_slot": slot,
                           "decisions": decisions,
                           "assumed_fields": [name for name in device.assumed_fields
                                              if name in (*SEARCHLIST_FIELDS, "power")]})
    return result


def _local_startup_status(coordinator):
    if coordinator is None:
        return {}
    client = getattr(coordinator, "client", None)
    local = (
        getattr(client, "local", None)
        if client
        else getattr(coordinator, "local", None)
    )
    return {
        "startup_source": getattr(coordinator, "startup_source", "cloud"),
        "connection_mode": getattr(
            getattr(coordinator, "entry", None), "options", {}
        ).get("connection_mode", "auto"),
        "startup_discovery_failed": getattr(
            coordinator, "startup_discovery_failed", False
        ),
        "cloud_authenticated": bool(
            getattr(getattr(client, "rest", None), "access_token", None)
        )
        if client
        else getattr(coordinator, "cloud_authenticated", False),
        "snapshot_sync": _snapshot_status(client),
        "local_connections": len(local.connections)
        if client and local
        else sum(local.connected(serial) for serial in (coordinator.data or {}))
        if local
        else 0,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: NomaCoordinator = hass.data[DOMAIN][entry.entry_id]
    from .providers import is_iq

    if hasattr(coordinator, "coordinators"):
        return {
            "provider": "auto",
            "services": {
                provider: {
                    "status": status,
                    **_local_startup_status(coordinator.coordinators.get(provider)),
                    "device_count": len(coordinator.coordinators[provider].data or {})
                    if provider in coordinator.coordinators
                    else 0,
                }
                for provider, status in coordinator.status.items()
            },
        }
    if is_iq(entry):
        return {
            "provider": "noma_iq",
            **_local_startup_status(coordinator),
            "device_count": len(coordinator.data or {}),
            "devices": [
                {
                    "model": d.model,
                    "online": d.online,
                    "reported_properties": sorted(d.properties),
                }
                for d in (coordinator.data or {}).values()
            ],
        }
    client = coordinator.client

    devices = []
    for device in client.devices.values():
        devices.append(
            {
                "mac": _mask_mac(device.key),
                "name": device.name,
                "type_code": device.type_code,
                "is_hub": device.is_hub,
                "hub": _mask_mac(device.hub_mac.replace(":", "").upper())
                if device.hub_mac
                else None,
                "online": device.online,
                "power": device.power,
                "brightness": device.brightness,
                "theme": device.theme,
                "effect": device.effect,
                "speed": device.speed,
                "rgb": device.rgb,
            }
        )

    return {
        "config_entry": async_redact_data(dict(entry.data), REDACT_CONFIG_KEYS),
        **_local_startup_status(coordinator),
        "mqtt_connected": client.mqtt_connected,
        "device_count": len(devices),
        "devices": devices,
    }
