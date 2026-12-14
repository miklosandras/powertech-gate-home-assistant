"""Real Core config flows; synthetic backend, certificate validation and MQTT."""

import hashlib
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from homeassistant.config_entries import ConfigEntryState, SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.powertech_gate import api, backend, config_flow
from custom_components.powertech_gate.const import DEFAULT_SOURCE_ID, DOMAIN
from tests_core.test_core_diagnostics import ENCODED_PIN, SYNTHETIC_PIN
from tests_core.test_core_lifecycle import (
    ENDPOINT, SOURCE, THING, OfflineMQTT, connect, discover_uart, setup_test_gate,
)

LOGIN_INPUT = {"username": "synthetic-account", "password": "synthetic-password"}
TOKEN = "synthetic-access-token"
CREDENTIALS = (ENDPOINT, "synthetic-cert.pem", "synthetic-key.pem")


def install_account_fakes(
    monkeypatch, *, model="PS19001", pin=True, valid=True, existing=None, pin_value=ENCODED_PIN,
):
    """Use real discovery and candidate shadow parsing without any external I/O."""
    login = Mock(return_value=TOKEN)
    request = Mock(return_value={"admin_devices": [{
        "uuid": THING, "device_type": model, "endpoint": ENDPOINT,
    }]})
    provision = Mock(return_value=CREDENTIALS)
    validate_files = Mock()
    monkeypatch.setattr(config_flow, "login", login)
    monkeypatch.setattr(backend, "_request", request)
    monkeypatch.setattr(config_flow, "provision", provision)
    monkeypatch.setattr(api.PW200Client, "validate_files", validate_files)
    transports = existing if existing is not None else []
    first_candidate = len(transports)

    reported = {"DEV INFO": f"P190,{model}", "UART VER": 1}
    if valid:
        reported["DEV STATUS"] = "00,00,00,00"
    if pin:
        reported["WBT PIN"] = pin_value

    class CandidateMQTT(OfflineMQTT):
        """A validation session accepts only the read-only shadow GET."""

        def loop_start(self):
            super().loop_start()
            self.on_connect(self, None, None, SimpleNamespace(is_failure=False))
            for mid in range(1, len(self.subscriptions) + 1):
                self.on_subscribe(self, None, mid, [0])

        def publish(self, topic, payload, qos):
            if (topic, payload) != (f"$aws/things/{THING}/shadow/get", "{}"):
                self.rejected.append((topic, payload))
                raise AssertionError("Unexpected publish during candidate validation")
            result = super().publish(topic, payload, qos)
            message = SimpleNamespace(
                topic=f"$aws/things/{THING}/shadow/get/accepted",
                payload=json.dumps({"state": {"reported": reported}}).encode(),
                retain=False,
            )
            self.on_message(self, None, message)
            return result

    def create_transport(*args, **kwargs):
        # Subsequent instances are loaded entries, kept disconnected unless
        # a test explicitly simulates the connection.
        cls = CandidateMQTT if len(transports) == first_candidate else OfflineMQTT
        transport = cls(*args, **kwargs)
        transports.append(transport)
        return transport

    monkeypatch.setattr(api.mqtt, "Client", create_transport)
    if not valid or (pin and pin_value != ENCODED_PIN):
        # Advance only the API module's validation clock. No real 30s wait.
        clock = SimpleNamespace(now=100.0)
        clock.monotonic = lambda: clock.now
        clock.sleep = lambda delay: setattr(clock, "now", clock.now + delay)
        monkeypatch.setattr(api, "time", clock)
    return login, request, provision, validate_files, transports


async def account_flow(hass):
    """Drive the real HA menu and account forms."""
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] == FlowResultType.MENU
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "account"})
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "account"
    return await manager.async_configure(result["flow_id"], LOGIN_INPUT)


def assert_not_persisted(entry):
    for key in ("username", "password", "access_token", "refresh_token", "pin", "private_key"):
        assert key not in entry.data
    serialized = json.dumps(dict(entry.data))
    for value in (*LOGIN_INPUT.values(), TOKEN, SYNTHETIC_PIN, ENCODED_PIN):
        assert value not in serialized


def assert_candidate_stopped(transport):
    assert transport.started and transport.stopped and transport.disconnected
    assert transport.publishes
    assert all(publish == (f"$aws/things/{THING}/shadow/get", "{}")
               for publish in transport.publishes)
    assert not transport.rejected


