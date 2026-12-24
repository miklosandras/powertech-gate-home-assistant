"""Real Core config flows; synthetic backend, certificate validation and MQTT."""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import ssl
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from homeassistant import config_entries as core_config_entries
from homeassistant.config_entries import (
    ConfigEntryDisabler, ConfigEntryState, SOURCE_RECONFIGURE, SOURCE_USER,
)
from homeassistant.core import CoreState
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
NEW_CERTIFICATE = "SYNTHETIC_NEW_CERT"
NEW_KEY = "SYNTHETIC_NEW_KEY"
OLD_CERTIFICATE = "SYNTHETIC_OLD_CERT"
OLD_KEY = "SYNTHETIC_OLD_KEY"


def read_pair(pair):
    return tuple(Path(path).read_text().strip() for path in pair)


def pair_exists(pair):
    return all(Path(path).is_file() for path in pair)


def candidate_removed(pair):
    return not Path(pair[0]).parent.exists()


async def setup_old_entry(hass, monkeypatch, tmp_path, *, thing_id=THING):
    """Load legacy credential paths and a custom CA with real synthetic files."""
    def create_files():
        directory = tmp_path / "powertech_gate" / "accounts" / thing_id
        directory.mkdir(parents=True)
        cert, key, ca = (directory / name for name in ("client.crt.pem", "client.key.pem", "ca.pem"))
        for path, content in ((cert, OLD_CERTIFICATE), (key, OLD_KEY), (ca, "SYNTHETIC_CA")):
            path.write_text(content)
        return str(cert), str(key), str(ca)

    cert, key, ca = await hass.async_add_executor_job(create_files)

    class LegacyMQTT(OfflineMQTT):
        def tls_set(self, **kwargs):
            assert (kwargs["certfile"], kwargs["keyfile"], kwargs["ca_certs"]) == (cert, key, ca)
            assert read_pair((cert, key)) == (OLD_CERTIFICATE, OLD_KEY)
            self.credentials = (cert, key)
            self.ca_path = ca
            self.thing_id = thing_id

    return await setup_test_gate(
        hass, monkeypatch, {
            "setup_method": "account", "pin_verified": True,
            "cert_path": cert, "key_path": key, "ca_path": ca,
        }, options={"refresh_interval": 180}, transport_class=LegacyMQTT,
        thing_id=thing_id,
    )



def install_account_fakes(
    monkeypatch, tmp_path, *, model="PS19001", pin=True, valid=True, existing=None, tls_error=False,
    pin_value=ENCODED_PIN,
    fail_new_reload=False, old_reload_failures=0, reload_error=ssl.SSLError,
    device_ids=(THING,), fail_new_reload_for=(),
    runtime_handshake="ready", old_handshake="ready",
):
    """Use real discovery and candidate shadow parsing without any external I/O."""
    # The official newer Core fixture may reuse its config directory. Give
    # each scenario a private credential root while preserving legacy layout.
    base = tmp_path / "powertech_gate" / "accounts"
    monkeypatch.setattr(config_flow.PowertechPW200ConfigFlow, "_credentials_base",
                        lambda _flow: str(base))
    login = Mock(return_value=TOKEN)
    request = Mock(return_value={"admin_devices": [
        {"uuid": thing_id, "device_type": model, "endpoint": ENDPOINT}
        for thing_id in device_ids
    ]})
    certificate = Mock(return_value=(ENDPOINT, "synthetic-arn", NEW_CERTIFICATE, NEW_KEY))
    attach_policy = Mock()
    pairs = []
    pair_devices = {}

    def provision_pair(**kwargs):
        result = backend.provision(**kwargs)
        pairs.append(result[1:])
        pair_devices[result[1:]] = kwargs["device"].uuid
        return result

    provision = Mock(side_effect=provision_pair)
    provision.pairs = pairs
    provision.certificate = certificate
    provision.attach_policy = attach_policy

    def check_files(cert, key, ca):
        assert (cert, key) in pairs
        assert read_pair((cert, key)) == (NEW_CERTIFICATE, NEW_KEY)
        if tls_error:
            raise ssl.SSLError("Synthetic certificate validation failure")

    validate_files = Mock(side_effect=check_files)
    monkeypatch.setattr(config_flow, "login", login)
    monkeypatch.setattr(backend, "_request", request)
    monkeypatch.setattr(backend, "create_user_certificate", certificate)
    monkeypatch.setattr(backend, "attach_policy", attach_policy)
    monkeypatch.setattr(config_flow, "provision", provision)
    monkeypatch.setattr(api.PW200Client, "validate_files", validate_files)
    transports = existing if existing is not None else []
    first_candidate = len(transports)
    old_pairs = {
        transport.credentials: (transport.ca_path, transport.thing_id)
        for transport in transports
    }

    reported = {"DEV INFO": f"P190,{model}", "UART VER": 1}
    if valid:
        reported["DEV STATUS"] = "00,00,00,00"
    if pin:
        reported["WBT PIN"] = pin_value

    class CredentialMQTT(OfflineMQTT):
        """No TLS or real sockets; verify the exact synthetic pair is present."""

        def tls_set(self, **kwargs):
            self.credentials = (kwargs["certfile"], kwargs["keyfile"])
            self.ca_path = kwargs["ca_certs"]
            if self.credentials in old_pairs:
                old_ca, self.thing_id = old_pairs[self.credentials]
                assert self.ca_path == old_ca
                assert read_pair(self.credentials) == (OLD_CERTIFICATE, OLD_KEY)
            else:
                assert self.credentials in pairs
                self.thing_id = pair_devices[self.credentials]
                assert read_pair(self.credentials) == (NEW_CERTIFICATE, NEW_KEY)

        def connect(self, host, port, keepalive):
            nonlocal old_reload_failures
            if not isinstance(self, CandidateMQTT):
                if self.credentials in old_pairs and old_reload_failures:
                    old_reload_failures -= 1
                    raise reload_error("Synthetic runtime reload failure")
                if self.credentials in pairs and (
                    fail_new_reload or self.thing_id in fail_new_reload_for
                ):
                    raise reload_error("Synthetic runtime reload failure")
            return super().connect(host, port, keepalive)

        def loop_start(self):
            super().loop_start()
            if isinstance(self, CandidateMQTT) or not old_pairs:
                return
            handshake = old_handshake if self.credentials in old_pairs else runtime_handshake
            if handshake == "no_connack":
                return
            self.on_connect(self, None, None, SimpleNamespace(
                is_failure=handshake == "rejected", value=5 if handshake == "rejected" else 0,
            ))
            if handshake == "rejected":
                return
            for mid, topic in enumerate(self.subscriptions, 1):
                if handshake == "missing_suback" and topic.endswith("/shadow/get/rejected"):
                    continue
                self.on_subscribe(self, None, mid, [0])

    class CandidateMQTT(CredentialMQTT):
        """A validation session accepts only the read-only shadow GET."""

        def loop_start(self):
            super().loop_start()
            self.on_connect(self, None, None, SimpleNamespace(is_failure=False))
            for mid in range(1, len(self.subscriptions) + 1):
                self.on_subscribe(self, None, mid, [0])

        def publish(self, topic, payload, qos):
            if (topic, payload) != (f"$aws/things/{self.thing_id}/shadow/get", "{}"):
                self.rejected.append((topic, payload))
                raise AssertionError("Unexpected publish during candidate validation")
            result = super().publish(topic, payload, qos)
            message = SimpleNamespace(
                topic=f"$aws/things/{self.thing_id}/shadow/get/accepted",
                payload=json.dumps({"state": {"reported": reported}}).encode(),
                retain=False,
            )
            self.on_message(self, None, message)
            return result

    def create_transport(*args, **kwargs):
        # Subsequent instances are loaded entries. Reconfiguration fixtures
        # simulate initial readiness or a controlled handshake failure.
        cls = (
            CandidateMQTT if len(transports) < first_candidate + len(device_ids)
            else CredentialMQTT
        )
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


