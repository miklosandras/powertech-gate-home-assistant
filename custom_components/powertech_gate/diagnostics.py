"""Diagnostics for Powertech Gate."""

from __future__ import annotations

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .api import PW200Client
from .const import DOMAIN

TO_REDACT = {
    "cert_path",
    "key_path",
    "ca_path",
    "endpoint",
    "source_id",
    "thing_id",
    "username",
    "password",
    "access_token",
    "refresh_token",
    "pin",
    "private_key",
    "certificate",
    "device_label",
}

DEVICE_TO_REDACT = {
    "name",
    "device_info",
    "thing_id",
    "ip_address",
    "wifi_mac",
    "raw_status",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict:
    """Return privacy-conscious diagnostics for a config entry."""
    client: PW200Client = hass.data[DOMAIN][entry.entry_id]
    state = client.state
    connected = client.is_connected
    access_mode_feedback = client.uses_access_mode_feedback
    # MQTT callbacks may replace the snapshot while diagnostics are collected.
    live_feedback_available = (
        access_mode_feedback and connected and client.live_feedback_available
        and state is client.state
    )
    if not access_mode_feedback:
        feedback_state = "not_applicable"
    elif live_feedback_available:
        feedback_state = "fresh"
    elif not connected or state.feedback_updated_at is None or state is not client.state:
        feedback_state = "unavailable"
    else:
        feedback_state = "stale"
    hide_feedback = access_mode_feedback and not live_feedback_available

    config_entry = async_redact_data(dict(entry.data), TO_REDACT)

    device = async_redact_data(
        {
            "name": client.display_name,
            "model": client.display_model,
            "pedestrian_supported": entry.data.get("pedestrian_supported"),
            "experimental_model": entry.data.get("experimental_model"),
            "protocol_validated": entry.data.get("protocol_validated"),
            "pin_verified": entry.data.get("pin_verified"),
            "thing_id": client.thing_id,
            "firmware": state.wbt_version,
            "uart_version": state.uart_version,
            "device_info": state.device_info,
            "device_info_present": bool(state.device_info),
            "online": state.online,
            "ip_address": state.ip_address,
            "wifi_mac": state.wifi_mac,
            "position": None if hide_feedback else state.position,
            "status_text": None if hide_feedback else state.status_text,
            "opening_mode": "unknown" if hide_feedback else state.opening_mode,
            "feedback_state": feedback_state,
            "live_feedback_available": live_feedback_available,
            "raw_status": state.raw_status,
            "mqtt_connected": connected,
            "last_disconnect_reason": client.last_disconnect_reason,
        },
        DEVICE_TO_REDACT,
    )

    return {
        "config_entry": config_entry,
        "device": device,
        "status_polling": client.status_poller.snapshot(),
    }
