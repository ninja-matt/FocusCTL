"""Structured error codes and exit codes for ofctl."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_UNKNOWN_OUTCOME = 75  # EX_TEMPFAIL — NEVER auto-retry without reconcile


@dataclass
class OfctlError(Exception):
    """Structured domain error serialized deterministically to JSON."""

    code: str
    message: str
    retryable: bool = False
    exit_code: int = EXIT_ERROR
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.details:
            payload["details"] = self.details
        return payload


# Canonical error codes
ERR_WRITES_DISABLED = "writes_disabled"
ERR_CIRCUIT_OPEN = "circuit_breaker_open"
ERR_TCC_DENIED = "tcc_automation_denied"
ERR_APP_UNAVAILABLE = "omnifocus_unavailable"
ERR_BRIDGE_UNREADY = "bridge_unready"
ERR_TIMEOUT = "timeout"
ERR_LIMIT_EXCEEDED = "limit_exceeded"
ERR_INVALID_INPUT = "invalid_input"
ERR_INVALID_DATETIME = "invalid_datetime"
ERR_AMBIGUOUS_NAME = "ambiguous_name"
ERR_NOT_FOUND = "not_found"
ERR_DUPLICATE_NAME = "duplicate_name"
ERR_REVISION_MISMATCH = "revision_mismatch"
ERR_APPROVAL_MISMATCH = "approval_sha256_mismatch"
ERR_UNKNOWN_OUTCOME = "outcome_unknown"
ERR_PATH_VIOLATION = "path_violation"
ERR_SCHEMA_DRIFT = "schema_drift"
ERR_INTERNAL = "internal_error"