@pytest.mark.parametrize(("uuid_type", "error"), (
    ("6", "no_devices"), ("TUYA", "no_devices"),
    (1, "unsupported_ouranos"), ("1", "unsupported_ouranos"),
    ("OURANOS", "unsupported_ouranos"),
))
async def test_non_aws_discovery_does_not_provision(hass, monkeypatch, tmp_path, uuid_type, error):
    """The actual config flow must not create credentials for non-AWS records."""
    _, request, provision, validate_files, transports = install_account_fakes(monkeypatch, tmp_path)
    request.return_value = {"admin_devices": [
        {"uuid": THING, "device_type": "PS19001", "uuid_type": uuid_type},
    ]}
    result = await account_flow(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "account"
    assert result["errors"]["base"] == error
    assert not hass.config_entries.async_entries(DOMAIN)
    provision.assert_not_called()
    provision.certificate.assert_not_called()
    provision.attach_policy.assert_not_called()
    validate_files.assert_not_called()
    assert not transports
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()


async def test_wbt_uuid_type_without_endpoint_still_requires_pin(hass, monkeypatch, tmp_path):
    """A mixed account keeps WBT candidates, but still requires PIN validation."""
    _, request, provision, _, transports = install_account_fakes(monkeypatch, tmp_path)
    request.return_value = {"admin_devices": [
        {"uuid": THING, "device_type": "PS19001", "uuid_type": "5"},
        {"uuid": "synthetic-ouranos", "device_type": "PS19001", "uuid_type": "1"},
    ]}
    result = await account_flow(hass)
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "pin"
    assert not hass.config_entries.async_entries(DOMAIN)
    provision.certificate.assert_called_once_with(TOKEN)
    candidate, = transports
    assert_candidate_stopped(candidate)
    pair, = provision.pairs
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert await hass.async_add_executor_job(candidate_removed, pair)


async def test_account_config_flow_requires_correct_pin(hass, monkeypatch, caplog, tmp_path):
    """No config entry until the real shadow PIN is matched."""
    caplog.set_level(logging.DEBUG, logger=config_flow.__name__)
    login, request, provision, validate_files, transports = install_account_fakes(monkeypatch, tmp_path)
    result = await account_flow(hass)
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "pin"
    assert not hass.config_entries.async_entries(DOMAIN)
    login.assert_called_once_with(LOGIN_INPUT["username"], LOGIN_INPUT["password"])
    request.assert_called_once()
    provision.assert_called_once()
    pair, = provision.pairs
    validate_files.assert_called_once_with(*pair, None)
    provision.certificate.assert_called_once_with(TOKEN)
    provision.attach_policy.assert_called_once()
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
    assert (entry.data["cert_path"], entry.data["key_path"]) == pair
    assert await hass.async_add_executor_job(pair_exists, pair)
    logs = "\n".join(record.getMessage() for record in caplog.records
                     if record.name == config_flow.__name__)
    assert "Powertech candidate validation" in logs
    assert hashlib.sha256(THING.encode()).hexdigest()[:10] in logs
    for marker in (THING[:8], *LOGIN_INPUT.values(), TOKEN, SYNTHETIC_PIN, ENCODED_PIN):
        assert marker not in logs


async def test_unknown_model_without_pin_is_experimental(hass, monkeypatch, tmp_path):
    """Keep the existing no-PIN policy, without exposing a pedestrian cover."""
    _, _, provision, _, transports = install_account_fakes(
        monkeypatch, tmp_path, model="UNKNOWN_TEST_MODEL", pin=False,
    )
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
    pair, = provision.pairs
    assert (entry.data["cert_path"], entry.data["key_path"]) == pair
    assert await hass.async_add_executor_job(pair_exists, pair)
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


async def test_missing_shadow_status_rejects_candidate(hass, monkeypatch, tmp_path):
    """Actual protocol-validation timeout never creates an entry."""
    _, _, provision, _, transports = install_account_fakes(monkeypatch, tmp_path, valid=False)
    result = await account_flow(hass)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unsupported_protocol"
    assert not hass.config_entries.async_entries(DOMAIN)
    candidate, = transports
    assert_candidate_stopped(candidate)
    await hass.async_block_till_done()
    assert await hass.async_add_executor_job(candidate_removed, provision.pairs[0])


@pytest.mark.parametrize("value", [None, "PRIVATE_INVALID_PIN_REPORT"])
async def test_invalid_reported_pin_rejects_account_flow(hass, monkeypatch, caplog, tmp_path, value):
    """An explicit malformed PIN is not the existing absent-PIN policy."""
    caplog.set_level(logging.DEBUG, logger=api.__name__.rsplit(".", 1)[0])
    _, _, provision, _, transports = install_account_fakes(monkeypatch, tmp_path, pin_value=value)
    result = await account_flow(hass)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unsupported_protocol"
    assert not hass.config_entries.async_entries(DOMAIN)
    candidate, = transports
    assert_candidate_stopped(candidate)
    await hass.async_block_till_done()
    assert await hass.async_add_executor_job(candidate_removed, provision.pairs[0])
    log = "\n".join(record.getMessage() for record in caplog.records
                    if record.name.startswith(api.__name__.rsplit(".", 1)[0]))
    assert "Invalid Powertech shadow PIN metadata" in log
    assert "pin_invalid" in log
    assert "PRIVATE_INVALID_PIN_REPORT" not in log


async def test_reconfigure_rechecks_pin_after_successful_wait(hass, monkeypatch, caplog, tmp_path):
    """An invalid update after a valid wait must abort rather than skip the PIN."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    original_data, original_options = dict(entry.data), dict(entry.options)
    _, _, provision, _, _ = install_account_fakes(monkeypatch, tmp_path, existing=transports)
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
    result = await start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "unsupported_protocol"
    await hass.async_block_till_done()
    await assert_old_entry_unchanged(hass, entry, original_data, original_options, transports[0])
    assert await hass.async_add_executor_job(candidate_removed, provision.pairs[0])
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


async def start_reconfigure(hass, entry):
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={
        "source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id,
    })
    assert result["step_id"] == "reconfigure"
    return await manager.async_configure(result["flow_id"], LOGIN_INPUT)


async def assert_old_entry_unchanged(hass, entry, data, options, transport):
    assert dict(entry.data) == data and dict(entry.options) == options
    pair = (data["cert_path"], data["key_path"])
    assert await hass.async_add_executor_job(read_pair, pair) == (OLD_CERTIFICATE, OLD_KEY)
    assert entry.state is ConfigEntryState.LOADED and not transport.stopped


async def test_reconfigure_ouranos_keeps_existing_entry(hass, monkeypatch, tmp_path):
    """An OURANOS-only account must not replace the live AWS credentials."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    original_data = dict(entry.data)
    original_options = dict(entry.options)
    _, request, provision, validate_files, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports)
    request.return_value = {"admin_devices": [
        {"uuid": THING, "device_type": "PS19001", "uuid_type": "1"},
    ]}
    result = await start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"]["base"] == "unsupported_ouranos"
    provision.assert_not_called()
    provision.certificate.assert_not_called()
    provision.attach_policy.assert_not_called()
    validate_files.assert_not_called()
    assert len(transports) == 1
    await assert_old_entry_unchanged(hass, entry, original_data, original_options, transports[0])
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()


