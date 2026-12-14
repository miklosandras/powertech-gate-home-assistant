"""Run the same config flow scenarios on older real Core versions."""

from tests_core.test_core_config_flow import (
    test_account_config_flow_requires_correct_pin,
    test_invalid_reported_pin_rejects_account_flow,
    test_reconfigure_rechecks_pin_after_successful_wait,
    test_legacy_entry_keeps_defaults_and_options,
    test_manual_setup_rejects_missing_certificate,
    test_missing_shadow_status_rejects_candidate,
    test_reconfigure_pin_preserves_entry_until_verified,
    test_unknown_model_without_pin_is_experimental,
)

__all__ = [
    "test_account_config_flow_requires_correct_pin",
    "test_invalid_reported_pin_rejects_account_flow",
    "test_reconfigure_rechecks_pin_after_successful_wait",
    "test_legacy_entry_keeps_defaults_and_options",
    "test_manual_setup_rejects_missing_certificate",
    "test_missing_shadow_status_rejects_candidate",
    "test_reconfigure_pin_preserves_entry_until_verified",
    "test_unknown_model_without_pin_is_experimental",
]
