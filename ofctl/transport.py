"""Transport abstraction for OmniFocus Omni Automation execution."""

from __future__ import annotations

import json
import subprocess
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from .config import MAX_IO_BYTES
from .errors import (
    ERR_APP_UNAVAILABLE,
    ERR_BRIDGE_UNREADY,
    ERR_LIMIT_EXCEEDED,
    ERR_SCHEMA_DRIFT,
    ERR_TCC_DENIED,
    ERR_TIMEOUT,
    OfctlError,
)
from .omni_scripts import build_jxa_transport_script, build_omni_automation_script


class Transport(ABC):
    """Abstract transport so a future signed Capability Host socket drops in cleanly."""

    @abstractmethod
    def execute(self, payload: dict[str, Any], timeout_s: float) -> tuple[dict[str, Any], float]:
        """Execute payload against OmniFocus and return (parsed_json, duration_ms)."""


class OsascriptTransport(Transport):
    """Direct transport using /usr/bin/osascript -l JavaScript (no shell)."""

    def __init__(self, osascript_path: Path, app_path: Path) -> None:
        self.osascript_path = osascript_path
        self.app_path = app_path

    def execute(self, payload: dict[str, Any], timeout_s: float) -> tuple[dict[str, Any], float]:
        if not self.osascript_path.exists():
            raise OfctlError(
                ERR_APP_UNAVAILABLE,
                f"osascript binary not found at {self.osascript_path}",
                retryable=False,
            )
        if not self.app_path.exists():
            raise OfctlError(
                ERR_APP_UNAVAILABLE,
                f"OmniFocus.app not found at {self.app_path}",
                retryable=False,
            )

        omni_js = build_omni_automation_script(payload)
        jxa_script = build_jxa_transport_script(omni_js)
        encoded = jxa_script.encode("utf-8")
        if len(encoded) > MAX_IO_BYTES:
            raise OfctlError(
                ERR_LIMIT_EXCEEDED,
                f"Request payload ({len(encoded)} bytes) exceeds {MAX_IO_BYTES} byte cap",
            )

        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                [str(self.osascript_path), "-l", "JavaScript", "-"],
                input=encoded,
                capture_output=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise OfctlError(
                ERR_TIMEOUT,
                f"OmniFocus call timed out after {timeout_s}s",
                retryable=True,
            ) from exc
        except OSError as exc:
            raise OfctlError(
                ERR_APP_UNAVAILABLE,
                f"Failed to spawn osascript: {exc}",
                retryable=False,
            ) from exc

        duration_ms = (time.monotonic() - t0) * 1000.0

        if len(proc.stdout) > MAX_IO_BYTES:
            raise OfctlError(
                ERR_LIMIT_EXCEEDED,
                f"OmniFocus response ({len(proc.stdout)} bytes) exceeds {MAX_IO_BYTES} byte cap",
            )

        stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            if "-1743" in stderr_text or "not authorized to send apple events" in stderr_text.lower():
                raise OfctlError(
                    ERR_TCC_DENIED,
                    "Automation permission denied for OmniFocus (-1743). Grant Automation access in System Settings > Privacy & Security > Automation.",
                    retryable=False,
                    details={"stderr": stderr_text[:400]},
                )
            if "-600" in stderr_text or "application isn't running" in stderr_text.lower():
                raise OfctlError(
                    ERR_APP_UNAVAILABLE,
                    "OmniFocus is not running or unavailable (-600).",
                    retryable=True,
                    details={"stderr": stderr_text[:400]},
                )
            raise OfctlError(
                ERR_BRIDGE_UNREADY,
                f"osascript failed (rc={proc.returncode}): {stderr_text[:300]}",
                retryable=True,
            )

        stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
        if not stdout_text:
            raise OfctlError(
                ERR_BRIDGE_UNREADY,
                "OmniFocus returned empty output from evaluateJavascript",
                retryable=True,
            )

        try:
            parsed = json.loads(stdout_text)
        except json.JSONDecodeError as exc:
            raise OfctlError(
                ERR_SCHEMA_DRIFT,
                f"OmniFocus returned non-JSON output: {exc}",
                retryable=False,
            ) from exc

        if not isinstance(parsed, dict) or "ok" not in parsed:
            raise OfctlError(
                ERR_SCHEMA_DRIFT,
                "OmniFocus response missing required 'ok' envelope field",
                retryable=False,
            )

        return parsed, duration_ms


class MockTransport(Transport):
    """Deterministic in-memory transport for unit and failure-injection tests."""

    def __init__(self, handler: Callable[[dict[str, Any], float], dict[str, Any]]) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def execute(self, payload: dict[str, Any], timeout_s: float) -> tuple[dict[str, Any], float]:
        self.calls.append(payload)
        t0 = time.monotonic()
        result = self.handler(payload, timeout_s)
        return result, (time.monotonic() - t0) * 1000.0