async def test_reconfigure_pin_preserves_entry_until_verified(hass, monkeypatch, tmp_path):
    """Actual synthetic files survive wrong PIN; correct PIN switches and reloads."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    original_data = dict(entry.data)
    original_options = dict(entry.options)
    _, _, provision, validate_files, _ = install_account_fakes(monkeypatch, tmp_path, existing=transports)
    manager = hass.config_entries.flow
    result = await start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "pin"
    pair, = provision.pairs
    assert pair != (original_data["cert_path"], original_data["key_path"])
    await assert_old_entry_unchanged(hass, entry, original_data, original_options, transports[0])
    validate_files.assert_called_once_with(*pair, original_data["ca_path"])
    assert transports[1].ca_path == original_data["ca_path"]
    assert_candidate_stopped(transports[1])

    result = await manager.async_configure(result["flow_id"], {"pin": "123456"})
    assert result["type"] == FlowResultType.FORM and result["errors"]["base"] == "invalid_pin"
    await assert_old_entry_unchanged(hass, entry, original_data, original_options, transports[0])
    assert len(transports) == 2
    assert await hass.async_add_executor_job(pair_exists, pair)

    result = await manager.async_configure(result["flow_id"], {"pin": SYNTHETIC_PIN})
    assert result["type"] == FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.options) == original_options
    assert entry.data["source_id"] == SOURCE and entry.data["thing_id"] == THING
    assert entry.data["pin_verified"] is True and entry.data["protocol_validated"] is True
    assert entry.data["device_label"] != original_data.get("device_label")
    assert (entry.data["cert_path"], entry.data["key_path"]) == pair
    assert entry.data["ca_path"] == original_data["ca_path"]
    assert_not_persisted(entry)
    assert len(transports) == 3 and transports[0].stopped
    assert transports[2].credentials == pair and transports[2].ca_path == original_data["ca_path"]
    assert hass.data[DOMAIN][entry.entry_id].device_label == entry.data["device_label"]
    assert await hass.async_add_executor_job(read_pair, pair) == (NEW_CERTIFICATE, NEW_KEY)
    assert await hass.async_add_executor_job(
        read_pair, (original_data["cert_path"], original_data["key_path"])
    ) == (OLD_CERTIFICATE, OLD_KEY)
    assert all(not transport.rejected for transport in transports)


async def test_reconfigure_abort_discards_only_candidate(hass, monkeypatch, tmp_path):
    """A cancelled PIN form does not alter the loaded entry or its files."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    data, options = dict(entry.data), dict(entry.options)
    _, _, provision, _, _ = install_account_fakes(monkeypatch, tmp_path, existing=transports)
    result = await start_reconfigure(hass, entry)
    assert result["step_id"] == "pin"
    pair, = provision.pairs
    assert await hass.async_add_executor_job(pair_exists, pair)
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert await hass.async_add_executor_job(candidate_removed, pair)
    await assert_old_entry_unchanged(hass, entry, data, options, transports[0])
    assert len(transports) == 2
    assert_candidate_stopped(transports[1])


