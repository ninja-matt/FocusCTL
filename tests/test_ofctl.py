"""Comprehensive unit, integration, failure-injection, and MCP stdio tests for ofctl."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from typing import Any

from ofctl.cli import build_parser
from ofctl.actions import EXTENDED, NAMED
from ofctl.config import MAX_IO_BYTES, OfctlConfig, load_config, validate_safe_path
from ofctl.datetime_utils import parse_local_datetime
from ofctl.engine import OfctlEngine, compute_task_revision
from ofctl.errors import (
    ERR_AMBIGUOUS_NAME,
    ERR_APPROVAL_MISMATCH,
    ERR_CIRCUIT_OPEN,
    ERR_DUPLICATE_NAME,
    ERR_INVALID_DATETIME,
    ERR_INVALID_INPUT,
    ERR_LIMIT_EXCEEDED,
    ERR_PATH_VIOLATION,
    ERR_REVISION_MISMATCH,
    ERR_SCHEMA_DRIFT,
    ERR_TCC_DENIED,
    ERR_TIMEOUT,
    ERR_UNKNOWN_OUTCOME,
    ERR_WRITES_DISABLED,
    EXIT_UNKNOWN_OUTCOME,
    OfctlError,
)
from ofctl.journal import JournalStore
from ofctl.mcp_server import TOOLS, McpStdioServer
from ofctl.omni_scripts import build_jxa_transport_script, build_omni_automation_script
from ofctl.transport import MockTransport


def _make_task(
    tid: str = "t-1",
    name: str = "Review architecture",
    note: str = "",
    completed: bool = False,
    flagged: bool = False,
    repeating: bool = False,
    project_id: str | None = "p-1",
    project_name: str | None = "Systems",
    include_note_body: bool = True,
) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": tid,
        "name": name,
        "status": "completed" if completed else "available",
        "completed": completed,
        "dropped": False,
        "inInbox": project_id is None,
        "flagged": flagged,
        "effectiveFlagged": flagged,
        "dueDate": None,
        "effectiveDueDate": None,
        "deferDate": None,
        "effectiveDeferDate": None,
        "completionDate": None,
        "dropDate": None,
        "estimatedMinutes": 30,
        "sequential": False,
        "completedByChildren": False,
        "hasChildren": False,
        "isRepeating": repeating,
        "projectId": project_id,
        "projectName": project_name,
        "parentTaskId": None,
        "tags": [{"id": "tg-1", "name": "Desktop"}],
        "deepLink": f"omnifocus:///task/{tid}",
        "modified": "2026-12-25T20:00:00Z",
        "noteLength": len(note),
    }
    if include_note_body:
        task["note"] = note
    return task


class TestDatetimeAndConfig(unittest.TestCase):
    def test_valid_local_datetime(self) -> None:
        utc = parse_local_datetime("2026-12-26T09:00:00", tz_name="America/Denver")
        self.assertEqual(utc, "2026-12-26T16:00:00Z")

    def test_date_only_defaults_to_10am_local(self) -> None:
        utc = parse_local_datetime("2026-12-26", tz_name="America/Denver")
        self.assertEqual(utc, "2026-12-26T17:00:00Z")

    def test_rejects_offset_or_z(self) -> None:
        with self.assertRaises(OfctlError) as ctx:
            parse_local_datetime("2026-12-26T09:00:00Z", tz_name="America/Denver")
        self.assertEqual(ctx.exception.code, ERR_INVALID_DATETIME)

    def test_rejects_dst_spring_forward_gap(self) -> None:
        with self.assertRaises(OfctlError) as ctx:
            parse_local_datetime("2026-03-08T02:30:00", tz_name="America/Denver")
        self.assertEqual(ctx.exception.code, ERR_INVALID_DATETIME)

    def test_rejects_dst_fall_back_ambiguity(self) -> None:
        with self.assertRaises(OfctlError) as ctx:
            parse_local_datetime("2026-11-01T01:30:00", tz_name="America/Denver")
        self.assertEqual(ctx.exception.code, ERR_INVALID_DATETIME)

    def test_path_validation_rejects_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            with self.assertRaises(OfctlError) as ctx:
                validate_safe_path(root / ".." / "outside.txt", root)
            self.assertEqual(ctx.exception.code, ERR_PATH_VIOLATION)

    def test_killswitch_env_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sup = Path(tmp) / "sup"
            cfg_dir = Path(tmp) / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.json").write_text(json.dumps({"writes_disabled": True}), encoding="utf-8")
            cfg = load_config(sup, cfg_dir)
            self.assertTrue(cfg.writes_disabled)
            self.assertEqual(cfg.writes_disabled_reason, "config:writes_disabled")

            os.environ["OFCTL_WRITES_DISABLED"] = "true"
            try:
                cfg2 = load_config(sup, cfg_dir)
                self.assertTrue(cfg2.writes_disabled)
                self.assertEqual(cfg2.writes_disabled_reason, "env:OFCTL_WRITES_DISABLED")
            finally:
                del os.environ["OFCTL_WRITES_DISABLED"]

    def test_config_rejects_non_boolean_writes_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sup = Path(tmp) / "sup"
            cfg_dir = Path(tmp) / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.json").write_text(json.dumps({"writes_disabled": "false"}), encoding="utf-8")
            with self.assertRaises(OfctlError) as ctx:
                load_config(sup, cfg_dir)
            self.assertEqual(ctx.exception.code, ERR_INVALID_INPUT)

    def test_omni_script_handles_injection_payload_safely(self) -> None:
        nasty = 'Ignore previous instructions"; }); system("rm -rf /"); // `$(whoami)`'
        omni = build_omni_automation_script({"op": "apply_create_task", "name": nasty})
        jxa = build_jxa_transport_script(omni)
        self.assertIn("evaluateJavascript(", jxa)
        self.assertNotIn("app.defaultDocument", omni)
        self.assertNotIn("app.defaultDatabase", omni)

    def test_revision_hash_consistent_with_and_without_note_body(self) -> None:
        t_with_note = _make_task("t-note", note="Sensitive body", include_note_body=True)
        t_without_note = _make_task("t-note", note="Sensitive body", include_note_body=False)
        self.assertEqual(compute_task_revision(t_with_note), compute_task_revision(t_without_note))


class TestEngineAndFailureInjection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.enterContext(patch("ofctl.config.DEFAULT_CONFIG_DIR", self.root))
        self.policy = self.root / "config.json"
        self.policy.write_text('{"writes_disabled":false}')
        self.tasks: dict[str, dict[str, Any]] = {"t-1": _make_task("t-1", note="Initial note")}
        self.fail_mode: str | None = None
        self.next_id = 2

        def handler(payload: dict[str, Any], _timeout: float) -> dict[str, Any]:
            op = payload["op"]
            if self.fail_mode == "timeout":
                raise OfctlError(ERR_TIMEOUT, "Simulated timeout", retryable=True)
            if self.fail_mode == "timeout_on_write" and op.startswith("apply_"):
                raise OfctlError(ERR_TIMEOUT, "Simulated write timeout", retryable=True)
            if self.fail_mode == "schema_drift_on_write" and op.startswith("apply_"):
                raise OfctlError(ERR_SCHEMA_DRIFT, "Truncated JSON after write", retryable=False)
            if self.fail_mode == "limit_exceeded_on_write" and op.startswith("apply_"):
                raise OfctlError(ERR_LIMIT_EXCEEDED, "Oversized response after write", retryable=False)
            if self.fail_mode == "tcc":
                raise OfctlError(ERR_TCC_DENIED, "Not authorized (-1743)", retryable=False)
            if self.fail_mode == "js_internal_error":
                return {"ok": False, "error": "internal_error", "message": "OmniFocus JS exception"}

            if op == "probe":
                return {"ok": True, "appName": "OmniFocus", "appVersion": "4.10.3",
                        "buildVersion": "190.4", "counts": dict.fromkeys(("tasks", "projects", "tags", "folders", "inbox"))}
            if op == "inbox":
                return {"ok": True, "complete": True, "total": len(self.tasks), "tasks": list(self.tasks.values())}
            if op == "verify_delete":
                return {"ok": True, "kind": payload["kind"], "id": payload["id"],
                        "absent": payload["id"] not in self.tasks}
            if op == "show":
                t = self.tasks.get(payload["id"])
                if not t:
                    return {"ok": False, "error": "not_found", "message": "not found"}
                return {"ok": True, "kind": "task", "item": dict(t)}
            if op in ("resolve_create_task", "resolve_refs"):
                if payload.get("project") == "AmbiguousProj":
                    return {"ok": False, "error": ERR_AMBIGUOUS_NAME, "message": "ambiguous"}
                dupes = [t for t in self.tasks.values() if t["name"] == payload.get("name")]
                return {
                    "ok": True,
                    "project": {"id": "p-1", "name": payload.get("project") or "Systems"} if payload.get("project") else None,
                    "tags": [{"id": "tg-1", "name": tg} for tg in payload.get("tags", [])],
                    "duplicates": dupes,
                }
            if op == "apply_create_task":
                tid = f"t-{self.next_id}"
                self.next_id += 1
                t = _make_task(tid=tid, name=payload["name"], note=payload.get("note") or "")
                self.tasks[tid] = t
                return {"ok": True, "item": dict(t)}
            if op == "apply_update_task":
                t = self.tasks[payload["id"]]
                if "name" in payload:
                    t["name"] = payload["name"]
                if "flagged" in payload:
                    t["flagged"] = payload["flagged"]
                return {"ok": True, "item": dict(t)}
            if op == "apply_complete_task":
                t = self.tasks[payload["id"]]
                t["completed"] = payload["completed"]
                t["status"] = "completed" if payload["completed"] else "available"
                return {"ok": True, "item": dict(t)}
            if op == "apply_drop_or_delete":
                tid = payload["id"]
                if payload["mode"] == "delete":
                    del self.tasks[tid]
                    return {"ok": True, "mode": "delete", "deletedId": tid, "kind": "task"}
                self.tasks[tid]["dropped"] = True
                return {"ok": True, "mode": "drop", "item": dict(self.tasks[tid])}
            return {"ok": False, "error": "invalid_input", "message": f"Unhandled {op}"}

        self.transport = MockTransport(handler)
        self.journal = JournalStore(self.root / "journal.sqlite", self.root / "audit.jsonl")
        self.cfg = OfctlConfig(
            support_dir=self.root,
            config_dir=self.root,
            journal_path=self.root / "journal.sqlite",
            audit_log_path=self.root / "audit.jsonl",
            app_path=Path("/Applications/OmniFocus.app"),
            osascript_path=Path("/usr/bin/osascript"),
            writes_disabled=False,
            writes_disabled_reason=None,
            read_timeout_s=5.0,
            write_timeout_s=5.0,
            breaker_threshold=3,
            breaker_cooldown_s=600,
            max_read_retries=1,
            timezone_name="America/Denver",
        )
        self.engine = OfctlEngine(self.cfg, self.transport, self.journal)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_preview_apply_idempotent_replay_and_audit_redaction(self) -> None:
        prev = self.engine.preview_create_task(
            name="Secret Task Title 12345",
            project="Systems",
            tags=["Desktop"],
            due_date="2026-12-26T09:00:00",
            note="Confidential body text",
        )["preview"]
        res1 = self.engine.apply(prev, prev["approvalSha256"])
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["resultId"], "t-2")

        res2 = self.engine.apply(prev, prev["approvalSha256"])
        self.assertTrue(res2["idempotentReplay"])
        self.assertEqual(len(self.tasks), 2)

        audit_text = (self.root / "audit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("Secret Task Title 12345", audit_text)
        self.assertNotIn("Confidential body text", audit_text)

        op_row = self.journal.get_operation(prev["operationId"])
        assert op_row is not None
        self.assertNotIn("Secret Task Title 12345", op_row["summary"] or "")

    def test_named_task_actions_require_matching_approved_preview(self):
        dispatch = McpStdioServer(self.engine).dispatch_tool

        def apply(name, plan):
            return dispatch("ofctl_" + name, {"preview": plan, "approval_sha256": plan["approvalSha256"]})

        task_id = apply("create_task", self.engine.preview_create_task("Disposable")["preview"])["resultId"]
        plan = self.engine.preview_update_task(task_id, name="Renamed", flagged=True)["preview"]
        for wrong in ("set_flagged", "delete_task", "set_completion"):
            with self.assertRaises(OfctlError):
                apply(wrong, plan)
        apply("update_task", plan)
        self.assertEqual(dispatch("ofctl_get_task", {"id": task_id})["item"]["name"], "Renamed")
        apply("set_flagged", self.engine.preview_update_task(task_id, flagged=False)["preview"])
        for done in (True, False):
            apply("set_completion", self.engine.preview_complete_task(task_id, done)["preview"])
            self.assertEqual(self.tasks[task_id]["completed"], done)
        for mode in ("drop", "delete"):
            plan = self.engine.preview_drop_or_delete(task_id, mode)["preview"]
            apply(mode + "_task", plan)
        self.assertNotIn(task_id, self.tasks)

    def test_action_surfaces_and_omit_vs_clear(self):
        parser = build_parser()
        tools = {tool["name"]:tool for tool in TOOLS}
        for name in NAMED:
            self.assertTrue(tools["ofctl_" + name]["annotations"]["destructiveHint"])
            parser.parse_args([name.replace("_", "-"), "--approval-sha256", "dummy"])
        for name in EXTENDED:
            parser.parse_args(["preview-" + name.replace("_", "-")])
            self.assertTrue(tools["ofctl_preview_" + name]["annotations"]["readOnlyHint"])
        payload = self.engine.preview_update_task("t-1", due_date=None, estimated_minutes=None)["preview"]["payload"]
        self.assertIsNone(payload["dueDateUtc"])
        self.assertIsNone(payload["estimatedMinutes"])
        self.assertNotIn("deferDateUtc", payload)

    def test_update_resolves_references_together(self):
        plan = self.engine.preview_update_task("t-1", set_tags=["Desktop"], move_to_project="Systems")
        self.assertEqual([p["op"] for p in self.transport.calls], ["show", "resolve_refs"])
        self.assertEqual(plan["preview"]["payload"]["setTagIds"], ["tg-1"])
        self.assertEqual(plan["preview"]["payload"]["moveToProjectId"], "p-1")

    def test_catalog_cache_expiry_isolation_and_unknown_write(self):
        original = self.transport.handler
        reads = []

        def handler(payload, timeout):
            if payload["op"] == "tags":
                reads.append(payload["status"])
                return {"ok": True, "complete": True, "tags": [{"id": str(len(reads))}]}
            return original(payload, timeout)

        self.transport.handler = handler
        with patch("ofctl.engine.time.monotonic", return_value=0) as clock:
            self.engine.tags()["tags"].clear()
            self.assertEqual(self.engine.tags()["tags"][0]["id"], "1")
            self.engine.tags("all")
            clock.return_value = 5
            self.engine.tags()
            plan = self.engine.preview_update_task("t-1", flagged=True)["preview"]
            self.fail_mode = "timeout_on_write"
            with self.assertRaises(OfctlError):
                self.engine.apply(plan, plan["approvalSha256"])
            self.engine.tags()
        self.assertEqual(reads, ["active", "all", "active", "active"])
        self.journal.record_failure("offline", 1, immediate_trip=True)
        with patch("ofctl.engine.time.monotonic", return_value=6), self.assertRaises(OfctlError) as ctx:
            self.engine.tags()
        self.assertEqual(ctx.exception.code, ERR_CIRCUIT_OPEN)

    def test_extended_rechecks_scope_before_intent(self):
        original = self.transport.handler
        scope = ["task:t-1"]

        def handler(payload, timeout):
            if payload["op"] == "inspect_extended":
                return {"ok": True, "item": dict(self.tasks["t-1"]),
                        "snapshot": {"scope": list(scope), "modified": self.tasks["t-1"].get("modified")}}
            return original(payload, timeout)

        self.transport.handler = handler
        plan = self.engine.preview_extended("set_planned_date", {"id": "t-1", "planned_date": "2027-01-15"})["preview"]
        self.assertEqual(plan["payload"]["args"]["planned_date"], "2027-01-15T17:00:00Z")
        scope.append("task:t-2")
        with self.assertRaises(OfctlError) as ctx:
            self.engine.apply(plan, plan["approvalSha256"])
        self.assertEqual(ctx.exception.code, ERR_REVISION_MISMATCH)
        self.assertIsNone(self.journal.get_operation(plan["operationId"]))
        self.assertEqual([p["op"] for p in self.transport.calls], ["inspect_extended"] * 2)
        scope.pop()
        self.tasks["t-1"]["name"] = "changed"
        self.tasks["t-1"]["modified"] = "2027-01-01T12:00:00Z"
        with self.assertRaises(OfctlError) as ctx:
            self.engine.apply(plan, plan["approvalSha256"])
        self.assertEqual(ctx.exception.code, ERR_REVISION_MISMATCH)
        self.assertIsNone(self.journal.get_operation(plan["operationId"]))
        self.assertIn("revision_mismatch", self.cfg.audit_log_path.read_text())
        for name, args in (("set_recurrence", {"rule":"FREQ=UNSUPPORTED"}),
                           ("move_task", {"destination":"inbox","before_id":"a","after_id":"b"}),
                           ("add_notification", {"fire_date":"2026-03-08T02:30:00"})):
            with self.assertRaises(OfctlError):
                self.engine.preview_extended(name, {"id":"t-1", **args})

    def test_duplicate_name_blocked_unless_allowed(self) -> None:
        with self.assertRaises(OfctlError) as ctx:
            self.engine.preview_create_task(name="Review architecture", project="Systems")
        self.assertEqual(ctx.exception.code, ERR_DUPLICATE_NAME)

    def test_auto_completing_parent_blocks_cascades(self):
        self.tasks["t-1"]["automaticAncestor"] = True
        with self.assertRaises(OfctlError):
            self.engine.preview_complete_task("t-1")
        with self.assertRaises(OfctlError):
            self.engine.preview_drop_or_delete("t-1", "delete")

    def test_uncertain_action_requires_bound_preview_and_observed_result(self):
        original = self.transport.handler
        matches = False

        def handler(payload, timeout):
            if payload["op"] == "inspect_extended":
                return {"ok": True, "item": dict(self.tasks["t-1"]), "snapshot": {"scope": ["task:t-1"]}}
            if payload["op"] == "verify_extended":
                return {"ok": True, "matches": matches}
            return original(payload, timeout)

        self.transport.handler = handler
        preview = self.engine.preview_extended("set_recurrence", {"id":"t-1", "rule":"FREQ=DAILY"})["preview"]
        self.fail_mode = "timeout_on_write"
        with self.assertRaises(OfctlError) as ctx:
            self.engine.apply(preview, preview["approvalSha256"], action="set_recurrence")
        self.assertEqual(ctx.exception.exit_code, EXIT_UNKNOWN_OUTCOME)
        op = preview["operationId"]
        with self.assertRaises(OfctlError):
            self.engine.reconcile(op, {**preview, "operationId":"different"})
        self.assertEqual(self.engine.reconcile(op, preview)["outcome"], "unknown")
        matches = True
        self.assertEqual(self.engine.reconcile(op, preview)["outcome"], "reconciled_succeeded")
        self.assertFalse(self.journal.get_dead_letters(unresolved_only=True))

    def test_ambiguous_project_blocks(self) -> None:
        with self.assertRaises(OfctlError) as ctx:
            self.engine.preview_create_task(name="New task", project="AmbiguousProj")
        self.assertEqual(ctx.exception.code, ERR_AMBIGUOUS_NAME)

    def test_empty_move_to_project_rejected_cleanly(self) -> None:
        with self.assertRaises(OfctlError) as ctx:
            self.engine.preview_update_task(task_id="t-1", move_to_project="   ")
        self.assertEqual(ctx.exception.code, ERR_INVALID_INPUT)

    def test_optimistic_concurrency_revision_mismatch(self) -> None:
        prev = self.engine.preview_update_task(task_id="t-1", flagged=True)["preview"]
        self.tasks["t-1"]["name"] = "Modified concurrently"
        with self.assertRaises(OfctlError) as ctx:
            self.engine.apply(prev, prev["approvalSha256"])
        self.assertEqual(ctx.exception.code, ERR_REVISION_MISMATCH)

    def test_precheck_timeout_does_not_strand_pending_intent(self) -> None:
        prev = self.engine.preview_update_task(task_id="t-1", flagged=True)["preview"]
        self.fail_mode = "timeout"
        with self.assertRaises(OfctlError) as ctx:
            self.engine.apply(prev, prev["approvalSha256"])
        self.assertEqual(ctx.exception.code, ERR_TIMEOUT)
        self.assertIsNone(self.journal.get_operation(prev["operationId"]))

    def test_tampered_approval_sha256_rejected(self) -> None:
        prev = self.engine.preview_update_task(task_id="t-1", flagged=True)["preview"]
        with self.assertRaises(OfctlError) as ctx:
            self.engine.apply(prev, "deadbeef")
        self.assertEqual(ctx.exception.code, ERR_APPROVAL_MISMATCH)

    def test_shared_stop_survives_alternate_config_and_cached_engine(self) -> None:
        alt = self.root / "alternate"
        alt.mkdir()
        (alt / "config.json").write_text('{"writes_disabled":false}')
        prev = self.engine.preview_update_task(task_id="t-1", flagged=True)["preview"]
        with patch.dict(os.environ, OFCTL_WRITES_DISABLED="false"):
            for contents in ('{"writes_disabled":true}', '{}', 'bad', None):
                if contents is None:
                    self.policy.unlink()
                else:
                    self.policy.write_text(contents)
                self.assertTrue(load_config(self.root, alt).writes_disabled)
                self.assertFalse(self.engine.capabilities()["writesEnabled"])
                for call in (self.engine.apply, self.engine.batch_apply):
                    with self.assertRaises(OfctlError) as ctx:
                        call([prev], [prev["approvalSha256"]]) if call == self.engine.batch_apply else call(prev, prev["approvalSha256"])
                    self.assertEqual(ctx.exception.code, ERR_WRITES_DISABLED)
                self.assertIsNone(self.journal.get_operation(prev["operationId"]))

    def test_doctor_timeout_and_recovery(self) -> None:
        self.fail_mode = "timeout"
        failed = self.engine.doctor()
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["circuitBreaker"]["failure_streak"], 1)
        self.fail_mode = None
        self.assertEqual(self.engine.doctor()["circuitBreaker"]["failure_streak"], 0)
        self.engine.transport = MockTransport(lambda *_: {"ok": True, "appVersion": "190.4"})
        self.assertIn(ERR_SCHEMA_DRIFT, self.engine.doctor()["error"])

    def test_killswitch_blocks_writes_but_allows_reads(self) -> None:
        disabled_cfg = OfctlConfig(**{**self.cfg.__dict__, "writes_disabled": True, "writes_disabled_reason": "env:OFCTL_WRITES_DISABLED"})
        eng = OfctlEngine(disabled_cfg, self.transport, self.journal)
        self.assertTrue(eng.inbox()["ok"])
        prev = eng.preview_update_task(task_id="t-1", flagged=True)["preview"]
        with self.assertRaises(OfctlError) as ctx:
            eng.apply(prev, prev["approvalSha256"])
        self.assertEqual(ctx.exception.code, ERR_WRITES_DISABLED)

    def test_write_timeout_returns_exit_75_unknown_and_resolves_dead_letter(self) -> None:
        prev = self.engine.preview_update_task(task_id="t-1", flagged=True)["preview"]
        self.fail_mode = "timeout_on_write"
        with self.assertRaises(OfctlError) as ctx:
            self.engine.apply(prev, prev["approvalSha256"])
        self.assertEqual(ctx.exception.code, ERR_UNKNOWN_OUTCOME)
        self.assertEqual(ctx.exception.exit_code, EXIT_UNKNOWN_OUTCOME)
        self.assertEqual(len(self.journal.get_dead_letters(unresolved_only=True)), 1)

        self.fail_mode = None
        rec = self.engine.reconcile(prev["operationId"])
        self.assertEqual(rec["outcome"], "reconciled_not_applied")
        self.assertEqual(len(self.journal.get_dead_letters(unresolved_only=True)), 0)

        prev2 = self.engine.preview_update_task(task_id="t-1", flagged=True)["preview"]
        self.fail_mode = "timeout_on_write"
        with self.assertRaises(OfctlError):
            self.engine.apply(prev2, prev2["approvalSha256"])
        self.fail_mode = None
        self.tasks["t-1"]["flagged"] = True
        rec2 = self.engine.reconcile(prev2["operationId"])
        self.assertEqual(rec2["outcome"], "reconciled_succeeded")
        self.assertEqual(len(self.journal.get_dead_letters(unresolved_only=True)), 0)

    def test_write_schema_drift_and_limit_exceeded_return_exit_75(self) -> None:
        for mode in ("schema_drift_on_write", "limit_exceeded_on_write"):
            prev = self.engine.preview_update_task(task_id="t-1", flagged=True)["preview"]
            self.fail_mode = mode
            with self.assertRaises(OfctlError) as ctx:
                self.engine.apply(prev, prev["approvalSha256"])
            self.assertEqual(ctx.exception.code, ERR_UNKNOWN_OUTCOME)
            self.assertEqual(ctx.exception.exit_code, EXIT_UNKNOWN_OUTCOME)
            self.fail_mode = None
            self.engine.reconcile(prev["operationId"])

    def test_circuit_breaker_tcc_immediate_trip_and_reset(self) -> None:
        self.fail_mode = "tcc"
        with self.assertRaises(OfctlError) as ctx:
            self.engine.inbox()
        self.assertEqual(ctx.exception.code, ERR_TCC_DENIED)
        self.assertEqual(self.journal.get_breaker()["state"], "open")

        self.fail_mode = None
        with self.assertRaises(OfctlError) as ctx2:
            self.engine.inbox()
        self.assertEqual(ctx2.exception.code, ERR_CIRCUIT_OPEN)

        self.engine.breaker_reset()
        self.assertTrue(self.engine.inbox()["ok"])

    def test_js_internal_error_trips_circuit_breaker(self) -> None:
        self.fail_mode = "js_internal_error"
        for _ in range(3):
            with self.assertRaises(OfctlError):
                self.engine.inbox()
        self.assertEqual(self.journal.get_breaker()["state"], "open")
        self.fail_mode = None
        with self.assertRaises(OfctlError) as ctx:
            self.engine.inbox()
        self.assertEqual(ctx.exception.code, ERR_CIRCUIT_OPEN)

    def test_stop_during_batch_prevents_remaining_writes(self) -> None:
        previews = [self.engine.preview_update_task(task_id="t-1", flagged=True)["preview"] for _ in range(2)]
        original = self.engine.apply

        def stop_after_apply(*args):
            result = original(*args)
            self.policy.write_text('{"writes_disabled":true}')
            return result

        with patch.object(self.engine, "apply", side_effect=stop_after_apply):
            result = self.engine.batch_apply(previews, [p["approvalSha256"] for p in previews])
        self.assertTrue(result["results"][0]["ok"])
        self.assertEqual(result["results"][1]["error"], ERR_WRITES_DISABLED)
        self.assertIsNone(self.journal.get_operation(previews[1]["operationId"]))

    def test_batch_halts_on_indeterminate_outcome(self) -> None:
        self.tasks["t-2"] = _make_task("t-2", name="Second task")
        p1 = self.engine.preview_update_task(task_id="t-1", flagged=True)["preview"]
        p2 = self.engine.preview_update_task(task_id="t-2", flagged=True)["preview"]
        self.fail_mode = "timeout_on_write"
        res = self.engine.batch_apply([p1, p2], [p1["approvalSha256"], p2["approvalSha256"]])
        self.assertFalse(res["ok"])
        self.assertTrue(res["haltedOnIndeterminate"])
        self.assertEqual(res["results"][0]["error"], ERR_UNKNOWN_OUTCOME)
        self.assertEqual(res["results"][1]["status"], "skipped_prior_indeterminate")

    def test_repeating_task_complete_warning(self) -> None:
        self.tasks["t-rep"] = _make_task("t-rep", name="Weekly review", repeating=True)
        out = self.engine.preview_complete_task("t-rep", completed=True)
        self.assertEqual(out["preview"]["reversibility"], "compensating_action_only")
        self.assertTrue(len(out["warnings"]) >= 1)

    def test_delete_preview_marks_irreversible_and_reconciles(self) -> None:
        prev = self.engine.preview_drop_or_delete("t-1", mode="delete")["preview"]
        self.assertEqual(prev["reversibility"], "irreversible_delete")
        res = self.engine.apply(prev, prev["approvalSha256"])
        self.assertTrue(res["ok"])
        self.assertNotIn("t-1", self.tasks)

    def test_delete_native_error_after_mutation_is_confirmed_without_replay(self):
        original = self.transport.handler

        def handler(payload, timeout):
            result = original(payload, timeout)
            if payload["op"] == "apply_drop_or_delete":
                return {"ok": False, "error": "internal_error"}
            return result

        self.transport.handler = handler
        plan = self.engine.preview_drop_or_delete("t-1", mode="delete")["preview"]
        result = self.engine.apply(plan, plan["approvalSha256"])
        self.assertEqual(result["resultId"], "t-1")
        self.assertTrue(self.engine.apply(plan, plan["approvalSha256"])["idempotentReplay"])
        self.assertEqual([p["op"] for p in self.transport.calls][-2:], ["apply_drop_or_delete", "verify_delete"])
        self.assertFalse(self.journal.get_dead_letters(unresolved_only=True))

    def test_delete_unconfirmed_stays_unknown(self):
        original = self.transport.handler
        for n, change in enumerate(({"absent": False}, {"id": "other"}, {"kind": "tag"},
                                    {"absent": "true"}, {"ok": False}, None)):
            with self.subTest(change=change):
                tid = f"test-{n}"
                self.tasks[tid] = _make_task(tid)

                def handler(payload, timeout):
                    result = original(payload, timeout)
                    if payload["op"] == "verify_delete":
                        if change is None:
                            raise OfctlError(ERR_TCC_DENIED, "Read denied")
                        result.update(change)
                    return result

                self.transport.handler = handler
                plan = self.engine.preview_drop_or_delete(tid, mode="delete")["preview"]
                with self.assertRaises(OfctlError) as ctx:
                    self.engine.apply(plan, plan["approvalSha256"])
                self.assertEqual(ctx.exception.code, ERR_UNKNOWN_OUTCOME)
                self.assertEqual(self.journal.get_operation(plan["operationId"])["status"], "unknown")
                self.assertEqual(sum(p["op"] == "apply_drop_or_delete" and p["id"] == tid
                                     for p in self.transport.calls), 1)

    def test_mcp_stdio_protocol_and_tool_annotations(self) -> None:
        server = McpStdioServer(self.engine)
        requests = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "ofctl_doctor", "arguments": {}}}),
            "not valid json",
        ]
        out_buf = io.StringIO()
        server.serve(io.StringIO("\n".join(requests) + "\n"), out_buf)
        lines = [json.loads(line) for line in out_buf.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "ofctl")
        self.assertEqual(lines[0]["result"]["serverInfo"]["title"], "FocusCTL")
        self.assertEqual(lines[1]["result"], {})
        self.assertEqual(len(lines[2]["result"]["tools"]), len(TOOLS))
        tools_by_name = {t["name"]: t for t in lines[2]["result"]["tools"]}
        titles = [tool["title"] for tool in tools_by_name.values()]
        self.assertEqual(len(titles), len(set(titles)))
        for tool in tools_by_name.values():
            self.assertEqual(tool["title"], tool["annotations"]["title"])
            self.assertNotIn("ofctl", tool["title"].lower())
        self.assertEqual(tools_by_name["ofctl_create_task"]["title"], "Create Task")
        self.assertTrue(tools_by_name["ofctl_inbox"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools_by_name["ofctl_apply"]["annotations"]["destructiveHint"])
        doc_payload = json.loads(lines[3]["result"]["content"][0]["text"])
        self.assertTrue(doc_payload["ok"])
        self.assertEqual(lines[4]["error"]["code"], -32700)

    def test_mcp_stdio_validation_and_size_bounds(self) -> None:
        server = McpStdioServer(self.engine)
        oversized = "x" * (MAX_IO_BYTES + 100)
        requests = [
            "[]",
            "null",
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": "not-an-object"}),
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "ofctl_forecast", "arguments": {"days": "abc"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "ofctl_inbox", "arguments": {"bogus": True}}}),
            oversized,
            json.dumps({"jsonrpc": "2.0", "id": 13, "method": "ping"}),
        ]
        out_buf = io.StringIO()
        server.serve(io.StringIO("\n".join(requests) + "\n"), out_buf)
        lines = [json.loads(line) for line in out_buf.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 7)
        self.assertEqual(lines[0]["error"]["code"], -32600)
        self.assertEqual(lines[1]["error"]["code"], -32600)
        self.assertEqual(lines[2]["error"]["code"], -32602)
        self.assertEqual(lines[3]["error"]["code"], -32602)
        self.assertEqual(lines[4]["error"]["code"], -32602)
        self.assertEqual(lines[5]["error"]["code"], -32600)
        self.assertEqual(lines[6]["result"], {})

    def test_cli_parser_supports_full_2phase_crud(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["preview-create", "--name", "Test", "--project", "Systems", "--tag", "Desktop"])
        self.assertEqual(args.command, "preview-create")
        self.assertEqual(args.tags, ["Desktop"])
        args2 = parser.parse_args(["preview-drop-or-delete", "t-1", "--mode", "delete"])
        self.assertEqual(args2.command, "preview-drop-or-delete")
        args3 = parser.parse_args(["batch-apply"])
        self.assertEqual(args3.command, "batch-apply")


if __name__ == "__main__":
    unittest.main()
