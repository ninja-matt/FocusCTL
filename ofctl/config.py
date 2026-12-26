"""Configuration, killswitch enforcement, and path validation for ofctl."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ERR_INVALID_INPUT, ERR_PATH_VIOLATION, OfctlError

DEFAULT_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "OFCTL"
DEFAULT_CONFIG_DIR = Path.home() / ".config" / "ofctl"
DEFAULT_APP_PATH = Path("/Applications/OmniFocus.app")
DEFAULT_OSASCRIPT_PATH = Path("/usr/bin/osascript")

# Hard safety limits
MAX_IO_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_PROJECTS = 1_000
MAX_TAGS = 5_000
MAX_DB_TASKS = 30_000
MAX_RETURNED_TASKS = 5_000
MAX_BATCH_ITEMS = 50
DEFAULT_READ_TIMEOUT_S = 30.0
DEFAULT_WRITE_TIMEOUT_S = 30.0
DEFAULT_CONNECT_TIMEOUT_S = 5.0
BREAKER_FAILURE_THRESHOLD = 3
BREAKER_COOLDOWN_S = 600


@dataclass(frozen=True)
class OfctlConfig:
    support_dir: Path
    config_dir: Path
    journal_path: Path
    audit_log_path: Path
    app_path: Path
    osascript_path: Path
    writes_disabled: bool
    writes_disabled_reason: str | None
    read_timeout_s: float
    write_timeout_s: float
    breaker_threshold: int
    breaker_cooldown_s: int
    max_read_retries: int
    timezone_name: str | None


def validate_safe_path(target: Path, allowed_root: Path) -> Path:
    """Resolve target and reject any '..' or symlink escape outside allowed_root."""
    try:
        root_resolved = allowed_root.expanduser().resolve(strict=False)
        target_resolved = target.expanduser().resolve(strict=False)
    except OSError as exc:
        raise OfctlError(ERR_PATH_VIOLATION, f"Cannot resolve path: {exc}") from exc

    if target_resolved != root_resolved and root_resolved not in target_resolved.parents:
        raise OfctlError(
            ERR_PATH_VIOLATION,
            f"Path escapes allowed root {root_resolved}: {target_resolved}",
        )
    return target_resolved


def _parse_bool_env(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on", "disabled"):
        return True
    if val in ("0", "false", "no", "off", "enabled"):
        return False
    raise OfctlError(ERR_INVALID_INPUT, f"Invalid boolean value for {name}: {raw!r}")


def _parse_strict_bool(val: Any, field: str) -> bool:
    if isinstance(val, bool):
        return val
    raise OfctlError(ERR_INVALID_INPUT, f"Config field {field!r} must be a JSON boolean, got {type(val).__name__}")


def shared_write_stop() -> bool:
    """Only an explicit false in the account policy can permit writes."""
    path = DEFAULT_CONFIG_DIR / "config.json"
    try:
        if path.is_symlink():
            return True
        policy = json.loads(path.read_text(encoding="utf-8"))
        return not isinstance(policy, dict) or policy.get("writes_disabled") is not False
    except (OSError, ValueError):
        return True


def load_config(
    support_dir_override: Path | None = None,
    config_dir_override: Path | None = None,
) -> OfctlConfig:
    """Load config from ~/.config/ofctl/config.json and environment variables."""
    support_dir = (
        support_dir_override
        or Path(os.environ.get("OFCTL_SUPPORT_DIR", str(DEFAULT_SUPPORT_DIR)))
    ).expanduser()
    config_dir = (
        config_dir_override
        or Path(os.environ.get("OFCTL_CONFIG_DIR", str(DEFAULT_CONFIG_DIR)))
    ).expanduser()

    file_cfg: dict[str, Any] = {}
    cfg_file = validate_safe_path(config_dir / "config.json", config_dir)
    if cfg_file.exists():
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise OfctlError(ERR_INVALID_INPUT, "config.json must be a JSON object")
            file_cfg = raw
        except json.JSONDecodeError as exc:
            raise OfctlError(ERR_INVALID_INPUT, f"Invalid JSON in {cfg_file}: {exc}") from exc

    env_disabled = _parse_bool_env("OFCTL_WRITES_DISABLED")
    file_disabled = _parse_strict_bool(file_cfg.get("writes_disabled", False), "writes_disabled")

    if env_disabled is True:
        writes_disabled = True
        reason: str | None = "env:OFCTL_WRITES_DISABLED"
    elif file_disabled or shared_write_stop():
        writes_disabled = True
        reason = "config:writes_disabled"
    else:
        writes_disabled = False
        reason = None

    journal_path = validate_safe_path(support_dir / "journal.sqlite", support_dir)
    audit_log_path = validate_safe_path(support_dir / "audit.jsonl", support_dir)

    return OfctlConfig(
        support_dir=support_dir,
        config_dir=config_dir,
        journal_path=journal_path,
        audit_log_path=audit_log_path,
        app_path=Path(os.environ.get("OFCTL_APP_PATH", str(file_cfg.get("app_path", DEFAULT_APP_PATH)))),
        osascript_path=Path(
            os.environ.get("OFCTL_OSASCRIPT_PATH", str(file_cfg.get("osascript_path", DEFAULT_OSASCRIPT_PATH)))
        ),
        writes_disabled=writes_disabled,
        writes_disabled_reason=reason,
        read_timeout_s=float(file_cfg.get("read_timeout_s", DEFAULT_READ_TIMEOUT_S)),
        write_timeout_s=float(file_cfg.get("write_timeout_s", DEFAULT_WRITE_TIMEOUT_S)),
        breaker_threshold=int(file_cfg.get("breaker_threshold", BREAKER_FAILURE_THRESHOLD)),
        breaker_cooldown_s=int(file_cfg.get("breaker_cooldown_s", BREAKER_COOLDOWN_S)),
        max_read_retries=int(file_cfg.get("max_read_retries", 2)),
        timezone_name=file_cfg.get("timezone") or os.environ.get("OFCTL_TIMEZONE"),
    )


def ensure_private_dir(path: Path) -> None:
    """Create directory with 0700 permissions."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