async def test_account_config_flow_requires_correct_pin(hass, monkeypatch, caplog):
    """No config entry until the real shadow PIN is matched."""
    caplog.set_level(logging.DEBUG, logger=config_flow.__name__)
    login, request, provision, validate_files, transports = install_account_fakes(monkeypatch)
    result = await account_flow(hass)
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "pin"
    assert not hass.config_entries.async_entries(DOMAIN)
    login.assert_called_once_with(LOGIN_INPUT["username"], LOGIN_INPUT["password"])
    request.assert_called_once()
    provision.assert_called_once()
    validate_files.assert_called_once_with(CREDENTIALS[1], CREDENTIALS[2], None)
    candidate, = transports
    assert_candidate_stopped(candidate)

    manager = hass.config_entries.flow
    for pin, error in (("abc", "invalid_pin_format"), ("123456", "invalid_pin")):
        result = await manager.async_configure(result["flow_id"], {"pin": pin})
        assert result["type"] == FlowResultType.FORM and result["errors"]["base"] == error
        assert not hass.config_entries.async_entries(DOMAIN)

    result = await manager.async_configure(result["flow_id"], {"pin": SYNTHETIC_PIN})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry, = hass.config_entries.async_entries(DOMAIN)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["pin_verified"] is True
    assert entry.data["protocol_validated"] is True
    assert entry.data["pedestrian_supported"] is True
    assert entry.data["experimental_model"] is False
    assert_not_persisted(entry)
    assert len(transports) == 2 and not transports[1].publishes
    logs = "\n".join(record.getMessage() for record in caplog.records
                     if record.name == config_flow.__name__)
    assert "Powertech candidate validation" in logs
    assert hashlib.sha256(THING.encode()).hexdigest()[:10] in logs
    for marker in (THING[:8], *LOGIN_INPUT.values(), TOKEN, SYNTHETIC_PIN, ENCODED_PIN):
        assert marker not in logs


async def test_unknown_model_without_pin_is_experimental(hass, monkeypatch):
    """Keep the existing no-PIN policy, without exposing a pedestrian cover."""
    *_, transports = install_account_fakes(monkeypatch, model="UNKNOWN_TEST_MODEL", pin=False)
    result = await account_flow(hass)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry, = hass.config_entries.async_entries(DOMAIN)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["protocol_validated"] is True
    assert entry.data["pin_verified"] is False
    assert entry.data["pedestrian_supported"] is False
    assert entry.data["experimental_model"] is True
    assert_not_persisted(entry)
    candidate, loaded = transports
    assert_candidate_stopped(candidate)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("cover", DOMAIN, f"{THING}_gate")
    assert not registry.async_get_entity_id("cover", DOMAIN, f"{THING}_pedestrian_gate")
    await connect(hass, loaded)
    await discover_uart(hass, loaded)
    assert not hass.data[DOMAIN][entry.entry_id].uses_access_mode_feedback
    assert not registry.async_get_entity_id("binary_sensor", DOMAIN, f"{THING}_physical_gate_closed")
    assert all(topic.endswith("/shadow/get") for topic, _ in loaded.publishes)
    assert not loaded.rejected


async def test_missing_shadow_status_rejects_candidate(hass, monkeypatch):
    """Actual protocol-validation timeout never creates an entry."""
    *_, transports = install_account_fakes(monkeypatch, valid=False)
    result = await account_flow(hass)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unsupported_protocol"
    assert not hass.config_entries.async_entries(DOMAIN)
    candidate, = transports
    assert_candidate_stopped(candidate)


@pytest.mark.parametrize("value", [None, "PRIVATE_INVALID_PIN_REPORT"])
async def test_invalid_reported_pin_rejects_account_flow(hass, monkeypatch, caplog, tmp_path, value):
    """An explicit malformed PIN is not the existing absent-PIN policy."""
    caplog.set_level(logging.DEBUG, logger=api.__name__.rsplit(".", 1)[0])
    _, _, _, _, transports = install_account_fakes(monkeypatch, pin_value=value)
    result = await account_flow(hass)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unsupported_protocol"
    assert not hass.config_entries.async_entries(DOMAIN)
    candidate, = transports
    assert_candidate_stopped(candidate)
    await hass.async_block_till_done()
    log = "\n".join(record.getMessage() for record in caplog.records
                    if record.name.startswith(api.__name__.rsplit(".", 1)[0]))
    assert "Invalid Powertech shadow PIN metadata" in log
    assert "pin_invalid" in log
    assert "PRIVATE_INVALID_PIN_REPORT" not in log


