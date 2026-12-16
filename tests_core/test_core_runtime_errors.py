"""Runtime failure classification, cleanup and scheduled recovery in real Core."""

import asyncio
import logging
import ssl
from types import SimpleNamespace

import pytest

from homeassistant import config_entries as core_config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

from custom_components.powertech_gate import api, _async_periodic_shadow_refresh
from custom_components.powertech_gate.const import DOMAIN
from tests_core.test_core_lifecycle import OfflineMQTT, connect, setup_test_gate


PRIVATE_DETAIL = "SYNTHETIC_PRIVATE_RUNTIME_ERROR"
PRIVATE_PATH = "/synthetic/private/runtime/error"


def observe_setup_retries(hass, monkeypatch, entry):
    """Use Core's real scheduled retry/cancel callback with controlled expiry."""
    if hass.state is not CoreState.running:
        hass.set_state(CoreState.running)
    original_schedule = core_config_entries.async_call_later
    timers = []

    def schedule_retry(instance, delay, job):
        assert instance is hass and delay > 0
        timer = SimpleNamespace(state=entry.state, cancelled=False, delay=delay)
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


@pytest.mark.parametrize(("stage", "error_type", "message"), [
    ("load", FileNotFoundError, "Powertech certificate, key, or CA file is missing, unreadable, or invalid"),
    ("load", PermissionError, "Powertech certificate, key, or CA file is missing, unreadable, or invalid"),
    ("load", ssl.SSLError, "Powertech certificate, key, or CA file is missing, unreadable, or invalid"),
    ("load", OSError, "Powertech TLS credentials could not be loaded"),
    ("connect", ssl.SSLError,
     "Powertech TLS connection failed because the configured certificate or key was rejected"),
])
async def test_permanent_runtime_error_is_private_and_not_retried(hass, monkeypatch, caplog, stage, error_type, message):
    entry, _, transports = await setup_test_gate(hass, monkeypatch)
    original_data = dict(entry.data)
    original_options = dict(entry.options)
    timers = observe_setup_retries(hass, monkeypatch, entry)
    # Core versions use either the config-entry logger or the integration
    # logger for retry messages (INFO) and full tracebacks (DEBUG).
    caplog.set_level(logging.DEBUG, logger=core_config_entries.__name__)
    caplog.set_level(logging.DEBUG, logger="custom_components.powertech_gate")
    caplog.clear()

    class FailingMQTT(OfflineMQTT):
        def tls_set(self, **kwargs):
            super().tls_set(**kwargs)
            if stage == "load":
                raise error_type(PRIVATE_DETAIL)
        def connect(self, host, port, keepalive):
            assert stage == "connect"
            raise error_type(PRIVATE_DETAIL)

    def factory(*args, **kwargs):
        mqtt = FailingMQTT(*args, **kwargs)
        transports.append(mqtt)
        return mqtt

    monkeypatch.setattr(api.mqtt, "Client", factory)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.entry_id not in hass.data.get(DOMAIN, {})
    assert dict(entry.data) == original_data and dict(entry.options) == original_options
    assert len(transports) == 2 and transports[0].stopped
    failed = transports[-1]
    assert not failed.started
    if stage == "connect":
        assert failed.stopped and failed.disconnected
    assert not timers
    assert entry.reason == message
    assert message in caplog.text
    assert any(record.exc_info and isinstance(record.exc_info[1], ConfigEntryError)
               for record in caplog.records)
    assert PRIVATE_DETAIL not in caplog.text
    assert all(not mqtt.publishes and not mqtt.rejected for mqtt in transports)


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_temporary_runtime_error_retries_and_recovers_privately(hass, monkeypatch, caplog, cleanup_fails):
    entry, _, transports = await setup_test_gate(hass, monkeypatch)
    data, options = dict(entry.data), dict(entry.options)
    timers = observe_setup_retries(hass, monkeypatch, entry)
    # Core versions use either the config-entry logger or the integration
    # logger for retry messages (INFO) and full tracebacks (DEBUG).
    caplog.set_level(logging.DEBUG, logger=core_config_entries.__name__)
    caplog.set_level(logging.DEBUG, logger="custom_components.powertech_gate")
    caplog.clear()

    class FailingMQTT(OfflineMQTT):
        def connect(self, host, port, keepalive):
            try:
                raise OSError(PRIVATE_PATH)
            except OSError as cause:
                raise ConnectionError(PRIVATE_DETAIL) from cause
        def disconnect(self):
            if cleanup_fails:
                self.disconnected = True
                raise OSError(PRIVATE_DETAIL)
            super().disconnect()

    def factory(*args, **kwargs):
        cls = FailingMQTT if len(transports) == 1 else OfflineMQTT
        mqtt = cls(*args, **kwargs)
        transports.append(mqtt)
        return mqtt

    monkeypatch.setattr(api.mqtt, "Client", factory)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.entry_id not in hass.data.get(DOMAIN, {})
    assert len(transports) == 2 and transports[0].stopped
    failed = transports[-1]
    assert not failed.started and failed.stopped and failed.disconnected
    assert dict(entry.data) == data and dict(entry.options) == options
    timer, = timers
    assert timer.state is ConfigEntryState.SETUP_RETRY and not timer.cancelled
    assert entry.reason == "Powertech AWS IoT endpoint is temporarily unavailable"
    assert entry.reason in caplog.text
    assert any(record.exc_info and isinstance(record.exc_info[1], ConfigEntryNotReady)
               for record in caplog.records)
    if cleanup_fails:
        assert "Could not stop Powertech client after setup failure" in caplog.text
    assert PRIVATE_PATH not in caplog.text and PRIVATE_DETAIL not in caplog.text

    # Expire only the saved retry, not arbitrary timers or production timeouts.
    loaded = asyncio.Event()

    def on_state_change():
        if entry.state is ConfigEntryState.LOADED:
            loaded.set()

    unsubscribe = entry.async_on_state_change(on_state_change)
    cancel_expiry = timer.expire()
    try:
        await asyncio.wait_for(loaded.wait(), timeout=10)
    finally:
        if not loaded.is_set():
            cancel_expiry()
        unsubscribe()
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.data) == data and dict(entry.options) == options
    assert len(timers) == 1 and len(transports) == 3 and transports[-1].started
    revived = hass.data[DOMAIN][entry.entry_id]
    assert not revived.is_connected and revived.physical_gate_closed is None
    assert PRIVATE_PATH not in caplog.text and PRIVATE_DETAIL not in caplog.text
    assert all(not mqtt.publishes and not mqtt.rejected for mqtt in transports)


async def test_periodic_shadow_refresh_recovers_from_transport_failure(hass, monkeypatch, caplog):
    _, client, transports = await setup_test_gate(hass, monkeypatch)
    transport, = transports
    await connect(hass, transport)
    original_publish = transport.publish
    calls = []

    def flaky_publish(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError(PRIVATE_DETAIL)
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(transport, "publish", flaky_publish)
    intervals = []

    async def sleep(delay):
        intervals.append(delay)
        if len(intervals) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _async_periodic_shadow_refresh(hass, client, 30, sleep=sleep)
    assert intervals == [30, 30, 30]
    assert len(calls) == 2
    assert "Powertech periodic shadow refresh failed" in caplog.text
    assert PRIVATE_DETAIL not in caplog.text
    assert not transport.rejected
