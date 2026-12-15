"""Real Core config flows with synthetic failures and no external I/O."""

import logging
import ssl
from unittest.mock import Mock

import pytest

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType

from custom_components.powertech_gate import api, backend, config_flow
from custom_components.powertech_gate.const import DOMAIN
from tests_core.test_core_lifecycle import ENDPOINT, SOURCE, THING, setup_test_gate


PRIVATE_TOKEN = "SYNTHETIC_PRIVATE_ERROR_TOKEN"
PRIVATE_PATH = "/synthetic/private/error/path"
LOGIN = {"username": "synthetic-account", "password": "synthetic-password"}


def fail_with(error_type):
    def fail(*args, **kwargs):
        try:
            raise OSError(PRIVATE_PATH)
        except OSError as cause:
            raise error_type(PRIVATE_TOKEN) from cause
    return Mock(side_effect=fail)


def assert_private_log(caplog, message):
    records = [record for record in caplog.records
               if record.name == config_flow.__name__ and record.levelno >= logging.ERROR]
    assert len(records) == 1
    record, = records
    formatted = logging.Formatter().format(record)
    assert message in formatted
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    assert PRIVATE_TOKEN not in formatted and PRIVATE_PATH not in formatted


def install_fakes(monkeypatch):
    device = backend.PowertechDevice(uuid=THING, endpoint=ENDPOINT, label="Synthetic gate",
                                     device_type="PS19001", pedestrian_supported=True)
    login = Mock(return_value="synthetic-token")
    discovery = Mock(return_value=[device])
    provision = Mock(side_effect=AssertionError("Unexpected provisioning call"))
    monkeypatch.setattr(config_flow, "login", login)
    monkeypatch.setattr(config_flow, "get_devices", discovery)
    monkeypatch.setattr(config_flow, "provision", provision)
    return login, discovery, provision


async def start_user_flow(hass, step):
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await manager.async_configure(result["flow_id"], {"next_step_id": step})
    assert result["type"] == FlowResultType.FORM and result["step_id"] == step
    return manager, result["flow_id"]


async def test_account_login_failure_does_not_log_private_exception(hass, monkeypatch, caplog):
    _, discovery, provision = install_fakes(monkeypatch)
    login = fail_with(RuntimeError)
    monkeypatch.setattr(config_flow, "login", login)
    mqtt = Mock(side_effect=AssertionError("Unexpected MQTT client"))
    monkeypatch.setattr(api.mqtt, "Client", mqtt)
    manager, flow_id = await start_user_flow(hass, "account")
    result = await manager.async_configure(flow_id, LOGIN)
    assert result["type"] == FlowResultType.FORM and result["errors"]["base"] == "unknown"
    login.assert_called_once()
    discovery.assert_not_called()
    provision.assert_not_called()
    mqtt.assert_not_called()
    assert not hass.config_entries.async_entries(DOMAIN)
    assert_private_log(caplog, "Unexpected Powertech login error")



async def test_account_discovery_debug_keeps_private_backend_metadata_out(hass, monkeypatch, caplog):
    """The actual account selection flow may show labels but not log metadata."""
    monkeypatch.setattr(config_flow, "login", Mock(return_value="synthetic-token"))
    monkeypatch.setattr(backend, "_request", Mock(return_value={
        "admin_devices": [
            {"uuid": THING, "device_type": "PS19001", "endpoint": ENDPOINT,
             "uuid_type": PRIVATE_TOKEN, PRIVATE_TOKEN: 1,
             "devies_info": {PRIVATE_TOKEN: 2, "thing_id": PRIVATE_PATH}},
            {"uuid": "synthetic-second-gate", "device_type": PRIVATE_TOKEN,
             "product_type": PRIVATE_PATH, "endpoint": ENDPOINT},
        ],
        "custom_info": {PRIVATE_TOKEN: PRIVATE_PATH},
    }))
    manager, flow_id = await start_user_flow(hass, "account")
    with caplog.at_level(logging.DEBUG, logger=backend.__name__):
        result = await manager.async_configure(flow_id, LOGIN)
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "device"
    records = [record.getMessage() for record in caplog.records if record.name == backend.__name__]
    assert records and any("PS19001" in line for line in records)
    assert all(PRIVATE_TOKEN not in line and PRIVATE_PATH not in line for line in records)
    assert not hass.config_entries.async_entries(DOMAIN)
    manager.async_abort(flow_id)


