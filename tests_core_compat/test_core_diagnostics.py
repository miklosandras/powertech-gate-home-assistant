"""Run the same diagnostic scenarios on older real Core versions."""

from tests_core.test_core_diagnostics import (
    test_diagnostics_freshness_and_private_logs,
    test_diagnostics_unvalidated_metadata,
    test_mqtt_reason_codes_are_private,
    test_invalid_shadow_envelopes_and_valid_recovery,
)

__all__ = ["test_diagnostics_freshness_and_private_logs", "test_diagnostics_unvalidated_metadata",
           "test_mqtt_reason_codes_are_private", "test_invalid_shadow_envelopes_and_valid_recovery"]
