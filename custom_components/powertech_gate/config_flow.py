"""Config flow for Powertech PW200."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import slugify

from .api import PW200Client
from .backend import (
    CannotConnect,
    CertificateProvisionError,
    InvalidAuth,
    PolicyAttachError,
    PowertechDevice,
    UnsupportedOuranosTransport,
    discard_candidate_credentials,
    get_devices,
    login,
    provision,
)
from .const import (
    CONF_CA_PATH,
    CONF_CERT_PATH,
    CONF_DEVICE_LABEL,
    CONF_DEVICE_TYPE,
    CONF_PED_SUPPORTED,
    CONF_EXPERIMENTAL_MODEL,
    CONF_PROTOCOL_VALIDATED,
    CONF_PIN_VERIFIED,
    CONF_ENDPOINT,
    CONF_KEY_PATH,
    CONF_REFRESH_INTERVAL,
    CONF_ENABLE_DEBUG_ATTRIBUTES,
    CONF_SETUP_METHOD,
    CONF_SOURCE_ID,
    CONF_THING_ID,
    DEFAULT_ENDPOINT,
    DEFAULT_SOURCE_ID,
    DEFAULT_REFRESH_INTERVAL,
    DOMAIN,
    SETUP_ACCOUNT,
    SETUP_MANUAL,
)

_LOGGER = logging.getLogger(__name__)
# Keep activation ownership separate from integration runtime data, which is
# removed during config-entry reload/unload.
_ACTIVE_RECONFIGURATIONS = f"{DOMAIN}.active_reconfigurations"
_RUNTIME_READY_TIMEOUT = 15.0


def _device_fingerprint(value: object) -> str:
    """Return a non-reversible short identifier for logs."""
    return hashlib.sha256(
        str(value).encode("utf-8")
    ).hexdigest()[:10]


class PowertechPW200ConfigFlow(
    config_entries.ConfigFlow,
    domain=DOMAIN,
):
    """Powertech PW200 config flow."""

    # Keep VERSION 1 so existing v0.4.x config entries
    # remain compatible without migration.
    VERSION = 1

    def __init__(self) -> None:
        self._access_token: str | None = None
        self._devices: dict[
            str,
            PowertechDevice,
        ] = {}
        self._pending_title: str | None = None
        self._pending_data: dict[str, Any] | None = None
        self._pending_expected_pin: str | None = None
        self._pending_reconfigure_entry_id: str | None = None
        self._pending_reconfigure_original_data: dict[str, Any] | None = None
        self._pending_credentials: tuple[str, str] | None = None
        self._credential_task: asyncio.Task | None = None
        self._flow_removed = False

    def _credentials_base(self) -> str:
        return self.hass.config.path("powertech_gate", "accounts")

    async def _async_discard_candidate(self, cert_path: str, key_path: str) -> None:
        """Never remove a pair referenced by an existing config entry."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if (entry.data.get(CONF_CERT_PATH) == cert_path
                    or entry.data.get(CONF_KEY_PATH) == key_path):
                return
        try:
            await self.hass.async_add_executor_job(
                discard_candidate_credentials, self._credentials_base(), cert_path, key_path
            )
        except (OSError, ValueError):
            _LOGGER.warning("Could not clean unused Powertech credential candidate")

    @callback
    def _async_discard_uncommitted(self) -> None:
        """Dispose of our pair, after any in-flight validation has finished."""
        if self._pending_credentials is not None:
            self.hass.async_create_task(
                self._async_discard_candidate(*self._pending_credentials)
            )
            self._pending_credentials = None
        if (task := self._credential_task) is not None:
            self._credential_task = None

            def discard_when_ready(done: asyncio.Task) -> None:
                try:
                    _, cert_path, key_path, *_ = done.result()
                except (Exception, asyncio.CancelledError):
                    return  # Preparation handles failures after file creation.
                self.hass.async_create_task(self._async_discard_candidate(cert_path, key_path))

            task.add_done_callback(discard_when_ready)

    @callback
    def async_remove(self) -> None:
        """Clear temporary credentials and secrets when the flow is removed."""
        self._flow_removed = True
        self._async_discard_uncommitted()
        self._access_token = None
        self._devices.clear()
        self._pending_data = None
        self._pending_expected_pin = None
        self._pending_title = None
        self._pending_reconfigure_entry_id = None
        self._pending_reconfigure_original_data = None

    async def _async_prepare_credentials(
        self, access_token: str, device: PowertechDevice, ca_path: str | None,
    ) -> tuple[str, str, str, bool, dict[str, bool], str | None]:
        """Provision a separate pair and validate it before any entry update."""
        endpoint, cert_path, key_path = await self.hass.async_add_executor_job(
            lambda: provision(
                access_token=access_token,
                device=device,
                credentials_base_directory=self._credentials_base(),
            )
        )
        try:
            await self.hass.async_add_executor_job(
                PW200Client.validate_files, cert_path, key_path, ca_path
            )
            valid, capabilities, expected_pin = await self._async_validate_candidate(
                endpoint=endpoint, thing_id=device.uuid,
                cert_path=cert_path, key_path=key_path,
                device_label=device.label, device_type=device.device_type, ca_path=ca_path,
            )
        except BaseException:
            await self._async_discard_candidate(cert_path, key_path)
            raise
        return endpoint, cert_path, key_path, valid, capabilities, expected_pin

    async def _async_prepare_candidate(
        self, access_token: str, device: PowertechDevice, ca_path: str | None = None,
    ) -> tuple[str, str, str, bool, dict[str, bool], str | None]:
        """Keep ownership until preparation completes even if the request is cancelled."""
        if self._flow_removed:
            raise asyncio.CancelledError
        if self._credential_task is not None or self._pending_credentials is not None:
            raise RuntimeError("Powertech credential preparation is already pending")
        task = self.hass.async_create_task(
            self._async_prepare_credentials(access_token, device, ca_path)
        )
        self._credential_task = task
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            self._async_discard_uncommitted()
            raise
        except Exception:
            self._credential_task = None
            raise
        if self._credential_task is not task:
            # An explicit flow abort took ownership of cleanup while we waited.
            raise asyncio.CancelledError
        self._credential_task = None
        self._pending_credentials = (result[1], result[2])
        return result

    def _retain_candidate(self, result: FlowResult) -> FlowResult:
        """Transfer ownership to the entry after successful validation/PIN."""
        self._pending_credentials = None
        return result

    async def _async_wait_for_runtime_ready(self, entry: config_entries.ConfigEntry) -> bool:
        """Bound initial broker/subscription readiness after a successful reload."""
        try:
            async with asyncio.timeout(_RUNTIME_READY_TIMEOUT):
                while entry.state is config_entries.ConfigEntryState.LOADED:
                    client = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
                    if isinstance(client, PW200Client) and client.runtime_mqtt_ready:
                        return True
                    await asyncio.sleep(0.1)
        except TimeoutError:
            _LOGGER.warning("Powertech MQTT readiness not confirmed after credential reload")
        return False

    async def _async_apply_reconfiguration(
        self, entry: config_entries.ConfigEntry, original_data: dict[str, Any],
        data: dict[str, Any], candidate: tuple[str, str],
    ) -> str:
        """Activate a validated pair, restoring the previous data on reload failure."""
        manager = self.hass.config_entries

        def has_data(expected: dict[str, Any]) -> bool:
            return manager.async_get_entry(entry.entry_id) is entry and dict(entry.data) == expected

        async def reload_entry() -> bool:
            try:
                reloaded = await manager.async_reload(entry.entry_id)
            except Exception:
                _LOGGER.warning("Powertech entry reload failed during credential reconfiguration")
                return False
            expected_state = (
                config_entries.ConfigEntryState.NOT_LOADED if entry.disabled_by
                else config_entries.ConfigEntryState.LOADED
            )
            if not reloaded or entry.state is not expected_state:
                return False
            # A disabled entry intentionally has no live runtime.
            if entry.disabled_by:
                return True
            return await self._async_wait_for_runtime_ready(entry)

        # Checking the snapshot alone is insufficient: another activation can
        # temporarily expose its new entry data before its reload has succeeded.
        # Claim ownership before any await and retain it through rollback.
        active = self.hass.data.setdefault(_ACTIVE_RECONFIGURATIONS, set())
        if entry.entry_id in active or not has_data(original_data):
            await self._async_discard_candidate(*candidate)
            return "reconfigure_conflict"
        active.add(entry.entry_id)

        try:
            try:
                manager.async_update_entry(entry, data=data)
            except Exception:
                # The update may have raised after changing the in-memory data
                # or scheduling a persistent save. Never delete either pair.
                _LOGGER.warning("Powertech entry data update failed during reconfiguration")
                if has_data(data):
                    try:
                        manager.async_update_entry(entry, data=original_data)
                    except Exception:
                        _LOGGER.warning("Powertech entry data restore failed during reconfiguration")
                    else:
                        if has_data(original_data):
                            await reload_entry()
                return "reconfigure_update_failed"
            reloaded = await reload_entry()
            if not has_data(data):
                return "reconfigure_conflict"
            if reloaded:
                return "reconfigure_successful"

            try:
                manager.async_update_entry(entry, data=original_data)
            except Exception:
                _LOGGER.warning("Powertech entry data restore failed during reconfiguration")
                return "reconfigure_update_failed"
            restored = await reload_entry()
            if not has_data(original_data):
                return "reconfigure_conflict"
            if restored:
                await self._async_discard_candidate(*candidate)
                return "reconfigure_rolled_back"

            # A runtime may still reference either pair. Retain both on uncertainty.
            _LOGGER.warning("Powertech entry reload failed after restoring previous credentials")
            return "reconfigure_rollback_failed"
        except asyncio.CancelledError:
            # On shutdown retain both pairs; restore the saved data if still ours.
            if has_data(data):
                try:
                    manager.async_update_entry(entry, data=original_data)
                except Exception:
                    _LOGGER.warning("Powertech entry data restore failed during cancellation")
            raise
        finally:
            active.discard(entry.entry_id)

    async def _async_finish_reconfiguration(
        self, entry: config_entries.ConfigEntry, original_data: dict[str, Any] | None,
        data: dict[str, Any],
    ) -> FlowResult:
        """Transfer cleanup ownership to a task before committing the new data."""
        if original_data is None or self._pending_credentials is None:
            return self.async_abort(reason="account_session_lost")
        candidate = self._pending_credentials
        self._pending_credentials = None
        # A cancelled UI request must not interrupt activation or rollback.
        task = self.hass.async_create_task(
            self._async_apply_reconfiguration(entry, original_data, data, candidate)
        )
        reason = await asyncio.shield(task)
        return self.async_abort(reason=reason)

    async def async_step_user(
        self,
        user_input=None,
    ) -> FlowResult:
        """Choose automatic or manual setup."""
        return self.async_show_menu(
            step_id="user",
            menu_options=[
                "account",
                "manual",
            ],
        )

    async def async_step_account(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Log in with a Powertech/EyeOpen account."""
        errors: dict[str, str] = {}

        if user_input is not None:
            username = user_input[
                "username"
            ].strip()
            password = user_input[
                "password"
            ]

            try:
                access_token = (
                    await self.hass.async_add_executor_job(
                        login,
                        username,
                        password,
                    )
                )

                devices = (
                    await self.hass.async_add_executor_job(
                        get_devices,
                        access_token,
                    )
                )

            except InvalidAuth:
                errors["base"] = "invalid_auth"

            except UnsupportedOuranosTransport:
                errors["base"] = "unsupported_ouranos"

            except CannotConnect:
                errors["base"] = "cannot_connect"

            except Exception:
                # Backend exceptions may contain credentials or private URLs.
                _LOGGER.error("Unexpected Powertech login error")
                errors["base"] = "unknown"

            else:
                if not devices:
                    errors["base"] = "no_devices"
                else:
                    # Store only in-memory for the remainder
                    # of this config flow. Password is discarded.
                    self._access_token = access_token
                    self._devices = {
                        device.uuid: device
                        for device in devices
                    }

                    if len(devices) == 1:
                        return (
                            await self._async_provision_device(
                                devices[0]
                            )
                        )

                    return (
                        await self.async_step_device()
                    )

        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "username"
                    ): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.TEXT,
                        )
                    ),
                    vol.Required(
                        "password"
                    ): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_device(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Select one Powertech IoT device."""
        if (
            not self._devices
            or self._access_token is None
        ):
            return self.async_abort(
                reason="account_session_lost"
            )

        if user_input is not None:
            device = self._devices.get(
                user_input["device"]
            )

            if device is None:
                return self.async_abort(
                    reason="account_session_lost"
                )

            return (
                await self._async_provision_device(
                    device
                )
            )

        options = [
            SelectOptionDict(
                value=device.uuid,
                label=device.label,
            )
            for device in sorted(
                self._devices.values(),
                key=lambda item: (
                    item.label.lower()
                ),
            )
        ]

        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "device"
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            mode=(
                                SelectSelectorMode.DROPDOWN
                            ),
                        )
                    )
                }
            ),
        )

    async def _async_validate_candidate(
        self,
        *,
        endpoint: str,
        thing_id: str,
        cert_path: str,
        key_path: str,
        device_label: str,
        device_type: str | None,
        ca_path: str | None = None,
    ) -> tuple[bool, dict[str, bool], str | None]:
        """Validate the AWS/WBT shadow without moving the gate."""
        client = await self.hass.async_add_executor_job(
            lambda: PW200Client(
                endpoint=endpoint,
                thing_id=thing_id,
                source_id=DEFAULT_SOURCE_ID,
                cert_path=cert_path,
                key_path=key_path,
                ca_path=ca_path,
                event_loop=self.hass.loop,
                device_label=device_label,
                device_type=device_type,
            )
        )

        try:
            await self.hass.async_add_executor_job(client.start)
            valid, _ = await self.hass.async_add_executor_job(
                client.wait_for_shadow_capabilities,
                12.0,
            )
        finally:
            await self.hass.async_add_executor_job(client.stop)

        # Read the final observation after the candidate's MQTT loop stops.
        # A malformed update after the wait cannot become a successful
        # no-PIN flow, and a timeout cannot become success.
        current_valid, capabilities, expected_pin = await self.hass.async_add_executor_job(
            client.shadow_validation_result
        )
        valid = valid and current_valid
        _LOGGER.debug(
            "Powertech candidate validation fingerprint=%s valid=%s capabilities=%s",
            _device_fingerprint(thing_id),
            valid,
            capabilities,
        )
        return valid, capabilities, expected_pin

    async def _async_provision_device(
        self,
        device: PowertechDevice,
    ) -> FlowResult:
        """Create AWS cert, attach policy, store cert/key."""
        assert self._access_token is not None

        await self.async_set_unique_id(
            slugify(device.uuid)
        )
        self._abort_if_unique_id_configured()

        try:
            endpoint, cert_path, key_path, protocol_validated, capabilities, expected_pin = (
                await self._async_prepare_candidate(self._access_token, device)
            )
            if not protocol_validated:
                _LOGGER.warning(
                    "Powertech candidate rejected after passive shadow validation; "
                    "uuid=%s capabilities=%s",
                    _device_fingerprint(device.uuid),
                    capabilities,
                )
                return self.async_abort(
                    reason="unsupported_protocol"
                )

        except CertificateProvisionError:
            _LOGGER.error("Powertech certificate creation failed")
            return self.async_abort(
                reason="certificate_failed"
            )

        except PolicyAttachError:
            _LOGGER.error("Powertech AWS policy attach failed")
            return self.async_abort(
                reason="policy_failed"
            )

        except (CannotConnect, InvalidAuth):
            _LOGGER.error("Powertech backend provisioning failed")
            return self.async_abort(
                reason="cannot_connect"
            )

        except Exception:
            _LOGGER.error("Unexpected Powertech provisioning error")
            return self.async_abort(
                reason="provision_failed"
            )

        # IMPORTANT: username, password, access token, refresh token and PIN
        # are intentionally not persisted.
        pending_data = {
            CONF_SETUP_METHOD: SETUP_ACCOUNT,
            CONF_ENDPOINT: endpoint,
            CONF_THING_ID: device.uuid,
            CONF_SOURCE_ID: DEFAULT_SOURCE_ID,
            CONF_CERT_PATH: cert_path,
            CONF_KEY_PATH: key_path,
            CONF_CA_PATH: "",
            CONF_DEVICE_LABEL: device.label,
            CONF_DEVICE_TYPE: device.device_type or "",
            CONF_PED_SUPPORTED: device.pedestrian_supported,
            CONF_EXPERIMENTAL_MODEL: device.experimental_model,
            CONF_PROTOCOL_VALIDATED: True,
            CONF_PIN_VERIFIED: False,
        }

        if expected_pin is None:
            return self._retain_candidate(
                self.async_create_entry(title=device.label, data=pending_data)
            )

        self._pending_title = device.label
        self._pending_data = pending_data
        self._pending_expected_pin = expected_pin
        self._pending_reconfigure_entry_id = None
        return await self.async_step_pin()


    async def async_step_pin(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Verify the six-digit gate PIN against the current WBT shadow."""
        if self._pending_data is None or self._pending_expected_pin is None:
            return self.async_abort(reason="account_session_lost")

        errors: dict[str, str] = {}
        if user_input is not None:
            pin = str(user_input["pin"]).strip()
            if len(pin) != 6 or not pin.isdigit():
                errors["base"] = "invalid_pin_format"
            elif pin != self._pending_expected_pin:
                errors["base"] = "invalid_pin"
            else:
                data = {**self._pending_data, CONF_PIN_VERIFIED: True}
                self._pending_expected_pin = None
                self._pending_data = None

                if self._pending_reconfigure_entry_id is not None:
                    entry = self.hass.config_entries.async_get_entry(
                        self._pending_reconfigure_entry_id
                    )
                    self._pending_reconfigure_entry_id = None
                    original_data = self._pending_reconfigure_original_data
                    self._pending_reconfigure_original_data = None
                    if entry is None:
                        return self.async_abort(reason="account_session_lost")
                    return await self._async_finish_reconfiguration(entry, original_data, data)

                title = self._pending_title or "Powertech Gate"
                self._pending_title = None
                return self._retain_candidate(self.async_create_entry(title=title, data=data))

        return self.async_show_form(
            step_id="pin",
            data_schema=vol.Schema({
                vol.Required("pin"): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                )
            }),
            errors=errors,
        )

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Re-provision credentials using a Powertech/EyeOpen account."""
        entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        if entry is None:
            return self.async_abort(reason="account_session_lost")

        errors: dict[str, str] = {}

        if user_input is not None:
            if entry.entry_id in self.hass.data.get(_ACTIVE_RECONFIGURATIONS, ()):
                return self.async_abort(reason="reconfigure_conflict")
            original_data = dict(entry.data)
            try:
                access_token = await self.hass.async_add_executor_job(
                    login,
                    user_input["username"].strip(),
                    user_input["password"],
                )
                devices = await self.hass.async_add_executor_job(
                    get_devices,
                    access_token,
                )
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except UnsupportedOuranosTransport:
                errors["base"] = "unsupported_ouranos"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.error("Unexpected reconfigure login error")
                errors["base"] = "unknown"
            else:
                selected = next(
                    (
                        device
                        for device in devices
                        if device.uuid == original_data.get(CONF_THING_ID)
                    ),
                    None,
                )
                if selected is None:
                    errors["base"] = "device_not_in_account"
                else:
                    self._access_token = access_token
                    try:
                        endpoint, cert_path, key_path, protocol_validated, capabilities, expected_pin = (
                            await self._async_prepare_candidate(
                                access_token, selected, original_data.get(CONF_CA_PATH) or None
                            )
                        )
                    except CertificateProvisionError:
                        return self.async_abort(reason="certificate_failed")
                    except PolicyAttachError:
                        return self.async_abort(reason="policy_failed")
                    except (CannotConnect, InvalidAuth):
                        return self.async_abort(reason="cannot_connect")
                    except Exception:
                        _LOGGER.error("Unexpected reconfigure provisioning error")
                        return self.async_abort(reason="provision_failed")

                    if not protocol_validated:
                        _LOGGER.warning(
                            "Reconfigured Powertech candidate failed passive shadow "
                            "validation; uuid=%s capabilities=%s",
                            _device_fingerprint(selected.uuid),
                            capabilities,
                        )
                        return self.async_abort(
                            reason="unsupported_protocol"
                        )

                    new_data = {
                        **original_data,
                        CONF_ENDPOINT: endpoint,
                        CONF_CERT_PATH: cert_path,
                        CONF_KEY_PATH: key_path,
                        CONF_DEVICE_LABEL: selected.label,
                        CONF_DEVICE_TYPE: selected.device_type or "",
                        CONF_PED_SUPPORTED: selected.pedestrian_supported,
                        CONF_EXPERIMENTAL_MODEL: selected.experimental_model,
                        CONF_PROTOCOL_VALIDATED: True,
                        CONF_PIN_VERIFIED: False,
                    }

                    if expected_pin is None:
                        return await self._async_finish_reconfiguration(
                            entry, original_data, new_data
                        )

                    self._pending_title = entry.title
                    self._pending_data = new_data
                    self._pending_expected_pin = expected_pin
                    self._pending_reconfigure_entry_id = entry.entry_id
                    self._pending_reconfigure_original_data = original_data
                    return await self.async_step_pin()


        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required("username"): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.TEXT,
                        )
                    ),
                    vol.Required("password"): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the options flow."""
        return PowertechGateOptionsFlow(config_entry)

    async def async_step_manual(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Manual certificate fallback."""
        errors: dict[str, str] = {}

        if user_input is not None:
            ca_path = (
                user_input.get(
                    CONF_CA_PATH,
                    "",
                ).strip()
                or None
            )

            try:
                await self.hass.async_add_executor_job(
                    PW200Client.validate_files,
                    user_input[CONF_CERT_PATH],
                    user_input[CONF_KEY_PATH],
                    ca_path,
                )

            except FileNotFoundError:
                errors["base"] = "file_not_found"

            except Exception:
                _LOGGER.error("Manual certificate validation failed")
                errors[
                    "base"
                ] = "invalid_certificate"

            else:
                thing_id = user_input[
                    CONF_THING_ID
                ].strip()

                await self.async_set_unique_id(
                    slugify(thing_id)
                )
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=(
                        f"Powertech Gate "
                        f"({thing_id[:8]})"
                    ),
                    data={
                        CONF_SETUP_METHOD: (
                            SETUP_MANUAL
                        ),
                        CONF_ENDPOINT: user_input[
                            CONF_ENDPOINT
                        ].strip(),
                        CONF_THING_ID: thing_id,
                        CONF_SOURCE_ID: user_input[
                            CONF_SOURCE_ID
                        ].strip(),
                        CONF_CERT_PATH: user_input[
                            CONF_CERT_PATH
                        ].strip(),
                        CONF_KEY_PATH: user_input[
                            CONF_KEY_PATH
                        ].strip(),
                        CONF_CA_PATH: (
                            user_input.get(
                                CONF_CA_PATH,
                                "",
                            ).strip()
                        ),
                        CONF_PED_SUPPORTED: True,
                        CONF_EXPERIMENTAL_MODEL: False,
                        CONF_PROTOCOL_VALIDATED: True,
                        CONF_PIN_VERIFIED: False,
                    },
                )

        return self.async_show_form(
            step_id="manual",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ENDPOINT,
                        default=DEFAULT_ENDPOINT,
                    ): str,
                    vol.Required(
                        CONF_THING_ID
                    ): str,
                    vol.Required(
                        CONF_SOURCE_ID,
                        default=DEFAULT_SOURCE_ID,
                    ): str,
                    vol.Required(
                        CONF_CERT_PATH,
                        default=(
                            "/config/powertech_gate/"
                            "client.crt.pem"
                        ),
                    ): str,
                    vol.Required(
                        CONF_KEY_PATH,
                        default=(
                            "/config/powertech_gate/"
                            "client.key.pem"
                        ),
                    ): str,
                    vol.Optional(
                        CONF_CA_PATH,
                        default=(
                            "/config/powertech_gate/"
                            "AmazonRootCA1.pem"
                        ),
                    ): str,
                }
            ),
            errors=errors,
        )


class PowertechGateOptionsFlow(config_entries.OptionsFlow):
    """Options flow for Powertech Gate."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data=user_input,
            )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_REFRESH_INTERVAL,
                        default=self._entry.options.get(
                            CONF_REFRESH_INTERVAL,
                            DEFAULT_REFRESH_INTERVAL,
                        ),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=15, max=3600),
                    ),
                    vol.Optional(
                        CONF_ENABLE_DEBUG_ATTRIBUTES,
                        default=self._entry.options.get(
                            CONF_ENABLE_DEBUG_ATTRIBUTES,
                            False,
                        ),
                    ): bool,
                }
            ),
        )