@pytest.mark.parametrize(("error_type", "reason", "message"), [
    (backend.CertificateProvisionError, "certificate_failed", "Powertech certificate creation failed"),
    (backend.PolicyAttachError, "policy_failed", "Powertech AWS policy attach failed"),
    (backend.CannotConnect, "cannot_connect", "Powertech backend provisioning failed"),
    (backend.InvalidAuth, "cannot_connect", "Powertech backend provisioning failed"),
    (RuntimeError, "provision_failed", "Unexpected Powertech provisioning error"),
])
async def test_account_provisioning_errors_do_not_log_private_exception(
    hass, monkeypatch, caplog, error_type, reason, message,
):
    login, discovery, _ = install_fakes(monkeypatch)
    provision = fail_with(error_type)
    monkeypatch.setattr(config_flow, "provision", provision)
    mqtt = Mock(side_effect=AssertionError("Unexpected MQTT client"))
    monkeypatch.setattr(api.mqtt, "Client", mqtt)
    manager, flow_id = await start_user_flow(hass, "account")
    result = await manager.async_configure(flow_id, LOGIN)
    assert result["type"] == FlowResultType.ABORT and result["reason"] == reason
    login.assert_called_once()
    discovery.assert_called_once()
    provision.assert_called_once()
    mqtt.assert_not_called()
    assert not hass.config_entries.async_entries(DOMAIN)
    assert_private_log(caplog, message)


async def test_manual_certificate_error_does_not_log_private_exception(hass, monkeypatch, caplog):
    validate = fail_with(ssl.SSLError)
    mqtt = Mock(side_effect=AssertionError("Unexpected MQTT client"))
    monkeypatch.setattr(api.PW200Client, "validate_files", validate)
    monkeypatch.setattr(api.mqtt, "Client", mqtt)
    manager, flow_id = await start_user_flow(hass, "manual")
    result = await manager.async_configure(flow_id, {
        "endpoint": ENDPOINT, "source_id": SOURCE, "thing_id": THING,
        "cert_path": "synthetic-cert.pem", "key_path": "synthetic-key.pem", "ca_path": "",
    })
    assert result["type"] == FlowResultType.FORM and result["errors"]["base"] == "invalid_certificate"
    validate.assert_called_once()
    mqtt.assert_not_called()
    assert not hass.config_entries.async_entries(DOMAIN)
    assert_private_log(caplog, "Manual certificate validation failed")


@pytest.mark.parametrize("stage", ["login", "provision"])
async def test_reconfigure_error_does_not_log_private_exception(hass, monkeypatch, caplog, stage):
    entry, _, transports = await setup_test_gate(
        hass, monkeypatch, {"setup_method": "account", "pin_verified": True},
    )
    original_data = dict(entry.data)
    original_options = dict(entry.options)
    login, discovery, provision = install_fakes(monkeypatch)
    failure = fail_with(RuntimeError)
    monkeypatch.setattr(config_flow, stage, failure)
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    assert result["step_id"] == "reconfigure"
    result = await manager.async_configure(result["flow_id"], LOGIN)
    failure.assert_called_once()
    if stage == "login":
        assert result["type"] == FlowResultType.FORM and result["errors"]["base"] == "unknown"
        discovery.assert_not_called()
        provision.assert_not_called()
        assert_private_log(caplog, "Unexpected reconfigure login error")
    else:
        assert result["type"] == FlowResultType.ABORT and result["reason"] == "provision_failed"
        login.assert_called_once()
        discovery.assert_called_once()
        assert_private_log(caplog, "Unexpected reconfigure provisioning error")
    assert dict(entry.data) == original_data and dict(entry.options) == original_options
    assert len(transports) == 1
    assert not transports[0].stopped and not transports[0].publishes and not transports[0].rejected
