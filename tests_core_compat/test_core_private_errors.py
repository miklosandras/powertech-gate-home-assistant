"""Run the same error privacy scenarios on older real Core versions."""

from tests_core.test_core_private_errors import (
    test_account_login_failure_does_not_log_private_exception,
    test_account_discovery_debug_keeps_private_backend_metadata_out,
    test_account_provisioning_errors_do_not_log_private_exception,
    test_manual_certificate_error_does_not_log_private_exception,
    test_reconfigure_error_does_not_log_private_exception,
)

__all__ = [
    "test_account_login_failure_does_not_log_private_exception",
    "test_account_discovery_debug_keeps_private_backend_metadata_out",
    "test_account_provisioning_errors_do_not_log_private_exception",
    "test_manual_certificate_error_does_not_log_private_exception",
    "test_reconfigure_error_does_not_log_private_exception",
]