@pytest.mark.parametrize("tls_error", [False, True])
async def test_reconfigure_failed_validation_discards_candidate(hass, monkeypatch, tls_error, tmp_path):
    """Both protocol rejection and TLS validation failure preserve old files."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    data, options = dict(entry.data), dict(entry.options)
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, valid=False, tls_error=tls_error,
    )
    result = await start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == ("provision_failed" if tls_error else "unsupported_protocol")
    await hass.async_block_till_done()
    assert await hass.async_add_executor_job(candidate_removed, provision.pairs[0])
    await assert_old_entry_unchanged(hass, entry, data, options, transports[0])
    assert len(transports) == (1 if tls_error else 2)
    if not tls_error:
        assert_candidate_stopped(transports[1])


async def test_reconfigure_without_pin_reloads_after_valid_shadow(hass, monkeypatch, tmp_path):
    """Keep the existing no-PIN policy, but reload only after validation."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    old_pair = (entry.data["cert_path"], entry.data["key_path"])
    options = dict(entry.options)
    _, _, provision, _, _ = install_account_fakes(monkeypatch, tmp_path, existing=transports, pin=False)
    result = await start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    pair, = provision.pairs
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["pin_verified"] is False and entry.data["protocol_validated"] is True
    assert dict(entry.options) == options
    assert (entry.data["cert_path"], entry.data["key_path"]) == pair
    assert len(transports) == 3 and transports[0].stopped
    assert_candidate_stopped(transports[1])
    assert transports[2].credentials == pair
    assert await hass.async_add_executor_job(read_pair, old_pair) == (OLD_CERTIFICATE, OLD_KEY)
    assert await hass.async_add_executor_job(read_pair, pair) == (NEW_CERTIFICATE, NEW_KEY)



@pytest.mark.parametrize("handshake", ["no_connack", "rejected", "missing_suback"])
async def test_runtime_handshake_failure_rolls_back_even_when_loaded(
    hass, monkeypatch, tmp_path, handshake,
):
    """Core LOADED alone is not evidence that the new MQTT session is ready."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    data, options = dict(entry.data), dict(entry.options)
    old_pair = (data["cert_path"], data["key_path"])
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, pin=False, runtime_handshake=handshake,
    )
    monkeypatch.setattr(config_flow, "_RUNTIME_READY_TIMEOUT", 0.05)
    result = await start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_rolled_back"
    await hass.async_block_till_done()
    assert dict(entry.data) == data and dict(entry.options) == options
    assert entry.state is ConfigEntryState.LOADED
    assert hass.data[DOMAIN][entry.entry_id].runtime_mqtt_ready
    assert len(transports) == 4 and transports[2].started and transports[2].stopped
    assert transports[3].credentials == old_pair and transports[3].started
    assert await hass.async_add_executor_job(candidate_removed, provision.pairs[0])
    assert await hass.async_add_executor_job(pair_exists, old_pair)
    assert all(not transport.rejected for transport in transports)


async def test_unconfirmed_rollback_handshake_retains_both_pairs(hass, monkeypatch, tmp_path):
    """A loaded but disconnected rollback cannot justify deleting the candidate."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    data = dict(entry.data)
    old_pair = (data["cert_path"], data["key_path"])
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, pin=False,
        runtime_handshake="no_connack", old_handshake="no_connack",
    )
    monkeypatch.setattr(config_flow, "_RUNTIME_READY_TIMEOUT", 0.05)
    result = await start_reconfigure(hass, entry)
    assert result["reason"] == "reconfigure_rollback_failed"
    await hass.async_block_till_done()
    assert dict(entry.data) == data
    assert entry.state is ConfigEntryState.LOADED
    assert not hass.data[DOMAIN][entry.entry_id].runtime_mqtt_ready
    assert await hass.async_add_executor_job(pair_exists, old_pair)
    assert await hass.async_add_executor_job(pair_exists, provision.pairs[0])
    assert all(not transport.rejected for transport in transports)


async def test_delayed_runtime_suback_completes_activation(hass, monkeypatch, tmp_path):
    """The transaction waits for the broker and both response subscriptions."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, pin=False,
        runtime_handshake="missing_suback",
    )
    monkeypatch.setattr(config_flow, "_RUNTIME_READY_TIMEOUT", 2.0)
    task = asyncio.create_task(start_reconfigure(hass, entry))
    async def await_loaded():
        while len(transports) < 3 or entry.state is not ConfigEntryState.LOADED or not transports[2].started:
            await asyncio.sleep(0.01)
    try:
        await asyncio.wait_for(await_loaded(), timeout=1.5)
        assert not task.done()
        runtime = transports[2]
        client = hass.data[DOMAIN][entry.entry_id]
        assert client.is_connected and not client.runtime_mqtt_ready
        mid = next(index for index, topic in enumerate(runtime.subscriptions, 1)
                   if topic.endswith("/shadow/get/rejected"))
        await hass.async_add_executor_job(runtime.on_subscribe, runtime, None, mid, [0])
        result = await asyncio.wait_for(task, timeout=2.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert client.runtime_mqtt_ready
    assert (entry.data["cert_path"], entry.data["key_path"]) == provision.pairs[0]
    assert len(transports) == 3 and not runtime.stopped
    assert all(not transport.rejected for transport in transports)


@pytest.mark.parametrize("pin", [True, False])
async def test_failed_reconfiguration_reload_restores_previous_entry(hass, monkeypatch, tmp_path, pin):
    """Failed runtime activation must restore the old data, reload and clean the candidate."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    data, options = dict(entry.data), dict(entry.options)
    old_pair = (data["cert_path"], data["key_path"])
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, pin=pin, fail_new_reload=True,
    )
    result = await start_reconfigure(hass, entry)
    if pin:
        assert result["step_id"] == "pin"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"pin": SYNTHETIC_PIN},
        )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_rolled_back"
    await hass.async_block_till_done()
    assert dict(entry.data) == data and dict(entry.options) == options
    assert entry.state is ConfigEntryState.LOADED
    assert len(transports) == 4 and transports[0].stopped
    assert transports[3].credentials == old_pair and transports[3].ca_path == data["ca_path"]
    assert transports[3].started and not transports[3].stopped
    assert await hass.async_add_executor_job(read_pair, old_pair) == (OLD_CERTIFICATE, OLD_KEY)
    assert await hass.async_add_executor_job(candidate_removed, provision.pairs[0])
    assert all(not transport.rejected for transport in transports)


