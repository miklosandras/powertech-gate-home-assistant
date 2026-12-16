"""Run the same closure-state scenarios on older real Core versions."""

from tests_core.test_core_closure import (
    test_delayed_status_does_not_replace_newer_position,
    test_immediate_status_waits_for_publish_result,
    test_legacy_ack_attributes_and_uncertainty,
    test_legacy_reconnect_requires_new_feedback,
    test_invalid_position_never_establishes_legacy_endpoint,
    test_invalid_position_cannot_advance_physical_observation_boundary,
    test_ack_privacy_keeps_independent_closure_boundary,
    test_invalid_reported_metadata_withdraws_closure_until_new_read,
    test_invalid_legacy_shadow_status_withdraws_closure,
    test_invalid_shadow_status_does_not_refresh_independent_closure,
    test_unconfirmed_position_never_confirms_physical_closure,
)

__all__ = [
    "test_delayed_status_does_not_replace_newer_position",
    "test_immediate_status_waits_for_publish_result",
    "test_legacy_ack_attributes_and_uncertainty",
    "test_legacy_reconnect_requires_new_feedback",
    "test_invalid_position_never_establishes_legacy_endpoint",
    "test_invalid_position_cannot_advance_physical_observation_boundary",
    "test_ack_privacy_keeps_independent_closure_boundary",
    "test_invalid_reported_metadata_withdraws_closure_until_new_read",
    "test_invalid_legacy_shadow_status_withdraws_closure",
    "test_invalid_shadow_status_does_not_refresh_independent_closure",
    "test_unconfirmed_position_never_confirms_physical_closure",
]
