"""Minimal real-Core fixture for versions before the official pytest package."""

from unittest.mock import AsyncMock

import pytest
from homeassistant import auth, bootstrap, loader
from homeassistant.config_entries import ConfigEntries, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant


@pytest.fixture
async def hass(tmp_path, monkeypatch):
    """Start real registries and config entries in an empty temporary directory."""
    instance = HomeAssistant(str(tmp_path))
    instance.config.skip_pip = True
    instance.config.skip_pip_packages = []
    loader.async_setup(instance)
    instance.config_entries = ConfigEntries(instance, {"homeassistant": {}})

    # Hardware/system inventory and OS process probes are not part of this
    # lifecycle test. The actual Core loader, storage, registries and platforms
    # remain active; the offline runner still rejects network access.
    monkeypatch.setattr(bootstrap, "async_get_system_info", AsyncMock(return_value={}))
    monkeypatch.setattr(bootstrap, "_init_blocking_io_modules_in_executor", lambda: None)

    errors = []
    loop = instance.loop
    original_handler = loop.get_exception_handler()

    def capture_exception(_loop, context):
        errors.append(context.get("exception") or context.get("message"))
        if original_handler is not None:
            original_handler(_loop, context)
        else:
            _loop.default_exception_handler(context)

    loop.set_exception_handler(capture_exception)
    try:
        assert await bootstrap.async_load_base_functionality(instance)
        instance.auth = await auth.auth_manager_from_config(instance, [], [])
        instance.set_state(CoreState.running)
        yield instance
    finally:
        try:
            for entry in instance.config_entries.async_entries():
                if entry.state is ConfigEntryState.LOADED:
                    assert await instance.config_entries.async_unload(entry.entry_id)
            await instance.async_stop(force=True)
        finally:
            loop.set_exception_handler(original_handler)
    assert not errors, errors