async def test_failed_rollback_retains_both_pairs(hass, monkeypatch, tmp_path):
    """Distinguish failed recovery from success, keeping files and previous data."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    data, options = dict(entry.data), dict(entry.options)
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, pin=False,
        fail_new_reload=True, old_reload_failures=1,
    )
    result = await start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_rollback_failed"
    await hass.async_block_till_done()
    assert dict(entry.data) == data and dict(entry.options) == options
    assert entry.state is not ConfigEntryState.LOADED
    assert len(transports) == 4 and transports[0].stopped
    assert await hass.async_add_executor_job(
        read_pair, (data["cert_path"], data["key_path"]),
    ) == (OLD_CERTIFICATE, OLD_KEY)
    assert await hass.async_add_executor_job(
        read_pair, provision.pairs[0],
    ) == (NEW_CERTIFICATE, NEW_KEY)
    assert all(not transport.rejected for transport in transports)


def observe_setup_retries(hass, monkeypatch, entry):
    """Observe real Core retry scheduling/cancellation and control only test timing."""
    if hass.state is not CoreState.running:
        hass.set_state(CoreState.running)
    original_schedule = core_config_entries.async_call_later
    timers = []

    def schedule_retry(instance, delay, job):
        # Keep real timers and cancellation callbacks, but defer expiry until
        # the test explicitly advances the selected timer.
        assert instance is hass and delay > 0
        timer = SimpleNamespace(
            pair=(entry.data["cert_path"], entry.data["key_path"]),
            state=entry.state, cancelled=False, delay=delay,
        )
        cancel = original_schedule(instance, 3600, job)

        def cancel_retry():
            timer.cancelled = True
            cancel()

        def expire():
            assert not timer.cancelled
            cancel()
            return original_schedule(instance, 0, job)

        timer.expire = expire
        timers.append(timer)
        return cancel_retry

    monkeypatch.setattr(core_config_entries, "async_call_later", schedule_retry)
    return timers


async def test_transient_activation_retry_cancelled_by_rollback(hass, monkeypatch, tmp_path):
    """Core cancels the failed new setup retry when restoring the previous entry."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    data, options = dict(entry.data), dict(entry.options)
    old_pair = (data["cert_path"], data["key_path"])
    timers = observe_setup_retries(hass, monkeypatch, entry)
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, pin=False,
        fail_new_reload=True, reload_error=ConnectionError,
    )
    result = await start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_rolled_back"
    await hass.async_block_till_done()
    pair, = provision.pairs
    retry, = timers
    assert retry.state is ConfigEntryState.SETUP_RETRY and retry.pair == pair
    assert retry.cancelled
    assert dict(entry.data) == data and dict(entry.options) == options
    assert entry.state is ConfigEntryState.LOADED
    assert len(transports) == 4 and transports[0].stopped and transports[2].stopped
    assert transports[3].credentials == old_pair and transports[3].started
    assert await hass.async_add_executor_job(read_pair, old_pair) == (OLD_CERTIFICATE, OLD_KEY)
    assert await hass.async_add_executor_job(candidate_removed, pair)
    assert all(not transport.rejected for transport in transports)


async def test_transient_rollback_retry_uses_previous_credentials(hass, monkeypatch, tmp_path):
    """If recovery is temporarily unavailable, the remaining Core retry uses old data."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    data, options = dict(entry.data), dict(entry.options)
    old_pair = (data["cert_path"], data["key_path"])
    timers = observe_setup_retries(hass, monkeypatch, entry)
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports,
        fail_new_reload=True, old_reload_failures=1, reload_error=ConnectionError,
    )
    result = await start_reconfigure(hass, entry)
    assert result["step_id"] == "pin"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"pin": SYNTHETIC_PIN},
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_rollback_failed"
    await hass.async_block_till_done()
    pair, = provision.pairs
    failed_retry, recovery_retry = timers
    assert failed_retry.state is recovery_retry.state is ConfigEntryState.SETUP_RETRY
    assert failed_retry.pair == pair and failed_retry.cancelled
    assert recovery_retry.pair == old_pair and not recovery_retry.cancelled
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert dict(entry.data) == data and dict(entry.options) == options
    assert len(transports) == 4 and transports[2].stopped and transports[3].stopped
    assert await hass.async_add_executor_job(read_pair, pair) == (NEW_CERTIFICATE, NEW_KEY)
    assert await hass.async_add_executor_job(read_pair, old_pair) == (OLD_CERTIFICATE, OLD_KEY)

    # Advance the remaining real scheduled callback. The old connection only
    # fails once, so normal Core retry should recover without another UI action.
    loaded = asyncio.Event()

    def on_state_change():
        if entry.state is ConfigEntryState.LOADED:
            loaded.set()

    unsubscribe = entry.async_on_state_change(on_state_change)
    cancel_expiry = recovery_retry.expire()
    try:
        await asyncio.wait_for(loaded.wait(), timeout=10)
    finally:
        if not loaded.is_set():
            cancel_expiry()
        unsubscribe()
    await hass.async_block_till_done()
    assert len(timers) == 2 and len(transports) == 5
    assert transports[4].credentials == old_pair and transports[4].started
    assert transports[4].ca_path == data["ca_path"]
    assert dict(entry.data) == data and dict(entry.options) == options
    assert entry.state is ConfigEntryState.LOADED
    # Keep the candidate on disk after the earlier uncertain recovery.
    assert await hass.async_add_executor_job(read_pair, pair) == (NEW_CERTIFICATE, NEW_KEY)
    assert await hass.async_add_executor_job(read_pair, old_pair) == (OLD_CERTIFICATE, OLD_KEY)
    assert all(not transport.rejected for transport in transports)


async def test_reconfiguration_conflict_preserves_newer_data(hass, monkeypatch, tmp_path):
    """A stale PIN flow must not overwrite changes made during the PIN prompt."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    _, _, provision, _, _ = install_account_fakes(monkeypatch, tmp_path, existing=transports)
    result = await start_reconfigure(hass, entry)
    assert result["step_id"] == "pin"
    updated = {**entry.data, "device_label": "Updated synthetic label"}
    hass.config_entries.async_update_entry(entry, data=updated)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"pin": SYNTHETIC_PIN},
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_conflict"
    await hass.async_block_till_done()
    assert dict(entry.data) == updated
    assert len(transports) == 2 and not transports[0].stopped
    assert await hass.async_add_executor_job(candidate_removed, provision.pairs[0])



