"""Diagnostics for Powertech Gate."""

from __future__ import annotations

import re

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


BOOLEAN_FIELDS = (
    "pedestrian_supported",
    "experimental_model",
    "protocol_validated",
    "pin_verified",
)


def _safe_model(value: object) -> str | None:
    """Keep model-shaped identifiers, not arbitrary device metadata."""
    if isinstance(value, str) and re.fullmatch(r"(?:PS[0-9]{5}[A-Z]{0,2}|WBT[0-9]{2})", value):
        return value
    return None


def _safe_firmware(value: object) -> str | None:
    """Keep short, version-shaped identifiers only."""
    if isinstance(value, str) and re.fullmatch(r"[VP]?[0-9]{1,3}(?:\.[0-9]{1,3}){0,3}", value):
        return value
    return None


def _safe_bool(value: object) -> bool | None:
    return value if type(value) is bool else None


def _safe_disconnect_reason(value: object) -> str | None:
    """Retain the string field without exporting free-form reason text."""
    if value is None:
        return None
    if type(value) is str and re.fullmatch(r"(?:0|[1-9][0-9]{0,2})", value):
        if int(value) <= 255:
            return value
    return "unknown"


def _safe_config(data) -> dict:
    """Export only known configuration fields; extensions may contain secrets."""
    config = {key: data[key] for key in TO_REDACT if key in data}
    for key in BOOLEAN_FIELDS:
        if key in data:
            config[key] = _safe_bool(data[key])
    if "device_type" in data:
        config["device_type"] = _safe_model(data["device_type"])
    if "setup_method" in data:
        method = data["setup_method"]
        config["setup_method"] = method if method in ("manual", "account") else None
    return async_redact_data(config, TO_REDACT)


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
    metadata_invalid = state.feedback_metadata_invalid
    if metadata_invalid:
        feedback_state = "unavailable"
    elif not access_mode_feedback:
        feedback_state = "not_applicable"
    elif live_feedback_available:
        feedback_state = "fresh"
    elif not connected or state.feedback_updated_at is None or state is not client.state:
        feedback_state = "unavailable"
    else:
        feedback_state = "stale"
    hide_feedback = metadata_invalid or (access_mode_feedback and not live_feedback_available)

    config_entry = _safe_config(entry.data)

    device = async_redact_data(
        {
            "name": client.display_name,
            "model": _safe_model(client.display_model),
            "pedestrian_supported": _safe_bool(entry.data.get("pedestrian_supported")),
            "experimental_model": _safe_bool(entry.data.get("experimental_model")),
            "protocol_validated": _safe_bool(entry.data.get("protocol_validated")),
            "pin_verified": _safe_bool(entry.data.get("pin_verified")),
            "thing_id": client.thing_id,
            "firmware": _safe_firmware(state.wbt_version),
            "uart_version": (state.uart_version if type(state.uart_version) is int
                             and 0 <= state.uart_version <= 255 else None),
            "device_info": state.device_info,
            "device_info_present": bool(state.device_info),
            "online": _safe_bool(state.online),
            "ip_address": state.ip_address,
            "wifi_mac": state.wifi_mac,
            "position": None if hide_feedback else state.position,
            "status_text": None if hide_feedback else state.status_text,
            "opening_mode": "unknown" if hide_feedback else state.opening_mode,
            "feedback_state": feedback_state,
            "feedback_metadata_invalid": metadata_invalid,
            "live_feedback_available": live_feedback_available,
            "raw_status": state.raw_status,
            "mqtt_connected": connected,
            "last_disconnect_reason": _safe_disconnect_reason(client.last_disconnect_reason),
        },
        DEVICE_TO_REDACT,
    )

    return {
        "config_entry": config_entry,
        "device": device,
        "status_polling": client.status_poller.snapshot(),
    }