async def test_reconfigure_rechecks_pin_after_successful_wait(hass, monkeypatch, caplog, tmp_path):
    """An invalid update after a valid wait must abort rather than skip the PIN."""
    entry, _, transports = await setup_test_gate(hass, monkeypatch)
    original_data, original_options = dict(entry.data), dict(entry.options)
    install_account_fakes(monkeypatch, existing=transports)
    original_wait = api.PW200Client.wait_for_shadow_capabilities

    def wait_then_invalid_pin(client, timeout):
        valid, capabilities = original_wait(client, timeout)
        assert valid and capabilities["pin_verification"]
        client._on_message(client._mqtt, None, SimpleNamespace(
            topic=client._topic_shadow_update,
            payload=json.dumps({"state": {"reported": {
                "WBT PIN": "PRIVATE_LATE_PIN_REPORT",
            }}}).encode(),
        ))
        return valid, capabilities

    monkeypatch.setattr(api.PW200Client, "wait_for_shadow_capabilities", wait_then_invalid_pin)
    caplog.set_level(logging.DEBUG, logger=api.__name__.rsplit(".", 1)[0])
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={
        "source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id,
    })
    result = await manager.async_configure(result["flow_id"], LOGIN_INPUT)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unsupported_protocol"
    await hass.async_block_till_done()
    assert dict(entry.data) == original_data and dict(entry.options) == original_options
    assert entry.state is ConfigEntryState.LOADED and not transports[0].stopped
    assert len(transports) == 2
    assert_candidate_stopped(transports[1])
    log = "\n".join(record.getMessage() for record in caplog.records
                    if record.name.startswith(api.__name__.rsplit(".", 1)[0]))
    assert "PRIVATE_LATE_PIN_REPORT" not in log
    assert SYNTHETIC_PIN not in log and ENCODED_PIN not in log


async def test_legacy_entry_keeps_defaults_and_options(hass, monkeypatch):
    """Old version-1 entries load/reload with no new capability flags."""
    entry, client, transports = await setup_test_gate(
        hass, monkeypatch, omit_fields=("source_id", "device_type", "pedestrian_supported"),
        options={"refresh_interval": 180, "enable_debug_attributes": False},
    )
    original_data = dict(entry.data)
    original_options = dict(entry.options)
    assert client.source_id == DEFAULT_SOURCE_ID
    registry = er.async_get(hass)
    cover_ids = [registry.async_get_entity_id("cover", DOMAIN, f"{THING}_{suffix}")
                 for suffix in ("gate", "pedestrian_gate")]
    assert all(cover_ids)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.data) == original_data
    assert dict(entry.options) == original_options
    assert [registry.async_get_entity_id("cover", DOMAIN, f"{THING}_{suffix}")
            for suffix in ("gate", "pedestrian_gate")] == cover_ids
    assert len(transports) == 2 and transports[0].stopped
    assert all(not transport.publishes and not transport.rejected for transport in transports)


async def test_reconfigure_pin_preserves_entry_until_verified(hass, monkeypatch):
    """Check config-entry state/options only; provisioning is a fake."""
    entry, _, transports = await setup_test_gate(
        hass, monkeypatch, {"setup_method": "account", "pin_verified": True},
        options={"refresh_interval": 180},
    )
    original_data = dict(entry.data)
    original_options = dict(entry.options)
    install_account_fakes(monkeypatch, existing=transports)
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={
        "source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id,
    })
    assert result["step_id"] == "reconfigure"
    result = await manager.async_configure(result["flow_id"], LOGIN_INPUT)
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "pin"
    assert dict(entry.data) == original_data and dict(entry.options) == original_options
    assert_candidate_stopped(transports[1])
    result = await manager.async_configure(result["flow_id"], {"pin": "123456"})
    assert result["type"] == FlowResultType.FORM and result["errors"]["base"] == "invalid_pin"
    assert dict(entry.data) == original_data and dict(entry.options) == original_options
    assert len(transports) == 2 and not transports[0].stopped
    result = await manager.async_configure(result["flow_id"], {"pin": SYNTHETIC_PIN})
    assert result["type"] == FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.options) == original_options
    assert entry.data["source_id"] == SOURCE
    assert entry.data["thing_id"] == THING
    assert entry.data["pin_verified"] is True
    assert entry.data["protocol_validated"] is True
    assert entry.data["device_label"] != original_data.get("device_label")
    assert_not_persisted(entry)
    # async_update_and_abort updates only the entry; the current flow does
    # not schedule a reload. Do not imply that real credentials are applied
    # during reconfigure. Explicit reload must preserve data and options.
    assert len(transports) == 2 and not transports[0].stopped
    updated_data = dict(entry.data)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.data) == updated_data and dict(entry.options) == original_options
    assert len(transports) == 3 and transports[0].stopped
    assert hass.data[DOMAIN][entry.entry_id].device_label == updated_data["device_label"]
    assert all(not transport.rejected for transport in transports)


async def test_manual_setup_rejects_missing_certificate(hass, tmp_path, monkeypatch):
    """Actual file validation fails before any MQTT client can be created."""
    forbidden_transport = Mock(side_effect=AssertionError("Manual setup must not create MQTT"))
    monkeypatch.setattr(api.mqtt, "Client", forbidden_transport)
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "manual"})
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "manual"
    result = await manager.async_configure(result["flow_id"], {
        "endpoint": ENDPOINT,
        "source_id": SOURCE,
        "thing_id": THING,
        "cert_path": str(tmp_path / "missing.crt"),
        "key_path": str(tmp_path / "missing.key"),
        "ca_path": "",
    })
    assert result["type"] == FlowResultType.FORM and result["errors"]["base"] == "file_not_found"
    assert not hass.config_entries.async_entries(DOMAIN)
    forbidden_transport.assert_not_called()