@pytest.mark.parametrize("fail_first", [False, True])
async def test_overlapping_reconfiguration_rejects_tentative_credentials(
    hass, monkeypatch, tmp_path, fail_first,
):
    """A competing flow cannot adopt a pair that is still being activated."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    old_data, options = dict(entry.data), dict(entry.options)
    old_pair = (old_data["cert_path"], old_data["key_path"])
    login, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, fail_new_reload=fail_first,
    )
    result = await start_reconfigure(hass, entry)
    assert result["step_id"] == "pin"
    first_pair, = provision.pairs
    ready, proceed = asyncio.Event(), asyncio.Event()
    manager = hass.config_entries
    original_reload = manager.async_reload
    reloads = []

    async def paused_reload(entry_id):
        reloads.append(entry_id)
        if len(reloads) == 1:
            ready.set()
            await proceed.wait()
        return await original_reload(entry_id)

    monkeypatch.setattr(manager, "async_reload", paused_reload)
    first_task = asyncio.create_task(manager.flow.async_configure(
        result["flow_id"], {"pin": SYNTHETIC_PIN},
    ))
    try:
        await asyncio.wait_for(ready.wait(), timeout=10)
        tentative = dict(entry.data)
        assert (tentative["cert_path"], tentative["key_path"]) == first_pair

        # Exercise another handler directly: this also covers overlap even
        # on Core versions whose flow manager prevents duplicate UI flows.
        competing = config_flow.PowertechPW200ConfigFlow()
        competing.hass = hass
        competing.handler = DOMAIN
        competing.flow_id = "synthetic-competing-flow"
        competing.context = {"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        login.reset_mock()
        login.side_effect = backend.InvalidAuth("Synthetic rejected login")
        blocked = await competing.async_step_reconfigure(LOGIN_INPUT)
        login_calls = login.call_count

        # Also exercise a contender already carrying validated synthetic
        # credentials, independently of the early UI submission guard.
        _, cert, key = await hass.async_add_executor_job(lambda: provision(
            access_token=TOKEN,
            device=backend.PowertechDevice(uuid=THING, endpoint=ENDPOINT, label="Gate"),
            credentials_base_directory=competing._credentials_base(),
        ))
        second_pair = (cert, key)
        competing_data = {**tentative, "cert_path": cert, "key_path": key}
        conflict = await competing._async_apply_reconfiguration(
            entry, tentative, competing_data, second_pair,
        )
        unchanged_while_pending = dict(entry.data) == tentative
        reload_count_while_pending = len(reloads)
    finally:
        proceed.set()
        first_result = await asyncio.wait_for(first_task, timeout=10)

    await hass.async_block_till_done()
    assert blocked["type"] == FlowResultType.ABORT
    assert blocked["reason"] == "reconfigure_conflict"
    assert login_calls == 0
    assert conflict == "reconfigure_conflict"
    assert unchanged_while_pending and reload_count_while_pending == 1
    assert await hass.async_add_executor_job(candidate_removed, second_pair)
    assert first_result["reason"] == (
        "reconfigure_rolled_back" if fail_first else "reconfigure_successful"
    )
    assert entry.state is ConfigEntryState.LOADED and dict(entry.options) == options
    active_pair = (entry.data["cert_path"], entry.data["key_path"])
    assert active_pair == (old_pair if fail_first else first_pair)
    assert await hass.async_add_executor_job(pair_exists, old_pair)
    if fail_first:
        assert await hass.async_add_executor_job(candidate_removed, first_pair)
    else:
        assert await hass.async_add_executor_job(pair_exists, first_pair)
    assert all(not transport.rejected for transport in transports)

    # The per-entry protection must be released after activation or rollback:
    # a new attempt can reach login and get the normal authentication error.
    retry = await competing.async_step_reconfigure(LOGIN_INPUT)
    assert retry["type"] == FlowResultType.FORM
    assert retry["errors"]["base"] == "invalid_auth"
    assert login.call_count == 1


async def test_cancelled_reconfiguration_request_finishes_rollback(hass, monkeypatch, tmp_path):
    """Cancellation of the PIN request must not abandon activation or recovery."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    data, options = dict(entry.data), dict(entry.options)
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, fail_new_reload=True,
    )
    result = await start_reconfigure(hass, entry)
    assert result["step_id"] == "pin"
    pair, = provision.pairs
    ready, proceed = asyncio.Event(), asyncio.Event()
    manager = hass.config_entries
    original_reload = manager.async_reload

    async def paused_reload(entry_id):
        ready.set()
        await proceed.wait()
        return await original_reload(entry_id)

    monkeypatch.setattr(manager, "async_reload", paused_reload)
    task = asyncio.create_task(manager.flow.async_configure(
        result["flow_id"], {"pin": SYNTHETIC_PIN},
    ))
    try:
        await asyncio.wait_for(ready.wait(), timeout=10)
        assert (entry.data["cert_path"], entry.data["key_path"]) == pair
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await hass.async_add_executor_job(pair_exists, pair)
    finally:
        proceed.set()
    await hass.async_block_till_done()
    assert dict(entry.data) == data and dict(entry.options) == options
    assert entry.state is ConfigEntryState.LOADED
    assert len(transports) == 4 and transports[3].started
    assert await hass.async_add_executor_job(candidate_removed, pair)
    assert all(not transport.rejected for transport in transports)
    if any(flow["flow_id"] == result["flow_id"] for flow in manager.flow.async_progress()):
        manager.flow.async_abort(result["flow_id"])



