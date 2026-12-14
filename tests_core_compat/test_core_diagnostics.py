"""Run the same diagnostic scenarios on older real Core versions."""

from tests_core.test_core_diagnostics import (
    test_diagnostics_freshness_and_private_logs,
    test_diagnostics_unvalidated_metadata,
)

__all__ = ["test_diagnostics_freshness_and_private_logs", "test_diagnostics_unvalidated_metadata"]
