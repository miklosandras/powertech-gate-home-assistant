"""Run the same config flow scenarios on older real Core versions."""

from tests_core.test_core_config_flow import (
    test_account_abort_during_preparation_cleans_after_validation,
    test_account_config_flow_requires_correct_pin,
    test_legacy_entry_keeps_defaults_and_options,
    test_failed_reconfiguration_reload_restores_previous_entry,
    test_failed_rollback_retains_both_pairs,
    test_reconfiguration_conflict_preserves_newer_data,
    test_reconfiguration_preserves_disabled_entry,
    test_cancelled_reconfiguration_request_finishes_rollback,
    test_manual_setup_rejects_missing_certificate,
    test_missing_shadow_status_rejects_candidate,
    test_reconfigure_abort_discards_only_candidate,
    test_reconfigure_failed_validation_discards_candidate,
    test_reconfigure_pin_preserves_entry_until_verified,
    test_reconfigure_without_pin_reloads_after_valid_shadow,
    test_unknown_model_without_pin_is_experimental,
)

__all__ = [
    "test_account_abort_during_preparation_cleans_after_validation",
    "test_account_config_flow_requires_correct_pin",
    "test_legacy_entry_keeps_defaults_and_options",
    "test_failed_reconfiguration_reload_restores_previous_entry",
    "test_failed_rollback_retains_both_pairs",
    "test_reconfiguration_conflict_preserves_newer_data",
    "test_reconfiguration_preserves_disabled_entry",
    "test_cancelled_reconfiguration_request_finishes_rollback",
    "test_manual_setup_rejects_missing_certificate",
    "test_missing_shadow_status_rejects_candidate",
    "test_reconfigure_abort_discards_only_candidate",
    "test_reconfigure_failed_validation_discards_candidate",
    "test_reconfigure_pin_preserves_entry_until_verified",
    "test_reconfigure_without_pin_reloads_after_valid_shadow",
    "test_unknown_model_without_pin_is_experimental",
]
