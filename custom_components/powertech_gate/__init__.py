"""Powertech PW200 integration."""

from __future__ import annotations

import asyncio
import logging
import ssl

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr

from .api import PW200Client
from .const import (
    CONF_CA_PATH,
    CONF_CERT_PATH,
    CONF_DEVICE_LABEL,
    CONF_DEVICE_TYPE,
    CONF_ENDPOINT,
    CONF_KEY_PATH,
    CONF_REFRESH_INTERVAL,
    CONF_SOURCE_ID,
    CONF_THING_ID,
    DEFAULT_REFRESH_INTERVAL,
    DEFAULT_SOURCE_ID,
    DOMAIN,
)
from .device import format_mac

PLATFORMS = [Platform.COVER, Platform.SENSOR, Platform.BINARY_SENSOR]
_LOGGER = logging.getLogger(__name__)


def _create_client(hass: HomeAssistant, entry: ConfigEntry) -> PW200Client:
    """Create Paho/TLS client outside HA's event loop."""
    return PW200Client(
        endpoint=entry.data[CONF_ENDPOINT],
        thing_id=entry.data[CONF_THING_ID],
        source_id=entry.data.get(CONF_SOURCE_ID, DEFAULT_SOURCE_ID),
        cert_path=entry.data[CONF_CERT_PATH],
        key_path=entry.data[CONF_KEY_PATH],
        ca_path=(entry.data.get(CONF_CA_PATH) or None),
        event_loop=hass.loop,
        device_label=entry.data.get(CONF_DEVICE_LABEL) or entry.title,
        device_type=entry.data.get(CONF_DEVICE_TYPE),
    )


async def _async_stop_client_safely(hass: HomeAssistant, client: PW200Client) -> None:
    """Stop a partially started client without hiding the original setup error."""
    try:
        await hass.async_add_executor_job(client.stop)
    except Exception:
        _LOGGER.error("Could not stop Powertech client after setup failure")


async def _async_periodic_shadow_refresh(hass: HomeAssistant, client: PW200Client, interval: int, *, sleep=asyncio.sleep) -> None:
    """Keep refreshing after ordinary transient errors; cancellation still propagates."""
    while True:
        await sleep(max(15, interval))
        if client.is_connected:
            try:
                await hass.async_add_executor_job(client.request_shadow)
            except Exception:
                # The underlying MQTT error may contain private topic metadata.
                _LOGGER.warning("Powertech periodic shadow refresh failed")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Powertech PW200."""
    try:
        client = await hass.async_add_executor_job(_create_client, hass, entry)
    except (FileNotFoundError, PermissionError, ssl.SSLError):
        # Core may log the chained exception; TLS errors can include private paths.
        # Preserve the permanent vs retryable classification without raw detail.
        raise ConfigEntryError(
            "Powertech certificate, key, or CA file is missing, unreadable, or invalid"
        ) from None
    except OSError:
        raise ConfigEntryError("Powertech TLS credentials could not be loaded") from None

    try:
        await hass.async_add_executor_job(client.start)
    except ssl.SSLError:
        await _async_stop_client_safely(hass, client)
        raise ConfigEntryError(
            "Powertech TLS connection failed because the configured certificate or key was rejected"
        ) from None
    except OSError:
        await _async_stop_client_safely(hass, client)
        raise ConfigEntryNotReady(
            "Powertech AWS IoT endpoint is temporarily unavailable"
        ) from None

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = client
    client.status_feedback_enabled = True

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        await _async_stop_client_safely(hass, client)
        raise

    @callback
    def _sync_device_registry() -> None:
        """Push runtime metadata learned from the AWS shadow to HA."""
        try:
            registry = dr.async_get(hass)
            get_by_identifier = getattr(registry, "async_get_device_by_identifier", None)
            if get_by_identifier is not None:
                device = get_by_identifier((DOMAIN, client.thing_id), entry.entry_id)
            else:
                device = registry.async_get_device(identifiers={(DOMAIN, client.thing_id)})
            if device is None:
                return
            changes = {
                "manufacturer": "Powertech",
                "model": client.display_model,
                "sw_version": client.state.wbt_version,
                "serial_number": client.thing_id,
                "configuration_url": "https://powertech-automation.com/home/en-US",
            }
            mac = format_mac(client.state.wifi_mac)
            if mac:
                wanted_connection = (dr.CONNECTION_NETWORK_MAC, mac.lower())
                current_connections = set(device.connections)
                if wanted_connection not in current_connections:
                    current_connections.add(wanted_connection)
                    changes["new_connections"] = current_connections
            registry.async_update_device(device.id, **changes)
        except Exception:
            _LOGGER.error("Could not refresh Powertech device registry metadata")

    remove_registry_listener = client.add_listener(_sync_device_registry)
    hass.data[DOMAIN][entry.entry_id + "_remove_registry_listener"] = remove_registry_listener
    _sync_device_registry()

    interval = int(entry.options.get(CONF_REFRESH_INTERVAL, DEFAULT_REFRESH_INTERVAL))
    entry.async_create_background_task(
        hass,
        _async_periodic_shadow_refresh(hass, client, interval),
        f"{DOMAIN}_{entry.entry_id}_shadow_refresh",
    )
    entry.async_create_background_task(
        hass, client.status_poller.run(hass.async_add_executor_job),
        f"{DOMAIN}_{entry.entry_id}_status_poll",
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload Powertech PW200."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        remove_listener = hass.data[DOMAIN].pop(
            entry.entry_id + "_remove_registry_listener", None
        )
        if remove_listener:
            remove_listener()
        client = hass.data[DOMAIN].pop(entry.entry_id)
        await hass.async_add_executor_job(client.stop)
    return unload_ok
