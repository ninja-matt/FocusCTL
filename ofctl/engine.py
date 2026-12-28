"""Core ofctl engine: circuit breaker, retries, preview/apply/reconcile, and hard gates."""

from __future__ import annotations

import hashlib
import json
import platform
import random
import re
import sys
import time
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any

from . import PROTOCOL_VERSION, __version__
from .actions import EXTENDED, GETTERS, NAMED, action_kind, check_fields, require, validate_preview
from .config import (
    MAX_BATCH_ITEMS,
    MAX_DB_TASKS,
    MAX_IO_BYTES,
    MAX_PROJECTS,
    MAX_RETURNED_TASKS,
    MAX_TAGS,
    OfctlConfig,
    shared_write_stop,
)
from .datetime_utils import parse_local_datetime
from .errors import (
    ERR_APP_UNAVAILABLE,
    ERR_APPROVAL_MISMATCH,
    ERR_BRIDGE_UNREADY,
    ERR_CIRCUIT_OPEN,
    ERR_DUPLICATE_NAME,
    ERR_INTERNAL,
    ERR_INVALID_INPUT,
    ERR_LIMIT_EXCEEDED,
    ERR_NOT_FOUND,
    ERR_REVISION_MISMATCH,
    ERR_SCHEMA_DRIFT,
    ERR_TCC_DENIED,
    ERR_TIMEOUT,
    ERR_UNKNOWN_OUTCOME,
    ERR_WRITES_DISABLED,
    EXIT_UNKNOWN_OUTCOME,
    OfctlError,
)
from .journal import JournalStore
from .transport import Transport


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_sha256(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def compute_task_revision(task: dict[str, Any]) -> str:
    """Deterministic revision hash identical across list reads and show().

    Uses noteLength + modified (always present) rather than raw note body,
    preventing skew when list reads omit full note text.
    """
    note_len = task.get("noteLength")
    if note_len is None:
        note_len = len(task.get("note") or "")
    sig = {
        "id": task.get("id"),
        "name": task.get("name"),
        "noteLength": int(note_len),
        "modified": task.get("modified"),
        "status": task.get("status"),
        "completed": task.get("completed"),
        "dropped": task.get("dropped"),
        "flagged": task.get("flagged"),
        "dueDate": task.get("dueDate"),
        "deferDate": task.get("deferDate"),
        "estimatedMinutes": task.get("estimatedMinutes"),
        "projectId": task.get("projectId"),
        "parentTaskId": task.get("parentTaskId"),
        "hasChildren": task.get("hasChildren"),
        "plannedDate": task.get("plannedDate"),
        "recurrence": task.get("recurrence"),
        "notifications": task.get("notifications"),
        "tags": sorted(t["id"] for t in (task.get("tags") or [])),
    }
    return compute_sha256(sig)


def compute_project_revision(proj: dict[str, Any]) -> str:
    sig = {
        "id": proj.get("id"),
        "name": proj.get("name"),
        "status": proj.get("status"),
        "flagged": proj.get("flagged"),
        "dueDate": proj.get("dueDate"),
        "deferDate": proj.get("deferDate"),
        "folderId": proj.get("folderId"),
        "rootTaskId": proj.get("rootTaskId"),
        "modified": proj.get("modified"),
        "sequential": proj.get("sequential"),
        "childIds": proj.get("childIds"),
        "noteLength": len(proj.get("note") or ""),
    }
    return compute_sha256(sig)


def _limits_payload() -> dict[str, int]:
    return {
        "maxProjects": MAX_PROJECTS,
        "maxTags": MAX_TAGS,
        "maxDbTasks": MAX_DB_TASKS,
        "maxReturned": MAX_RETURNED_TASKS,
    }


class OfctlEngine:
    """Orchestrates all OmniFocus reads, guarded previews, and journaled writes."""

    def __init__(self, config: OfctlConfig, transport: Transport, journal: JournalStore) -> None:
        self.config = config
        self.transport = transport
        self.journal = journal
        self._catalog_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}

    # ---- Guardrails: Killswitch & Circuit Breaker ----

    def _write_stop_reason(self) -> str | None:
        if self.config.writes_disabled:
            return self.config.writes_disabled_reason or "config:writes_disabled"
        return "config:writes_disabled" if shared_write_stop() else None

    def _assert_writes_enabled(self) -> None:
        reason = self._write_stop_reason()
        if reason:
            raise OfctlError(
                ERR_WRITES_DISABLED,
                f"Writes are blocked by killswitch ({reason}).",
                retryable=False,
                details={"reason": reason},
            )

    def _check_breaker_before_call(self, allow_half_open_probe: bool = True) -> None:
        br = self.journal.get_breaker()
        if br["state"] == "closed":
            return
        if not allow_half_open_probe:
            raise OfctlError(ERR_CIRCUIT_OPEN, f"Circuit breaker is {br['state']}.", retryable=True)

        acquired, state_info = self.journal.try_acquire_half_open(self.config.breaker_cooldown_s)
        if not acquired:
            opened_at = float(state_info.get("opened_at_ts") or 0.0)
            remaining = max(0, int(self.config.breaker_cooldown_s - (time.time() - opened_at)))
            raise OfctlError(
                ERR_CIRCUIT_OPEN,
                f"Circuit breaker is {state_info.get('state')} ({state_info.get('open_reason')}); cooldown remaining: {remaining}s.",
                retryable=True,
                details={
                    "state": state_info.get("state"),
                    "failure_streak": state_info.get("failure_streak"),
                    "open_reason": state_info.get("open_reason"),
                    "cooldown_remaining_s": remaining,
                },
            )

        if state_info.get("state") == "half_open":
            res, _ = self._raw_call({"op": "probe"}, timeout_s=min(10.0, self.config.read_timeout_s))
            if not res.get("ok"):
                self.journal.record_failure("half_open_probe_failed", self.config.breaker_threshold, immediate_trip=True)
                raise OfctlError(ERR_BRIDGE_UNREADY, "Half-open canary probe failed", retryable=True)

    def _raw_call(self, payload: dict[str, Any], timeout_s: float) -> tuple[dict[str, Any], float]:
        op_name = str(payload.get("op", "unknown"))
        t0 = time.monotonic()
        try:
            res, dur_ms = self.transport.execute(payload, timeout_s)
            if op_name == "probe" and res.get("ok") and (
                res.get("appName") != "OmniFocus"
                or not isinstance(res.get("appVersion"), str) or not res["appVersion"]
                or not isinstance(res.get("buildVersion"), str) or not res["buildVersion"]
            ):
                raise OfctlError(ERR_SCHEMA_DRIFT, "Invalid OmniFocus version probe")
        except OfctlError as exc:
            dur_ms = (time.monotonic() - t0) * 1000.0
            immediate = exc.code in (ERR_TCC_DENIED, ERR_APP_UNAVAILABLE)
            self.journal.record_failure(
                reason=f"{exc.code}: {exc.message[:120]}",
                threshold=self.config.breaker_threshold,
                immediate_trip=immediate,
            )
            self.journal.record_metric(op_name, dur_ms, ok=False, error_code=exc.code)
            raise

        self.journal.record_metric(
            op_name, dur_ms, ok=bool(res.get("ok")), error_code=res.get("error")
        )
        if not res.get("ok") and res.get("error") == ERR_INTERNAL:
            self.journal.record_failure(
                reason=f"js_internal_error: {str(res.get('message', ''))[:120]}",
                threshold=self.config.breaker_threshold,
                immediate_trip=False,
            )
        return res, dur_ms

    def _execute_read(self, payload: dict[str, Any], require_complete: bool = False) -> dict[str, Any]:
        """Execute a read-only Omni Automation call with circuit breaker and bounded jittered retry."""
        self._check_breaker_before_call()
        full_payload = {**payload, "limits": _limits_payload()}
        attempts = 1 + max(0, self.config.max_read_retries)
        last_err: OfctlError | None = None

        for attempt in range(attempts):
            try:
                res, _ = self._raw_call(full_payload, self.config.read_timeout_s)
                if not res.get("ok"):
                    raise OfctlError(
                        str(res.get("error", ERR_BRIDGE_UNREADY)),
                        str(res.get("message", "OmniFocus returned error")),
                        retryable=False,
                        details={k: v for k, v in res.items() if k not in ("ok", "error", "message")},
                    )
                if require_complete and not res.get("complete"):
                    raise OfctlError(
                        ERR_BRIDGE_UNREADY,
                        "Read response missing required complete=true invariant",
                        retryable=True,
                    )
                return res
            except OfctlError as exc:
                last_err = exc
                if not exc.retryable or attempt >= attempts - 1:
                    raise
                backoff = (0.25 * (2**attempt)) + random.uniform(0.0, 0.1)
                time.sleep(backoff)

        assert last_err is not None
        raise last_err

    # ---- Diagnostics & Metadata ----

    def doctor(self) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        checks.append({"name": "platform", "status": "ok", "detail": platform.platform()})
        checks.append({"name": "python", "status": "ok", "detail": sys.version.split()[0]})
        checks.append(
            {
                "name": "killswitch",
                "status": "ok",
                "detail": f"writes_disabled={bool(self._write_stop_reason())}",
            }
        )
        checks.append(
            {
                "name": "journal_db",
                "status": "ok" if self.config.journal_path.exists() else "warn",
                "detail": str(self.config.journal_path),
            }
        )

        probe_ok = False
        probe_data: dict[str, Any] | None = None
        probe_err: str | None = None
        try:
            res, dur_ms = self._raw_call({"op": "probe"}, timeout_s=min(10.0, self.config.read_timeout_s))
            if res.get("ok"):
                probe_ok = True
                probe_data = res
                checks.append(
                    {
                        "name": "omnifocus_canary",
                        "status": "ok",
                        "detail": f"OmniFocus {res.get('appVersion')} reachable in {round(dur_ms, 1)}ms",
                    }
                )
            else:
                probe_err = str(res.get("message", "probe failed"))
                checks.append({"name": "omnifocus_canary", "status": "fail", "detail": probe_err})
        except OfctlError as exc:
            probe_err = f"{exc.code}: {exc.message}"
            checks.append({"name": "omnifocus_canary", "status": "fail", "detail": probe_err})

        return {
            "ok": probe_ok,
            "version": __version__,
            "protocolVersion": PROTOCOL_VERSION,
            "writesEnabled": not self._write_stop_reason(),
            "writesDisabledReason": self._write_stop_reason(),
            "circuitBreaker": self.journal.get_breaker(),
            "metrics": self.journal.get_metrics_summary(),
            "unresolvedDeadLetters": len(self.journal.get_dead_letters(unresolved_only=True)),
            "probe": probe_data,
            "error": probe_err,
            "checks": checks,
        }

    def capabilities(self) -> dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "protocolVersion": PROTOCOL_VERSION,
            "transport": type(self.transport).__name__,
            "namedActions": sorted(NAMED | set(GETTERS)),
            "customPerspectiveContents": False,
            "recurrence": "fixed daily, weekly, monthly or yearly; optional interval",
            "notifications": "absolute dates only",
            "writesEnabled": not self._write_stop_reason(),
            "writesDisabledReason": self._write_stop_reason(),
            "limits": {
                "maxIoBytes": MAX_IO_BYTES,
                "maxProjects": MAX_PROJECTS,
                "maxTags": MAX_TAGS,
                "maxDbTasks": MAX_DB_TASKS,
                "maxReturnedTasks": MAX_RETURNED_TASKS,
                "maxBatchItems": MAX_BATCH_ITEMS,
                "readTimeoutSeconds": self.config.read_timeout_s,
                "writeTimeoutSeconds": self.config.write_timeout_s,
            },
            "hardGates": {
                "killswitch": "OFCTL_WRITES_DISABLED=true or ~/.config/ofctl/config.json writes_disabled=true",
                "previewRequiredForDestructive": True,
                "optimisticConcurrency": "revisionHash checked before apply",
                "idempotency": "operation_id tracked in SQLite WAL journal",
                "unknownOutcomeExitCode": EXIT_UNKNOWN_OUTCOME,
            },
        }

    def breaker_reset(self) -> dict[str, Any]:
        state = self.journal.reset_breaker()
        self.journal.write_audit("breaker_reset", "succeeded")
        return {"ok": True, "circuitBreaker": state}

    # ---- Read Operations ----

    def _stamp_tasks(self, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for t in tasks:
            t["revisionHash"] = compute_task_revision(t)
        return tasks

    def stats(self) -> dict[str, Any]:
        return self._execute_read({"op": "stats"}, require_complete=True)

    def inbox(self, include_completed: bool = False, include_notes: bool = False) -> dict[str, Any]:
        res = self._execute_read(
            {"op": "inbox", "includeCompleted": include_completed, "includeNotes": include_notes},
            require_complete=True,
        )
        res["tasks"] = self._stamp_tasks(res.get("tasks", []))
        return res

    def flagged(self, include_notes: bool = False) -> dict[str, Any]:
        res = self._execute_read({"op": "flagged", "includeNotes": include_notes}, require_complete=True)
        res["tasks"] = self._stamp_tasks(res.get("tasks", []))
        return res

    def forecast(self, days: int = 7, include_deferred: bool = True, include_notes: bool = False,
                 limit: int = MAX_RETURNED_TASKS, offset: int = 0, *, auto_compact: bool = False) -> dict[str, Any]:
        if days < 1 or days > 365:
            raise OfctlError(ERR_INVALID_INPUT, "days must be between 1 and 365")
        if not 1 <= limit <= MAX_RETURNED_TASKS or offset < 0:
            raise OfctlError(ERR_INVALID_INPUT, f"limit must be 1..{MAX_RETURNED_TASKS} and offset >= 0")
        now = datetime.now(timezone.utc)
        horizon = now + timedelta(days=days)
        res = self._execute_read(
            {
                "op": "forecast",
                "autoCompact": auto_compact,
                "limit": limit,
                "offset": offset,
                "nowUtc": now.isoformat(timespec="milliseconds"),
                "horizonUtc": horizon.isoformat(timespec="milliseconds"),
                "includeDeferred": include_deferred,
                "includeNotes": include_notes,
            },
            require_complete=True,
        )
        if res.get("compact"):
            return res
        res["overdue"] = self._stamp_tasks(res.get("overdue", []))
        res["upcoming"] = self._stamp_tasks(res.get("upcoming", []))
        res["deferred"] = self._stamp_tasks(res.get("deferred", []))
        return res

    def _catalog(self, op: str, status: str = "") -> dict[str, Any]:
        key = (op, status)
        cached = self._catalog_cache.get(key)
        if cached and time.monotonic() < cached[0]:
            if self.journal.get_breaker()["state"] == "closed":
                return deepcopy(cached[1])
        payload = {"op": op}
        if status:
            payload["status"] = status
        result = self._execute_read(payload, require_complete=True)
        self._catalog_cache[key] = (time.monotonic() + 5, deepcopy(result))
        return result

    def projects(self, status: str = "active") -> dict[str, Any]:
        if status not in ("active", "on_hold", "completed", "dropped", "all"):
            raise OfctlError(ERR_INVALID_INPUT, f"Invalid project status filter: {status!r}")
        res = self._catalog("projects", status)
        for p in res.get("projects", []):
            p["revisionHash"] = compute_project_revision(p)
        return res

    def tags(self, status: str = "active") -> dict[str, Any]:
        if status not in ("active", "on_hold", "dropped", "all"):
            raise OfctlError(ERR_INVALID_INPUT, f"Invalid tag status filter: {status!r}")
        return self._catalog("tags", status)

    def folders(self) -> dict[str, Any]:
        return self._catalog("folders")

    def perspectives(self) -> dict[str, Any]:
        return self._catalog("perspectives")

    def search(
        self,
        query: str = "",
        project: str | None = None,
        tag: str | None = None,
        flagged_only: bool = False,
        include_completed: bool = False,
        include_notes: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        if limit < 1 or limit > MAX_RETURNED_TASKS:
            raise OfctlError(ERR_INVALID_INPUT, f"limit must be 1..{MAX_RETURNED_TASKS}")
        if offset < 0:
            raise OfctlError(ERR_INVALID_INPUT, "offset must be >= 0")
        res = self._execute_read(
            {
                "op": "search",
                "query": query,
                "project": project,
                "tag": tag,
                "flaggedOnly": flagged_only,
                "includeCompleted": include_completed,
                "includeNotes": include_notes,
                "limit": limit,
                "offset": offset,
            },
            require_complete=True,
        )
        res["tasks"] = self._stamp_tasks(res.get("tasks", []))
        return res

    def show(self, item_id: str, kind: str = "task") -> dict[str, Any]:
        if not item_id or not isinstance(item_id, str):
            raise OfctlError(ERR_INVALID_INPUT, "id is required")
        res = self._execute_read({"op": "show", "id": item_id, "kind": kind})
        return self._stamp_item(res, kind)

    def _stamp_item(self, res: dict[str, Any], kind: str) -> dict[str, Any]:
        if kind == "task" and "item" in res:
            res["item"]["revisionHash"] = compute_task_revision(res["item"])
        elif kind == "project" and "item" in res:
            res["item"]["revisionHash"] = compute_project_revision(res["item"])
            if "tasks" in res:
                res["tasks"] = self._stamp_tasks(res["tasks"])
        elif kind in ("tag", "folder") and "item" in res:
            res["item"]["revisionHash"] = compute_sha256(res["item"])
        return res

    def _inspect_extended(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        res = self._execute_read({"op": "inspect_extended", "action": action, "args": args})
        if args.get("id"):
            if not isinstance(res.get("item"), dict) or res["item"].get("id") != args["id"]:
                raise OfctlError(ERR_SCHEMA_DRIFT, "Inspection target mismatch")
            self._stamp_item(res, action_kind(action))
        return res

    def preview_extended(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        require(action in EXTENDED, "Unknown action")
        check_fields(action, args)
        args = dict(args)
        if "name" in args:
            args["name"] = args["name"].strip()
        if args.get("rule") is not None:
            require(re.fullmatch(r"FREQ=(DAILY|WEEKLY|MONTHLY|YEARLY)(;INTERVAL=[1-9][0-9]{0,2})?",
                                 args["rule"]), "Unsupported fixed repetition rule")
        for key in ("planned_date", "fire_date"):
            if key in args:
                args[key] = parse_local_datetime(args[key], self.config.timezone_name)
        target = args.get("id")
        inspection = self._inspect_extended(action, args)
        before = inspection.get("item")
        snapshot = inspection["snapshot"]
        plan = {
            "operation": action, "operationId": str(uuid.uuid4()),
            "targetId": target, "revisionBefore": before["revisionHash"] if before else None,
            "affectedScope": snapshot["scope"],
            "reversibility": "irreversible_delete" if action.startswith("delete_") else "compensating_action_only",
            "payload": {"op": "apply_extended", "action": action, "id": target, "args": args, "snapshot": snapshot},
        }
        plan["approvalSha256"] = compute_sha256(plan)
        return {"ok": True, "preview": plan, "before": before}

    # ---- Phase 1: Previews (Read-Only, Compute Deterministic approvalSha256) ----

    def preview_create_task(
        self,
        name: str,
        project: str | None = None,
        parent_task_id: str | None = None,
        tags: list[str] | None = None,
        due_date: str | None = None,
        defer_date: str | None = None,
        estimated_minutes: int | None = None,
        flagged: bool = False,
        note: str | None = None,
        allow_duplicate: bool = False,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        if not name or not name.strip():
            raise OfctlError(ERR_INVALID_INPUT, "Task name must be non-empty")
        if project is not None and not project.strip():
            raise OfctlError(ERR_INVALID_INPUT, "project cannot be an empty string")
        if project and parent_task_id:
            raise OfctlError(ERR_INVALID_INPUT, "Specify either project or parent_task_id, not both")

        due_utc = parse_local_datetime(due_date, self.config.timezone_name)
        defer_utc = parse_local_datetime(defer_date, self.config.timezone_name)

        resolved = self._execute_read(
            {"op": "resolve_create_task", "name": name.strip(), "project": project,
             "parentTaskId": parent_task_id, "tags": tags or []}
        )

        dupes = resolved.get("duplicates", [])
        if dupes and not allow_duplicate:
            raise OfctlError(
                ERR_DUPLICATE_NAME,
                f"Active task with identical name already exists in destination ({len(dupes)} match(es)). Pass allow_duplicate=true to override.",
                details={"duplicates": dupes},
            )

        dest_id = parent_task_id or (resolved["project"]["id"] if resolved.get("project") else "inbox")
        plan = {
            "operation": "create_task",
            "operationId": operation_id or str(uuid.uuid4()),
            "reversibility": "reversible",
            "affectedScope": [f"destination:{dest_id}"],
            "payload": {
                "op": "apply_create_task",
                "name": name.strip(),
                "projectId": resolved["project"]["id"] if resolved.get("project") else None,
                "projectName": resolved["project"]["name"] if resolved.get("project") else "Inbox",
                "parentTaskId": parent_task_id,
                "allowDuplicate": allow_duplicate,
                "tagIds": [t["id"] for t in resolved.get("tags", [])],
                "tagNames": [t["name"] for t in resolved.get("tags", [])],
                "dueDateUtc": due_utc,
                "deferDateUtc": defer_utc,
                "estimatedMinutes": estimated_minutes,
                "flagged": bool(flagged),
                "note": note,
            },
            "revisionBefore": None,
            "targetId": None,
        }
        plan["approvalSha256"] = compute_sha256(plan)
        return {"ok": True, "preview": plan, "duplicates": dupes}

    def preview_update_task(
        self,
        task_id: str,
        name: str | None = None,
        note: str | None = None,
        due_date: str | None = ...,  # type: ignore[assignment]
        defer_date: str | None = ...,  # type: ignore[assignment]
        estimated_minutes: int | None = ...,  # type: ignore[assignment]
        flagged: bool | None = None,
        set_tags: list[str] | None = None,
        move_to_project: str | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        current = self.show(task_id, kind="task")["item"]
        require(not current.get("isProjectRoot"), "Use the project action")
        rev_before = current["revisionHash"]

        apply_payload: dict[str, Any] = {"op": "apply_update_task", "id": task_id}
        if name is not None:
            if not name.strip():
                raise OfctlError(ERR_INVALID_INPUT, "Task name cannot be empty")
            apply_payload["name"] = name.strip()
        if note is not None:
            apply_payload["note"] = note
        if due_date is not ...:
            apply_payload["dueDateUtc"] = parse_local_datetime(due_date, self.config.timezone_name)
        if defer_date is not ...:
            apply_payload["deferDateUtc"] = parse_local_datetime(defer_date, self.config.timezone_name)
        if estimated_minutes is not ...:
            apply_payload["estimatedMinutes"] = estimated_minutes
        if flagged is not None:
            apply_payload["flagged"] = bool(flagged)
        if move_to_project is not None and not move_to_project.strip():
            raise OfctlError(ERR_INVALID_INPUT, "move_to_project must be a non-empty project name or ID")
        if set_tags is not None or move_to_project is not None:
            res = self._execute_read({"op": "resolve_refs", "tags": set_tags or [],
                                      "project": move_to_project.strip() if move_to_project else None})
            if set_tags is not None:
                if len(res.get("tags", [])) != len(set_tags):
                    raise OfctlError(ERR_SCHEMA_DRIFT, "Incomplete tag resolution")
                apply_payload["setTagIds"] = [t["id"] for t in res["tags"]]
            if move_to_project is not None:
                if not res.get("project"):
                    raise OfctlError(ERR_NOT_FOUND, f"Project not found: {move_to_project}")
                apply_payload["moveToProjectId"] = res["project"]["id"]

        require(len(apply_payload) > 2, "No task changes provided")
        scope = [f"task:{task_id}"]
        if "moveToProjectId" in apply_payload:
            require(not current.get("hasChildren") and not current.get("automaticAncestor"), "Move could cascade")
            scope.append("destination:" + apply_payload["moveToProjectId"])
        plan = {
            "operation": "update_task",
            "operationId": operation_id or str(uuid.uuid4()),
            "reversibility": "reversible",
            "affectedScope": scope,
            "payload": apply_payload,
            "revisionBefore": rev_before,
            "targetId": task_id,
        }
        plan["approvalSha256"] = compute_sha256(plan)
        return {"ok": True, "preview": plan, "before": current}

    def preview_complete_task(
        self, task_id: str, completed: bool = True, operation_id: str | None = None
    ) -> dict[str, Any]:
        current = self.show(task_id, kind="task")["item"]
        require(not current.get("isProjectRoot"), "Use the project action")
        rev_before = current["revisionHash"]
        require(not current.get("hasChildren") and not current.get("automaticAncestor"), "Completion could cascade")
        reversibility = (
            "compensating_action_only" if (completed and current.get("isRepeating")) else "reversible"
        )
        warnings = []
        if completed and current.get("isRepeating"):
            warnings.append(
                "Task has a repetition rule: completing it spawns the next occurrence. Never blindly retry if outcome is unknown."
            )
        plan = {
            "operation": "complete_task",
            "operationId": operation_id or str(uuid.uuid4()),
            "reversibility": reversibility,
            "affectedScope": [f"task:{task_id}"],
            "payload": {"op": "apply_complete_task", "id": task_id, "completed": bool(completed)},
            "revisionBefore": rev_before,
            "targetId": task_id,
        }
        plan["approvalSha256"] = compute_sha256(plan)
        return {"ok": True, "preview": plan, "before": current, "warnings": warnings}

    def preview_drop_or_delete(
        self,
        item_id: str,
        mode: str,
        kind: str = "task",
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        if mode not in ("drop", "delete"):
            raise OfctlError(ERR_INVALID_INPUT, "mode must be 'drop' or 'delete'")
        if kind not in ("task", "project"):
            raise OfctlError(ERR_INVALID_INPUT, "kind must be 'task' or 'project'")

        result = self.show(item_id, kind=kind)
        current = result["item"]
        require(not current.get("isProjectRoot"), "Use the project action")
        require(not current.get("hasChildren") and not result.get("tasks") and not current.get("automaticAncestor"),
                "Removal could cascade")
        rev_before = current["revisionHash"]
        reversibility = "irreversible_delete" if mode == "delete" else "reversible"
        plan = {
            "operation": f"{mode}_{kind}",
            "operationId": operation_id or str(uuid.uuid4()),
            "reversibility": reversibility,
            "affectedScope": [f"{kind}:{item_id}"],
            "payload": {"op": "apply_drop_or_delete", "id": item_id, "kind": kind, "mode": mode},
            "revisionBefore": rev_before,
            "targetId": item_id,
        }
        plan["approvalSha256"] = compute_sha256(plan)
        return {
            "ok": True,
            "preview": plan,
            "before": current,
            "warning": "No true undo exists for delete (only OmniFocus local backup restore)."
            if mode == "delete"
            else "Drop marks item dropped; recoverable in OmniFocus unless purged.",
        }

    # ---- Phase 2: Guarded Apply ----

    @staticmethod
    def _verify_preview_hash(preview: Any, approval_sha256: str) -> None:
        if not isinstance(preview, dict) or "payload" not in preview or "operationId" not in preview:
            raise OfctlError(ERR_INVALID_INPUT, "Invalid preview object")
        plan_without_hash = {k: v for k, v in preview.items() if k != "approvalSha256"}
        expected_hash = compute_sha256(plan_without_hash)
        if approval_sha256 != expected_hash or preview.get("approvalSha256") != expected_hash:
            raise OfctlError(
                ERR_APPROVAL_MISMATCH,
                "approval_sha256 does not match preview plan; re-run preview and confirm exact plan.",
            )

    def _confirm_delete(self, kind: str, target_id: str, result: dict[str, Any]) -> dict[str, Any]:
        # A deleted object can still be visible inside the mutating evaluation.
        if result.get("ok") is True and (result.get("deletedId") != target_id or result.get("error")):
            raise OfctlError(ERR_SCHEMA_DRIFT, "Delete acknowledgement ID mismatch")
        check, _ = self._raw_call(
            {"op": "verify_delete", "kind": kind, "id": target_id}, self.config.read_timeout_s
        )
        if (check.get("ok") is not True or check.get("absent") is not True
                or check.get("kind") != kind or check.get("id") != target_id):
            raise OfctlError(ERR_SCHEMA_DRIFT, "Delete not confirmed by independent lookup")
        if result.get("error") == ERR_INTERNAL:
            return {"ok": True, "deletedId": target_id, "kind": kind, "mode": "delete"}
        return result

    def apply(self, preview: dict[str, Any], approval_sha256: str, *, action: str | None = None) -> dict[str, Any]:
        self._assert_writes_enabled()
        self._verify_preview_hash(preview, approval_sha256)
        validate_preview(preview, action)
        self._check_breaker_before_call()

        op_id = str(preview["operationId"])
        op_type = str(preview["operation"])
        target_id = preview.get("targetId")
        rev_before = preview.get("revisionBefore")
        reversibility = str(preview.get("reversibility", "reversible"))

        existing_pre = self.journal.get_operation(op_id)
        if existing_pre is not None:
            require(existing_pre.get("approval_sha256") == approval_sha256, "Operation ID reused for another plan")
            st = existing_pre["status"]
            if st in ("succeeded", "reconciled_succeeded"):
                return {
                    "ok": True,
                    "idempotentReplay": True,
                    "operationId": op_id,
                    "status": st,
                    "resultId": existing_pre.get("result_id"),
                }
            if st in ("unknown", "pending"):
                raise OfctlError(
                    ERR_UNKNOWN_OUTCOME,
                    f"Operation {op_id} is already in '{st}' state. Run reconcile before any retry.",
                    retryable=False,
                    exit_code=EXIT_UNKNOWN_OUTCOME,
                    details={"operationId": op_id, "journalStatus": st},
                )
            raise OfctlError(
                ERR_INVALID_INPUT,
                f"Operation {op_id} previously failed ({existing_pre.get('error_code')}); generate a fresh preview/operationId.",
            )

        inspection = None
        if op_type in EXTENDED:
            inspection = self._inspect_extended(op_type, preview["payload"]["args"])
        if target_id and rev_before:
            kind = action_kind(op_type)
            live = (inspection if inspection is not None else self.show(target_id, kind=kind))["item"]
            if live["revisionHash"] != rev_before:
                self.journal.write_audit(op_type, "revision_mismatch", op_id, target_id, ERR_REVISION_MISMATCH, reversibility)
                raise OfctlError(
                    ERR_REVISION_MISMATCH,
                    f"Target {target_id} changed since preview (expected {rev_before[:12]}, got {live['revisionHash'][:12]}). Re-run preview.",
                    retryable=False,
                )

        if inspection is not None and inspection["snapshot"] != preview["payload"]["snapshot"]:
            raise OfctlError(ERR_REVISION_MISMATCH, "Action scope changed; preview again")
        self._assert_writes_enabled()
        # Metadata-only summary (never task titles or notes)
        raced = self.journal.record_intent(
            operation_id=op_id,
            operation_type=op_type,
            approval_sha256=approval_sha256,
            target_id=target_id,
            revision_before=rev_before,
            reversibility=reversibility,
            summary=f"{op_type} target={target_id or 'new'}",
        )
        if raced is not None:
            raise OfctlError(
                ERR_UNKNOWN_OUTCOME,
                f"Concurrent duplicate apply detected for operation {op_id}; run reconcile.",
                retryable=False,
                exit_code=EXIT_UNKNOWN_OUTCOME,
            )

        # Execute write — NEVER auto-retry; classify ANY post-intent transport/parse/limit failure as unknown (exit 75)
        try:
            self._assert_writes_enabled()
            self._catalog_cache.clear()
            res, _ = self._raw_call(preview["payload"], self.config.write_timeout_s)
            if op_type.startswith("delete_") and not isinstance(res.get("ok"), bool):
                raise OfctlError(ERR_SCHEMA_DRIFT, "Invalid delete response")
            if op_type.startswith("delete_") and (res.get("ok") is True or res.get("error") == ERR_INTERNAL):
                try:
                    res = self._confirm_delete(action_kind(op_type), target_id, res)
                except OfctlError as exc:
                    raise OfctlError(ERR_SCHEMA_DRIFT, "Unable to verify deletion") from exc
            elif res.get("error") == ERR_INTERNAL:
                raise OfctlError(ERR_SCHEMA_DRIFT, "Native mutation interrupted; verify before retrying")
            if res.get("ok"):
                result_id = res.get("deletedId") if op_type.startswith("delete_") else (res.get("item") or {}).get("id")
                if not result_id or (target_id and result_id != target_id):
                    raise OfctlError(ERR_SCHEMA_DRIFT, "Mutation readback missing or inconsistent")
        except OfctlError as exc:
            if exc.code in (ERR_TIMEOUT, ERR_BRIDGE_UNREADY, ERR_SCHEMA_DRIFT, ERR_LIMIT_EXCEEDED):
                self.journal.update_operation(op_id, status="unknown", error_code=exc.code)
                self.journal.record_dead_letter(op_id, op_type, target_id, exc.code, exc.message)
                self.journal.write_audit(op_type, "unknown", op_id, target_id, exc.code, reversibility)
                raise OfctlError(
                    ERR_UNKNOWN_OUTCOME,
                    f"Write outcome uncertain ({exc.code}). Do NOT retry blindly; run `ofctl reconcile --operation-id {op_id}`.",
                    retryable=False,
                    exit_code=EXIT_UNKNOWN_OUTCOME,
                    details={"operationId": op_id, "underlyingError": exc.code},
                ) from exc
            self.journal.update_operation(op_id, status="failed", error_code=exc.code)
            self.journal.write_audit(op_type, "failed", op_id, target_id, exc.code, reversibility)
            raise

        if not res.get("ok"):
            err_code = str(res.get("error", ERR_INTERNAL))
            self.journal.update_operation(op_id, status="failed", error_code=err_code)
            self.journal.write_audit(op_type, "failed", op_id, target_id, err_code, reversibility)
            raise OfctlError(err_code, str(res.get("message", "Mutation failed")), retryable=False)

        result_id = None
        if "item" in res and isinstance(res["item"], dict):
            result_id = res["item"].get("id")
            if "status" in res["item"] and "inInbox" in res["item"]:
                res["item"]["revisionHash"] = compute_task_revision(res["item"])
            elif "rootTaskId" in res["item"]:
                res["item"]["revisionHash"] = compute_project_revision(res["item"])
        elif "deletedId" in res:
            result_id = res["deletedId"]

        self.journal.update_operation(op_id, status="succeeded", result_id=result_id)
        self.journal.write_audit(op_type, "succeeded", op_id, result_id or target_id, None, reversibility)
        return {"ok": True, "operationId": op_id, "status": "succeeded", "resultId": result_id, "result": res}

    def reconcile(self, operation_id: str, preview=None, observed_id=None) -> dict[str, Any]:
        """Read-only OmniFocus check to resolve an unknown/pending journal operation."""
        row = self.journal.get_operation(operation_id)
        if not row:
            raise OfctlError(ERR_NOT_FOUND, f"No journal record for operation_id={operation_id}")

        if row["status"] in ("succeeded", "reconciled_succeeded", "failed", "reconciled_not_applied"):
            return {"ok": True, "operationId": operation_id, "outcome": row["status"], "record": row}

        target_id = row.get("target_id")
        rev_before = row.get("revision_before")
        op_type = row.get("operation_type", "")

        if op_type in EXTENDED and preview is not None:
            self._verify_preview_hash(preview, row["approval_sha256"])
            validate_preview(preview, op_type)
            require(preview["operationId"] == operation_id, "Wrong operation ID")
            candidate = target_id or observed_id
            require(isinstance(candidate, str) and candidate, "Supply the observed creation ID")
            payload = preview["payload"]
            if not target_id:
                require(candidate not in payload["snapshot"]["siblings"], "Candidate predates creation")
            check = self._execute_read({"op": "verify_extended", "id": candidate, "action": op_type,
                                        "args": payload["args"]})
            if check.get("matches") is True:
                self.journal.update_operation(operation_id, "reconciled_succeeded", result_id=candidate)
                self.journal.resolve_dead_letter(operation_id)
                self.journal.write_audit("reconcile", "reconciled_succeeded", operation_id, candidate)
                return {"ok": True, "operationId": operation_id, "outcome": "reconciled_succeeded",
                        "detail": "Observed state matches the approved result."}
            return {"ok": True, "operationId": operation_id, "outcome": "unknown"}

        if not target_id:
            return {
                "ok": True,
                "operationId": operation_id,
                "outcome": "unknown",
                "message": "Create operation has no pre-assigned target_id; inspect OmniFocus via ofctl_search before re-creating.",
                "record": row,
            }

        kind = action_kind(op_type)
        try:
            live = self.show(target_id, kind=kind)["item"]
        except OfctlError as exc:
            if exc.code == ERR_NOT_FOUND and op_type.startswith("delete_"):
                self.journal.update_operation(operation_id, status="reconciled_succeeded", result_id=target_id)
                self.journal.resolve_dead_letter(operation_id)
                self.journal.write_audit("reconcile", "reconciled_succeeded", operation_id, target_id)
                return {
                    "ok": True,
                    "operationId": operation_id,
                    "outcome": "reconciled_succeeded",
                    "detail": "Target is absent, confirming delete succeeded.",
                }
            return {"ok": True, "operationId": operation_id, "outcome": "unknown", "detail": str(exc)}

        if op_type in EXTENDED:
            return {"ok": True, "operationId": operation_id, "outcome": "unknown",
                    "detail": "Inspect target and related objects; a revision alone cannot prove this change."}
        if rev_before and live["revisionHash"] == rev_before:
            self.journal.update_operation(operation_id, status="reconciled_not_applied")
            self.journal.resolve_dead_letter(operation_id)
            self.journal.write_audit("reconcile", "reconciled_not_applied", operation_id, target_id)
            return {
                "ok": True,
                "operationId": operation_id,
                "outcome": "reconciled_not_applied",
                "detail": "Target revision matches pre-mutation revisionBefore; mutation did not apply.",
            }

        self.journal.update_operation(operation_id, status="reconciled_succeeded", result_id=target_id)
        self.journal.resolve_dead_letter(operation_id)
        self.journal.write_audit("reconcile", "reconciled_succeeded", operation_id, target_id)
        return {
            "ok": True,
            "operationId": operation_id,
            "outcome": "reconciled_succeeded",
            "detail": "Target revision advanced beyond revisionBefore (inspect currentItem to verify expected fields).",
            "currentItem": live,
        }

    def batch_apply(self, previews: list[dict[str, Any]], approval_sha256s: list[str]) -> dict[str, Any]:
        """Pre-validate all hashes + breaker up front, then apply sequentially; halt on indeterminate/TCC error."""
        self._assert_writes_enabled()
        if not previews or len(previews) > MAX_BATCH_ITEMS:
            raise OfctlError(ERR_INVALID_INPUT, f"Batch must contain 1..{MAX_BATCH_ITEMS} items")
        if len(previews) != len(approval_sha256s):
            raise OfctlError(ERR_INVALID_INPUT, "previews and approval_sha256s must have identical length")

        # Pre-validate every approval hash before touching OmniFocus
        for prev, sha in zip(previews, approval_sha256s):
            self._verify_preview_hash(prev, sha)
            validate_preview(prev)
        self._check_breaker_before_call()

        results: list[dict[str, Any]] = []
        halted = False
        halt_reason: str | None = None
        for idx, (prev, sha) in enumerate(zip(previews, approval_sha256s)):
            if halted:
                results.append(
                    {
                        "index": idx,
                        "operationId": prev.get("operationId"),
                        "status": "skipped_prior_indeterminate",
                        "haltReason": halt_reason,
                    }
                )
                continue
            try:
                res = self.apply(prev, sha)
                results.append({"index": idx, **res})
            except OfctlError as exc:
                results.append(
                    {
                        "index": idx,
                        "operationId": prev.get("operationId"),
                        "ok": False,
                        "error": exc.code,
                        "message": exc.message,
                    }
                )
                if exc.code in (ERR_UNKNOWN_OUTCOME, ERR_TCC_DENIED, ERR_CIRCUIT_OPEN):
                    halted = True
                    halt_reason = exc.code

        all_ok = all(r.get("ok") is True for r in results)
        return {
            "ok": all_ok,
            "haltedOnIndeterminate": halted,
            "results": results,
        }