@pytest.mark.parametrize("cancel_during_rollback", [False, True])
async def test_cancelled_reconfiguration_keeps_exclusive_activation(
    hass, monkeypatch, tmp_path, cancel_during_rollback,
):
    """UI cancellation or flow removal must not release an in-flight transaction."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    old_data, options = dict(entry.data), dict(entry.options)
    old_pair = (old_data["cert_path"], old_data["key_path"])
    login, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, fail_new_reload=True,
    )
    result = await start_reconfigure(hass, entry)
    assert result["step_id"] == "pin"
    first_pair, = provision.pairs
    activation_ready, activation_proceed = asyncio.Event(), asyncio.Event()
    recovery_ready, recovery_proceed = asyncio.Event(), asyncio.Event()
    manager = hass.config_entries
    original_reload = manager.async_reload
    reloads = []

    async def paused_reload(entry_id):
        reloads.append(entry_id)
        if len(reloads) == 1:
            activation_ready.set()
            await activation_proceed.wait()
        elif len(reloads) == 2:
            recovery_ready.set()
            await recovery_proceed.wait()
        return await original_reload(entry_id)

    monkeypatch.setattr(manager, "async_reload", paused_reload)
    task = asyncio.create_task(manager.flow.async_configure(
        result["flow_id"], {"pin": SYNTHETIC_PIN},
    ))

    async def cancel_ui():
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Some Core versions retain the cancelled flow until explicitly removed.
        if any(flow["flow_id"] == result["flow_id"] for flow in manager.flow.async_progress()):
            manager.flow.async_abort(result["flow_id"])

    async def assert_competition_rejected(expected_data, expected_reloads):
        competing = config_flow.PowertechPW200ConfigFlow()
        competing.hass = hass
        competing.handler = DOMAIN
        competing.flow_id = f"synthetic-cancel-competing-{expected_reloads}"
        competing.context = {"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        login.reset_mock()
        login.side_effect = backend.InvalidAuth("Synthetic rejected login")
        blocked = await competing.async_step_reconfigure(LOGIN_INPUT)
        assert blocked["type"] == FlowResultType.ABORT
        assert blocked["reason"] == "reconfigure_conflict"
        login.assert_not_called()

        # A previously validated competing pair must be discarded even when
        # the restored entry data happens to match its original snapshot.
        _, cert, key = await hass.async_add_executor_job(lambda: provision(
            access_token=TOKEN,
            device=backend.PowertechDevice(uuid=THING, endpoint=ENDPOINT, label="Gate"),
            credentials_base_directory=competing._credentials_base(),
        ))
        pair = (cert, key)
        competing_data = {**expected_data, "cert_path": cert, "key_path": key}
        conflict = await competing._async_apply_reconfiguration(
            entry, expected_data, competing_data, pair,
        )
        assert conflict == "reconfigure_conflict"
        assert await hass.async_add_executor_job(candidate_removed, pair)
        assert dict(entry.data) == expected_data
        assert dict(entry.options) == options
        assert len(reloads) == expected_reloads
        # Both pairs owned by the first transaction survive until recovery.
        assert await hass.async_add_executor_job(pair_exists, old_pair)
        assert await hass.async_add_executor_job(pair_exists, first_pair)
        return competing

    try:
        await asyncio.wait_for(activation_ready.wait(), timeout=10)
        tentative = dict(entry.data)
        assert (tentative["cert_path"], tentative["key_path"]) == first_pair
        if not cancel_during_rollback:
            await cancel_ui()
            await assert_competition_rejected(tentative, 1)

        activation_proceed.set()
        await asyncio.wait_for(recovery_ready.wait(), timeout=10)
        assert dict(entry.data) == old_data
        if cancel_during_rollback:
            await cancel_ui()
        competing = await assert_competition_rejected(old_data, 2)
    finally:
        activation_proceed.set()
        recovery_proceed.set()
        if not task.done():
            await asyncio.wait_for(task, timeout=10)
        await hass.async_block_till_done()

    assert dict(entry.data) == old_data and dict(entry.options) == options
    assert entry.state is ConfigEntryState.LOADED
    assert len(reloads) == 2
    assert len(transports) == 4 and transports[3].started
    assert transports[3].credentials == old_pair
    assert await hass.async_add_executor_job(read_pair, old_pair) == (OLD_CERTIFICATE, OLD_KEY)
    assert await hass.async_add_executor_job(candidate_removed, first_pair)
    assert all(not transport.rejected for transport in transports)

    # The next attempt must reach the normal login path after recovery.
    retry = await competing.async_step_reconfigure(LOGIN_INPUT)
    assert retry["type"] == FlowResultType.FORM
    assert retry["errors"]["base"] == "invalid_auth"
    assert login.call_count == 1



@pytest.mark.parametrize("fail_first", [False, True])
async def test_reconfiguration_allows_independent_gate_activation(
    hass, monkeypatch, tmp_path, fail_first,
):
    """Two distinct config entries can activate independent credential pairs."""
    other_thing = "synthetic-second-gate"
    first_entry, first_client, first_transports = await setup_old_entry(
        hass, monkeypatch, tmp_path,
    )
    second_entry, _, second_transports = await setup_old_entry(
        hass, monkeypatch, tmp_path, thing_id=other_thing,
    )
    assert first_entry.entry_id != second_entry.entry_id
    assert first_entry.unique_id != second_entry.unique_id
    first_data, second_data = dict(first_entry.data), dict(second_entry.data)
    first_options, second_options = dict(first_entry.options), dict(second_entry.options)
    first_old = (first_data["cert_path"], first_data["key_path"])
    second_old = (second_data["cert_path"], second_data["key_path"])
    transports = first_transports + second_transports
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, device_ids=(THING, other_thing),
        fail_new_reload_for=(THING,) if fail_first else (),
    )

    manager = hass.config_entries
    original_reload = manager.async_reload
    ready, proceed = asyncio.Event(), asyncio.Event()
    reloads = []

    async def paused_reload(entry_id):
        reloads.append(entry_id)
        if entry_id == first_entry.entry_id and reloads.count(entry_id) == 1:
            ready.set()
            await proceed.wait()
        return await original_reload(entry_id)

    monkeypatch.setattr(manager, "async_reload", paused_reload)
    result = await start_reconfigure(hass, first_entry)
    assert result["step_id"] == "pin"
    first_pair, = provision.pairs
    first_task = asyncio.create_task(manager.flow.async_configure(
        result["flow_id"], {"pin": SYNTHETIC_PIN},
    ))
    try:
        await asyncio.wait_for(ready.wait(), timeout=10)
        tentative = dict(first_entry.data)
        assert (tentative["cert_path"], tentative["key_path"]) == first_pair
        assert dict(second_entry.data) == second_data

        # Begin and complete the second real Core flow while the first is paused.
        second_result = await asyncio.wait_for(
            start_reconfigure(hass, second_entry), timeout=10,
        )
        assert second_result["step_id"] == "pin"
        assert len(provision.pairs) == 2
        second_pair = provision.pairs[1]
        assert len({first_old, second_old, first_pair, second_pair}) == 4
        second_result = await asyncio.wait_for(
            manager.flow.async_configure(
                second_result["flow_id"], {"pin": SYNTHETIC_PIN},
            ), timeout=10,
        )
        assert second_result["type"] == FlowResultType.ABORT
        assert second_result["reason"] == "reconfigure_successful"
        assert not first_task.done()
        assert dict(first_entry.data) == tentative
        assert hass.data[DOMAIN][first_entry.entry_id] is first_client
        assert (second_entry.data["cert_path"], second_entry.data["key_path"]) == second_pair
        assert second_entry.state is ConfigEntryState.LOADED
        assert dict(second_entry.options) == second_options
        assert reloads == [first_entry.entry_id, second_entry.entry_id]
        second_client = hass.data[DOMAIN][second_entry.entry_id]
        second_runtime = transports[-1]
        assert second_runtime.thing_id == other_thing and second_runtime.credentials == second_pair
        assert second_runtime.started and not second_runtime.stopped
        for pair in (first_old, second_old, first_pair, second_pair):
            assert await hass.async_add_executor_job(pair_exists, pair)
    finally:
        proceed.set()
        first_result = await asyncio.wait_for(first_task, timeout=10)
        await hass.async_block_till_done()

    assert first_result["reason"] == (
        "reconfigure_rolled_back" if fail_first else "reconfigure_successful"
    )
    assert reloads == [first_entry.entry_id, second_entry.entry_id, *(
        [first_entry.entry_id] if fail_first else []
    )]
    assert first_entry.state is second_entry.state is ConfigEntryState.LOADED
    assert dict(first_entry.options) == first_options
    assert dict(second_entry.options) == second_options
    assert (first_entry.data["cert_path"], first_entry.data["key_path"]) == (
        first_old if fail_first else first_pair
    )
    assert (second_entry.data["cert_path"], second_entry.data["key_path"]) == second_pair
    assert hass.data[DOMAIN][second_entry.entry_id] is second_client
    assert not second_runtime.stopped
    assert await hass.async_add_executor_job(pair_exists, first_old)
    assert await hass.async_add_executor_job(pair_exists, second_old)
    assert await hass.async_add_executor_job(pair_exists, second_pair)
    if fail_first:
        assert await hass.async_add_executor_job(candidate_removed, first_pair)
    else:
        assert await hass.async_add_executor_job(pair_exists, first_pair)
    assert all(not transport.rejected for transport in transports)


async def test_reconfiguration_preserves_disabled_entry(hass, monkeypatch, tmp_path):
    """Validated data can be saved without activating an explicitly disabled entry."""
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    assert entry.state is ConfigEntryState.NOT_LOADED
    data, options = dict(entry.data), dict(entry.options)
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports, pin=False,
    )
    result = await start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.disabled_by is ConfigEntryDisabler.USER
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert dict(entry.options) == options
    assert (entry.data["cert_path"], entry.data["key_path"]) == provision.pairs[0]
    assert await hass.async_add_executor_job(
        read_pair, (data["cert_path"], data["key_path"]),
    ) == (OLD_CERTIFICATE, OLD_KEY)
    assert await hass.async_add_executor_job(pair_exists, provision.pairs[0])
    assert len(transports) == 2 and transports[0].stopped
    assert_candidate_stopped(transports[1])


@pytest.mark.parametrize("remove_flow", [False, True])
async def test_account_abort_during_preparation_cleans_after_validation(hass, monkeypatch, remove_flow, tmp_path):
    """Request cancellation or flow removal must not create an entry."""
    _, _, provision, _, transports = install_account_fakes(monkeypatch, tmp_path)
    ready = asyncio.Event()
    proceed = asyncio.Event()
    original_validate = config_flow.PowertechPW200ConfigFlow._async_validate_candidate

    async def pause_validation(flow, **kwargs):
        ready.set()
        await proceed.wait()
        return await original_validate(flow, **kwargs)

    monkeypatch.setattr(config_flow.PowertechPW200ConfigFlow, "_async_validate_candidate", pause_validation)
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "account"})
    flow_id = result["flow_id"]
    task = asyncio.create_task(manager.async_configure(flow_id, LOGIN_INPUT))
    try:
        await asyncio.wait_for(ready.wait(), timeout=10)
        pair, = provision.pairs
        assert await hass.async_add_executor_job(pair_exists, pair)
        if remove_flow:
            manager.async_abort(flow_id)
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await hass.async_add_executor_job(pair_exists, pair)
    finally:
        proceed.set()
    if remove_flow:
        with pytest.raises(asyncio.CancelledError):
            await task
    await hass.async_block_till_done()
    assert not hass.config_entries.async_entries(DOMAIN)
    assert await hass.async_add_executor_job(candidate_removed, pair)
    candidate, = transports
    assert_candidate_stopped(candidate)
    if any(flow["flow_id"] == flow_id for flow in manager.async_progress()):
        manager.async_abort(flow_id)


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


@pytest.mark.parametrize("failure_point", ["before_update", "after_update", "restore"])
async def test_reconfiguration_entry_update_error_retains_both_pairs(
    hass, monkeypatch, tmp_path, caplog, failure_point,
):
    entry, _, transports = await setup_old_entry(hass, monkeypatch, tmp_path)
    old_data, old_options = dict(entry.data), dict(entry.options)
    old_pair = (old_data["cert_path"], old_data["key_path"])
    _, _, provision, _, _ = install_account_fakes(
        monkeypatch, tmp_path, existing=transports,
        fail_new_reload=failure_point == "restore",
    )
    result = await start_reconfigure(hass, entry)
    assert result["step_id"] == "pin"
    candidate, = provision.pairs
    manager = hass.config_entries
    original_update = manager.async_update_entry
    calls = []

    def failing_update(target, **kwargs):
        if target is not entry or "data" not in kwargs:
            return original_update(target, **kwargs)
        calls.append(dict(kwargs["data"]))
        if len(calls) == 1 and failure_point == "before_update":
            raise OSError("SYNTHETIC_PRIVATE_UPDATE_ERROR")
        if len(calls) == 2 and failure_point == "restore":
            raise OSError("SYNTHETIC_PRIVATE_UPDATE_ERROR")
        result = original_update(target, **kwargs)
        if len(calls) == 1 and failure_point == "after_update":
            raise OSError("SYNTHETIC_PRIVATE_UPDATE_ERROR")
        return result

    monkeypatch.setattr(manager, "async_update_entry", failing_update)
    result = await manager.flow.async_configure(result["flow_id"], {"pin": SYNTHETIC_PIN})
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_update_failed"
    assert dict(entry.options) == old_options
    assert len(calls) == (1 if failure_point == "before_update" else 2)
    if failure_point != "restore":
        assert dict(entry.data) == old_data
        assert entry.state is ConfigEntryState.LOADED
    else:
        assert (entry.data["cert_path"], entry.data["key_path"]) == candidate
    assert await hass.async_add_executor_job(pair_exists, old_pair)
    assert await hass.async_add_executor_job(pair_exists, candidate)
    assert "SYNTHETIC_PRIVATE_UPDATE_ERROR" not in caplog.text
    assert all(not transport.rejected for transport in transports)
    assert entry.entry_id not in hass.data.get(config_flow._ACTIVE_RECONFIGURATIONS, ())
