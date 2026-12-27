"""CLI entrypoint for ofctl (supports standalone CLI + `ofctl mcp` stdio server)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from . import __version__
from .actions import EXTENDED, GETTERS, NAMED, preview_name
from .config import MAX_IO_BYTES, load_config
from .engine import OfctlEngine
from .errors import ERR_INVALID_INPUT, ERR_LIMIT_EXCEEDED, EXIT_ERROR, EXIT_OK, OfctlError
from .journal import JournalStore
from .mcp_server import McpStdioServer
from .transport import OsascriptTransport


def _emit(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _read_bounded_stdin_json() -> Any:
    raw = sys.stdin.read(MAX_IO_BYTES + 1)
    if len(raw.encode("utf-8")) > MAX_IO_BYTES:
        raise OfctlError(ERR_LIMIT_EXCEEDED, f"stdin payload exceeds {MAX_IO_BYTES} byte limit")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OfctlError(ERR_INVALID_INPUT, f"Invalid JSON on stdin: {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ofctl", description="FocusCTL — OmniFocus 4 CLI and stdio MCP server")
    p.add_argument("--version", action="version", version=f"ofctl {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Check OmniFocus Automation canary, killswitch, circuit breaker, and journal")
    sub.add_parser("capabilities", help="Report protocol version, limits, and hard gates")
    sub.add_parser("stats", help="Show OmniFocus item counts")
    sub.add_parser("breaker-reset", help="Manually reset the circuit breaker")
    sub.add_parser("mcp", help="Run JSON-RPC 2.0 MCP server over stdio")

    p_inbox = sub.add_parser("inbox", help="List Inbox tasks")
    p_inbox.add_argument("--include-completed", action="store_true")
    p_inbox.add_argument("--include-notes", action="store_true")

    p_flagged = sub.add_parser("flagged", help="List Flagged tasks")
    p_flagged.add_argument("--include-notes", action="store_true")

    p_fc = sub.add_parser("forecast", help="List overdue, upcoming, and deferred tasks")
    p_fc.add_argument("--days", type=int, default=7)
    p_fc.add_argument("--limit", type=int, default=5000)
    p_fc.add_argument("--offset", type=int, default=0)
    p_fc.add_argument("--no-deferred", action="store_true")
    p_fc.add_argument("--include-notes", action="store_true")

    p_proj = sub.add_parser("projects", help="List projects")
    p_proj.add_argument("--status", default="active", choices=["active", "on_hold", "completed", "dropped", "all"])

    p_tags = sub.add_parser("tags", help="List tags")
    p_tags.add_argument("--status", default="active", choices=["active", "on_hold", "dropped", "all"])

    sub.add_parser("folders", help="List folders")
    sub.add_parser("perspectives", help="List built-in and custom perspectives")

    p_search = sub.add_parser("search", help="Search tasks")
    p_search.add_argument("query", nargs="?", default="")
    p_search.add_argument("--project")
    p_search.add_argument("--tag")
    p_search.add_argument("--flagged", action="store_true")
    p_search.add_argument("--include-completed", action="store_true")
    p_search.add_argument("--include-notes", action="store_true")
    p_search.add_argument("--limit", type=int, default=100)
    p_search.add_argument("--offset", type=int, default=0)

    p_show = sub.add_parser("show", help="Show one task, project, or tag by exact ID")
    p_show.add_argument("id")
    p_show.add_argument("--kind", default="task", choices=["task", "project", "tag", "folder"])
    for name in GETTERS:
        sub.add_parser(name.replace("_", "-"), help="Read by exact ID").add_argument("id")
    for name in sorted(EXTENDED):
        sub.add_parser("preview-" + name.replace("_", "-"), help="Preview JSON arguments on stdin")
    for name in sorted(NAMED):
        action = sub.add_parser(name.replace("_", "-"), help=f"Apply approved {preview_name(name)} preview on stdin")
        action.add_argument("--approval-sha256", required=True)

    p_pc = sub.add_parser("preview-create", help="Preview creating a task (read-only)")
    p_pc.add_argument("--name", required=True)
    p_pc.add_argument("--project")
    p_pc.add_argument("--parent-task-id")
    p_pc.add_argument("--tag", action="append", dest="tags")
    p_pc.add_argument("--due-date")
    p_pc.add_argument("--defer-date")
    p_pc.add_argument("--estimated-minutes", type=int)
    p_pc.add_argument("--flagged", action="store_true")
    p_pc.add_argument("--note")
    p_pc.add_argument("--allow-duplicate", action="store_true")
    p_pc.add_argument("--operation-id")

    p_pu = sub.add_parser("preview-update", help="Preview updating a task (read-only)")
    p_pu.add_argument("task_id")
    p_pu.add_argument("--name")
    p_pu.add_argument("--note")
    p_pu.add_argument("--due-date", default=...)
    p_pu.add_argument("--clear-due-date", action="store_true")
    p_pu.add_argument("--defer-date", default=...)
    p_pu.add_argument("--clear-defer-date", action="store_true")
    p_pu.add_argument("--estimated-minutes", type=int, default=...)
    p_pu.add_argument("--clear-estimated-minutes", action="store_true")
    p_pu.add_argument("--flagged", choices=["true", "false"])
    p_pu.add_argument("--set-tag", action="append", dest="set_tags")
    p_pu.add_argument("--move-to-project")
    p_pu.add_argument("--operation-id")

    p_pcomp = sub.add_parser("preview-complete", help="Preview marking a task complete or incomplete (read-only)")
    p_pcomp.add_argument("task_id")
    p_pcomp.add_argument("--incomplete", action="store_true")
    p_pcomp.add_argument("--operation-id")

    p_pdel = sub.add_parser("preview-drop-or-delete", help="Preview dropping or deleting a task/project (read-only)")
    p_pdel.add_argument("id")
    p_pdel.add_argument("--mode", required=True, choices=["drop", "delete"])
    p_pdel.add_argument("--kind", default="task", choices=["task", "project"])
    p_pdel.add_argument("--operation-id")

    p_apply = sub.add_parser("apply", help="Apply a preview JSON from stdin with --approval-sha256")
    p_apply.add_argument("--approval-sha256", required=True)

    sub.add_parser(
        "batch-apply",
        help="Apply a batch JSON from stdin ({previews: [...], approval_sha256s: [...]})",
    )

    p_rec = sub.add_parser("reconcile", help="Reconcile an unknown/pending operation_id")
    p_rec.add_argument("--operation-id", required=True)
    p_rec.add_argument("--with-preview", action="store_true", help="Read original preview from stdin")
    p_rec.add_argument("--observed-id", help="Observed candidate for a create operation")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cfg = load_config()
    journal = JournalStore(cfg.journal_path, cfg.audit_log_path)
    transport = OsascriptTransport(cfg.osascript_path, cfg.app_path)
    engine = OfctlEngine(cfg, transport, journal)

    if args.command == "mcp":
        return McpStdioServer(engine).serve()

    try:
        if args.command == "doctor":
            out = engine.doctor()
            _emit(out)
            return EXIT_OK if out.get("ok") else EXIT_ERROR
        action = args.command.replace("-", "_")
        if action in GETTERS:
            _emit(engine.show(args.id, GETTERS[action]))
        elif action in NAMED:
            envelope = _read_bounded_stdin_json()
            if not isinstance(envelope, dict):
                raise OfctlError(ERR_INVALID_INPUT, "Expected preview JSON")
            _emit(engine.apply(envelope.get("preview", envelope), args.approval_sha256, action=action))
        elif action.startswith("preview_") and action[8:] in EXTENDED:
            _emit(engine.preview_extended(action[8:], _read_bounded_stdin_json()))
        elif args.command == "capabilities":
            _emit(engine.capabilities())
        elif args.command == "stats":
            _emit(engine.stats())
        elif args.command == "breaker-reset":
            _emit(engine.breaker_reset())
        elif args.command == "inbox":
            _emit(engine.inbox(include_completed=args.include_completed, include_notes=args.include_notes))
        elif args.command == "flagged":
            _emit(engine.flagged(include_notes=args.include_notes))
        elif args.command == "forecast":
            _emit(engine.forecast(days=args.days, include_deferred=not args.no_deferred,
                                  include_notes=args.include_notes, limit=args.limit, offset=args.offset))
        elif args.command == "projects":
            _emit(engine.projects(status=args.status))
        elif args.command == "tags":
            _emit(engine.tags(status=args.status))
        elif args.command == "folders":
            _emit(engine.folders())
        elif args.command == "perspectives":
            _emit(engine.perspectives())
        elif args.command == "search":
            _emit(
                engine.search(
                    query=args.query,
                    project=args.project,
                    tag=args.tag,
                    flagged_only=args.flagged,
                    include_completed=args.include_completed,
                    include_notes=args.include_notes,
                    limit=args.limit,
                    offset=args.offset,
                )
            )
        elif args.command == "show":
            _emit(engine.show(item_id=args.id, kind=args.kind))
        elif args.command == "preview-create":
            _emit(
                engine.preview_create_task(
                    name=args.name,
                    project=args.project,
                    parent_task_id=args.parent_task_id,
                    tags=args.tags,
                    due_date=args.due_date,
                    defer_date=args.defer_date,
                    estimated_minutes=args.estimated_minutes,
                    flagged=args.flagged,
                    note=args.note,
                    allow_duplicate=args.allow_duplicate,
                    operation_id=args.operation_id,
                )
            )
        elif args.command == "preview-update":
            due_val: Any = None if args.clear_due_date else args.due_date
            defer_val: Any = None if args.clear_defer_date else args.defer_date
            est_val: Any = None if args.clear_estimated_minutes else args.estimated_minutes
            flagged_val: bool | None = None
            if args.flagged == "true":
                flagged_val = True
            elif args.flagged == "false":
                flagged_val = False
            _emit(
                engine.preview_update_task(
                    task_id=args.task_id,
                    name=args.name,
                    note=args.note,
                    due_date=due_val,
                    defer_date=defer_val,
                    estimated_minutes=est_val,
                    flagged=flagged_val,
                    set_tags=args.set_tags,
                    move_to_project=args.move_to_project,
                    operation_id=args.operation_id,
                )
            )
        elif args.command == "preview-complete":
            _emit(
                engine.preview_complete_task(
                    task_id=args.task_id,
                    completed=not args.incomplete,
                    operation_id=args.operation_id,
                )
            )
        elif args.command == "preview-drop-or-delete":
            _emit(
                engine.preview_drop_or_delete(
                    item_id=args.id,
                    mode=args.mode,
                    kind=args.kind,
                    operation_id=args.operation_id,
                )
            )
        elif args.command == "apply":
            preview_envelope = _read_bounded_stdin_json()
            if not isinstance(preview_envelope, dict):
                raise OfctlError(ERR_INVALID_INPUT, "stdin must contain a JSON preview object")
            preview = preview_envelope.get("preview", preview_envelope)
            _emit(engine.apply(preview=preview, approval_sha256=args.approval_sha256))
        elif args.command == "batch-apply":
            payload = _read_bounded_stdin_json()
            if not isinstance(payload, dict) or "previews" not in payload or "approval_sha256s" not in payload:
                raise OfctlError(ERR_INVALID_INPUT, "stdin must contain {previews: [...], approval_sha256s: [...]}")
            out = engine.batch_apply(previews=payload["previews"], approval_sha256s=payload["approval_sha256s"])
            _emit(out)
            return EXIT_OK if out.get("ok") else EXIT_ERROR
        elif args.command == "reconcile":
            preview = _read_bounded_stdin_json() if args.with_preview else None
            _emit(engine.reconcile(args.operation_id, preview, args.observed_id))
        return EXIT_OK
    except OfctlError as exc:
        _emit(exc.to_dict())
        return exc.exit_code
    except Exception as exc:
        _emit({"ok": False, "error": "internal_error", "message": str(exc)})
        return EXIT_ERROR
