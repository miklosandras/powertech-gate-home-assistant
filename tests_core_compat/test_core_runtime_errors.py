"""Run the same runtime error scenarios on older real Core versions."""

from tests_core.test_core_runtime_errors import (
    test_permanent_runtime_error_is_private_and_not_retried,
    test_temporary_runtime_error_retries_and_recovers_privately,
)

__all__ = [
    "test_permanent_runtime_error_is_private_and_not_retried",
    "test_temporary_runtime_error_retries_and_recovers_privately",
]
