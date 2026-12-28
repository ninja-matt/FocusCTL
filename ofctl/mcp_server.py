"""Zero-PyPI stdlib MCP JSON-RPC 2.0 stdio server for MacRemote integration."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from . import MCP_PROTOCOL_VERSION, __version__
from .actions import EXTENDED, GETTERS, NAMED, action_fields, preview_name
from .config import MAX_IO_BYTES
from .engine import OfctlEngine
from .errors import ERR_INVALID_INPUT, ERR_LIMIT_EXCEEDED, OfctlError


def _bridge_page(out: dict[str, Any], buckets: tuple[str, ...], compact: bool = False) -> dict[str, Any]:
    # Budget the escaped JSON inside MCP text, leaving room for the remote envelope.
    remaining = 40_000
    sent = 0
    for key in buckets:
        page = []
        for task in out[key]:
            if compact:
                task = {k: task[k] for k in ("id", "name", "effectiveDueDate", "effectiveDeferDate")}
            size = len(json.dumps(json.dumps(task, ensure_ascii=False), ensure_ascii=False).encode()) + 2
            if size > remaining:
                if not sent:
                    raise OfctlError(ERR_LIMIT_EXCEEDED, "Task exceeds bridge budget; use CLI or omit notes")
                remaining = 0
                break
            remaining -= size
            page.append(task)
            sent += 1
        out[key] = page
    if compact:
        out["compact"] = True
    end = out["offset"] + sent
    out["hasMore"] = end < out["total"]
    out["nextOffset"] = end if out["hasMore"] else None
    return out


def _tool_def(
    name: str,
    title: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
    read_only: bool = True,
    destructive: bool = False,
    idempotent: bool = True,
) -> dict[str, Any]:
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required or [],
            "additionalProperties": False,
        },
        "annotations": {
            "title": title,
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "idempotentHint": idempotent,
            "openWorldHint": False,
        },
    }


TOOLS: list[dict[str, Any]] = [
    _tool_def(
        "ofctl_doctor",
        "Check OmniFocus",
        "Report FocusCTL installation, OmniFocus Automation canary readiness, killswitch, circuit breaker, and latency metrics. Read-only.",
        {},
    ),
    _tool_def(
        "ofctl_capabilities",
        "Get OmniFocus Capabilities",
        "Report FocusCTL protocol version, transport, hard gates, killswitch status, and cardinality limits. Read-only.",
        {},
    ),
    _tool_def(
        "ofctl_stats",
        "Get OmniFocus Counts",
        "Return live counts for inbox, active/flagged/overdue/due-soon/completed tasks, projects by status, tags, folders, and custom perspectives. Read-only.",
        {},
    ),
    _tool_def(
        "ofctl_inbox",
        "List OmniFocus Inbox",
        "Return tasks currently in the OmniFocus Inbox with revisionHash and omnifocus:/// deep links. Read-only.",
        {
            "include_completed": {"type": "boolean", "default": False},
            "include_notes": {"type": "boolean", "default": False},
        },
    ),
    _tool_def(
        "ofctl_flagged",
        "List Flagged Tasks",
        "Return active flagged tasks with revisionHash and deep links. Read-only.",
        {"include_notes": {"type": "boolean", "default": False}},
    ),
    _tool_def(
        "ofctl_forecast",
        "Show OmniFocus Forecast",
        "Forecast upcoming, overdue, then deferred tasks. Follow nextOffset. Set limit for full records. Read-only.",
        {
            "days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 7},
            "limit": {"type": "integer", "minimum": 1, "maximum": 5000},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "include_deferred": {"type": "boolean", "default": True},
            "include_notes": {"type": "boolean", "default": False},
        },
    ),
    _tool_def(
        "ofctl_projects",
        "List Projects",
        "Return OmniFocus projects filtered by status (active, on_hold, completed, dropped, all). Read-only.",
        {
            "status": {
                "type": "string",
                "enum": ["active", "on_hold", "completed", "dropped", "all"],
                "default": "active",
            }
        },
    ),
    _tool_def(
        "ofctl_tags",
        "List Tags",
        "Return OmniFocus tags with parent hierarchy, leaf indicator, and status. Read-only.",
        {
            "status": {
                "type": "string",
                "enum": ["active", "on_hold", "dropped", "all"],
                "default": "active",
            }
        },
    ),
    _tool_def(
        "ofctl_folders",
        "List OmniFocus Folders",
        "Return OmniFocus folders with parent hierarchy. Read-only.",
        {},
    ),
    _tool_def(
        "ofctl_perspectives",
        "List Perspectives",
        "Return built-in and custom OmniFocus perspectives. Read-only.",
        {},
    ),
    _tool_def(
        "ofctl_search",
        "Search Tasks",
        "Search tasks by text, project, tag, flagged status, and completion status with explicit pagination. Read-only.",
        {
            "query": {"type": "string", "default": ""},
            "project": {"type": "string"},
            "tag": {"type": "string"},
            "flagged_only": {"type": "boolean", "default": False},
            "include_completed": {"type": "boolean", "default": False},
            "include_notes": {"type": "boolean", "default": False},
            "limit": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 100},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        },
    ),
    _tool_def(
        "ofctl_show",
        "Show OmniFocus Item",
        "Return full snapshot of one task, project, or tag by exact id.primaryKey, including revisionHash and note. Read-only.",
        {
            "id": {"type": "string"},
            "kind": {"type": "string", "enum": ["task", "project", "tag", "folder"], "default": "task"},
        },
        required=["id"],
    ),
    _tool_def(
        "ofctl_preview_create_task",
        "Preview Create Task",
        "Validate inputs, resolve unique project/tags, check duplicates, and return a deterministic preview plan with approvalSha256. Writes nothing.",
        {
            "name": {"type": "string"},
            "project": {"type": "string"},
            "parent_task_id": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "due_date": {"type": ["string", "null"]},
            "defer_date": {"type": ["string", "null"]},
            "estimated_minutes": {"type": ["integer", "null"], "minimum": 0},
            "flagged": {"type": "boolean", "default": False},
            "note": {"type": ["string", "null"]},
            "allow_duplicate": {"type": "boolean", "default": False},
            "operation_id": {"type": "string"},
        },
        required=["name"],
    ),
    _tool_def(
        "ofctl_preview_update_task",
        "Preview Update Task",
        "Validate updates against live task snapshot and return preview plan with revisionBefore and approvalSha256. Writes nothing.",
        {
            "task_id": {"type": "string"},
            "name": {"type": "string"},
            "note": {"type": "string"},
            "due_date": {"type": ["string", "null"]},
            "defer_date": {"type": ["string", "null"]},
            "estimated_minutes": {"type": ["integer", "null"], "minimum": 0},
            "flagged": {"type": "boolean"},
            "set_tags": {"type": "array", "items": {"type": "string"}},
            "move_to_project": {"type": "string"},
            "operation_id": {"type": "string"},
        },
        required=["task_id"],
    ),
    _tool_def(
        "ofctl_preview_complete_task",
        "Preview Task Completion",
        "Plan marking a task complete or incomplete; warns if repeating. Writes nothing.",
        {
            "task_id": {"type": "string"},
            "completed": {"type": "boolean", "default": True},
            "operation_id": {"type": "string"},
        },
        required=["task_id"],
    ),
    _tool_def(
        "ofctl_preview_drop_or_delete",
        "Preview Drop or Delete",
        "Plan dropping or permanently deleting a task or project. Returns affectedScope, reversibility, revisionBefore, and approvalSha256. Writes nothing.",
        {
            "id": {"type": "string"},
            "mode": {"type": "string", "enum": ["drop", "delete"]},
            "kind": {"type": "string", "enum": ["task", "project"], "default": "task"},
            "operation_id": {"type": "string"},
        },
        required=["id", "mode"],
    ),
    _tool_def(
        "ofctl_apply",
        "Apply Previewed Change",
        "Execute a previously previewed mutation after verifying approval_sha256, killswitch, operation_id idempotency, and live revisionBefore. Never auto-retries on unknown outcome.",
        {
            "preview": {"type": "object"},
            "approval_sha256": {"type": "string"},
        },
        required=["preview", "approval_sha256"],
        read_only=False,
        destructive=True,
        idempotent=False,
    ),
    _tool_def(
        "ofctl_batch_apply",
        "Apply Previewed Batch",
        "Apply up to 50 previewed mutations sequentially; halts on first unknown outcome and marks remaining items skipped_prior_indeterminate.",
        {
            "previews": {"type": "array", "items": {"type": "object"}},
            "approval_sha256s": {"type": "array", "items": {"type": "string"}},
        },
        required=["previews", "approval_sha256s"],
        read_only=False,
        destructive=True,
        idempotent=False,
    ),
    _tool_def(
        "ofctl_reconcile",
        "Reconcile Uncertain Operation",
        "Read-only check against OmniFocus to resolve an unknown/pending operation_id in the local journal without re-executing mutations.",
        {"operation_id": {"type": "string"}, "preview": {"type": "object"}, "observed_id": {"type": "string"}},
        required=["operation_id"],
    ),
    _tool_def(
        "ofctl_breaker_reset",
        "Reset Circuit Breaker",
        "Manually reset the OmniFocus circuit breaker to closed state after resolving an outage or TCC grant.",
        {},
        read_only=False,
        destructive=False,
        idempotent=True,
    ),
]

def _action_title(name: str) -> str:
    if name == "set_flagged":
        return "Set Task Flag"
    if name == "set_completion":
        return "Set Task Completion"
    return name.replace("_", " ").title().replace(" Folder", " OmniFocus Folder")


for name, kind in GETTERS.items():
    TOOLS.append(_tool_def("ofctl_" + name, _action_title(name),
                           f"Read one {kind} by exact ID.", {"id": {"type": "string"}}, ["id"]))
for name in sorted(EXTENDED):
    properties, required = action_fields(name)
    TOOLS.append(_tool_def("ofctl_preview_" + name, "Preview " + _action_title(name),
                           f"Preview {name} by ID. Local dates use configured timezone. No writes.",
                           properties, required))
for name in sorted(NAMED):
    instruction = " Use a flag-only update." if name == "set_flagged" else ""
    TOOLS.append(_tool_def(
        "ofctl_" + name, _action_title(name),
        f"Execute only an approved ofctl_preview_{preview_name(name)} for {name}.{instruction} "
        "Requires exact preview and approval hash. Never retry uncertain writes.",
        {"preview": {"type": "object"}, "approval_sha256": {"type": "string"}},
        ["preview", "approval_sha256"], read_only=False, destructive=True, idempotent=False,
    ))

TOOLS_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOLS}


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _validate_tool_args(name: str, args: dict[str, Any]) -> None:
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise OfctlError(ERR_INVALID_INPUT, f"Unknown tool: {name}")

    schema = tool["inputSchema"]
    props: dict[str, Any] = schema.get("properties", {})
    required: list[str] = schema.get("required", [])

    # Enforce additionalProperties: False
    unknown = sorted(set(args.keys()) - set(props.keys()))
    if unknown:
        raise ValueError(f"Unknown argument(s) for {name}: {', '.join(unknown)}")

    # Enforce required fields
    for req_key in required:
        if req_key not in args:
            raise KeyError(req_key)

    # Enforce field types, enums, and numeric bounds
    for key, val in args.items():
        spec = props[key]
        expected_type = spec.get("type")
        if expected_type is not None:
            allowed_types = expected_type if isinstance(expected_type, list) else [expected_type]
            if not any(_matches_json_type(val, t) for t in allowed_types):
                raise TypeError(f"Argument {key!r} must be {expected_type}, got {type(val).__name__}")
        if "enum" in spec and val not in spec["enum"]:
            raise ValueError(f"Argument {key!r} must be one of {spec['enum']}")
        if isinstance(val, int) and not isinstance(val, bool):
            if "minimum" in spec and val < spec["minimum"]:
                raise ValueError(f"Argument {key!r} must be >= {spec['minimum']}")
            if "maximum" in spec and val > spec["maximum"]:
                raise ValueError(f"Argument {key!r} must be <= {spec['maximum']}")
        if isinstance(val, list) and "items" in spec:
            item_type = spec["items"].get("type")
            if item_type:
                for idx, item in enumerate(val):
                    if not _matches_json_type(item, item_type):
                        raise TypeError(f"Argument {key}[{idx}] must be {item_type}, got {type(item).__name__}")


class McpStdioServer:
    """Minimal, spec-compliant MCP JSON-RPC 2.0 server over stdin/stdout."""

    def __init__(self, engine: OfctlEngine) -> None:
        self.engine = engine

    def dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        _validate_tool_args(name, args)
        e = self.engine
        action = name.removeprefix("ofctl_")
        if action in GETTERS:
            return e.show(args["id"], GETTERS[action])
        if action in NAMED:
            return e.apply(args["preview"], args["approval_sha256"], action=action)
        if action.startswith("preview_") and action[8:] in EXTENDED:
            return e.preview_extended(action[8:], args)
        if name == "ofctl_doctor":
            return e.doctor()
        if name == "ofctl_capabilities":
            return e.capabilities()
        if name == "ofctl_stats":
            return e.stats()
        if name == "ofctl_inbox":
            return e.inbox(
                include_completed=bool(args.get("include_completed", False)),
                include_notes=bool(args.get("include_notes", False)),
            )
        if name == "ofctl_flagged":
            return e.flagged(include_notes=bool(args.get("include_notes", False)))
        if name == "ofctl_forecast":
            compact = "limit" not in args and not args.get("include_notes")
            result = e.forecast(
                auto_compact=compact,
                days=int(args.get("days", 7)),
                limit=min(args.get("limit", 250 if compact else 100), 250),
                offset=args.get("offset", 0),
                include_deferred=bool(args.get("include_deferred", True)),
                include_notes=bool(args.get("include_notes", False)),
            )
            return _bridge_page(result, ("upcoming", "overdue", "deferred"),
                                compact and len(json.dumps(result).encode()) > 32000)
        if name == "ofctl_projects":
            return e.projects(status=str(args.get("status", "active")))
        if name == "ofctl_tags":
            return e.tags(status=str(args.get("status", "active")))
        if name == "ofctl_folders":
            return e.folders()
        if name == "ofctl_perspectives":
            return e.perspectives()
        if name == "ofctl_search":
            result = e.search(
                query=str(args.get("query", "")),
                project=args.get("project"),
                tag=args.get("tag"),
                flagged_only=bool(args.get("flagged_only", False)),
                include_completed=bool(args.get("include_completed", False)),
                include_notes=bool(args.get("include_notes", False)),
                limit=min(args.get("limit", 100), 100),
                offset=int(args.get("offset", 0)),
            )
            return _bridge_page(result, ("tasks",))
        if name == "ofctl_show":
            return e.show(item_id=str(args["id"]), kind=str(args.get("kind", "task")))
        if name == "ofctl_preview_create_task":
            return e.preview_create_task(
                name=str(args["name"]),
                project=args.get("project"),
                parent_task_id=args.get("parent_task_id"),
                tags=args.get("tags"),
                due_date=args.get("due_date"),
                defer_date=args.get("defer_date"),
                estimated_minutes=args.get("estimated_minutes"),
                flagged=bool(args.get("flagged", False)),
                note=args.get("note"),
                allow_duplicate=bool(args.get("allow_duplicate", False)),
                operation_id=args.get("operation_id"),
            )
        if name == "ofctl_preview_update_task":
            return e.preview_update_task(
                task_id=str(args["task_id"]),
                name=args.get("name"),
                note=args.get("note"),
                due_date=args["due_date"] if "due_date" in args else ...,  # type: ignore[arg-type]
                defer_date=args["defer_date"] if "defer_date" in args else ...,  # type: ignore[arg-type]
                estimated_minutes=args["estimated_minutes"] if "estimated_minutes" in args else ...,  # type: ignore[arg-type]
                flagged=args.get("flagged"),
                set_tags=args.get("set_tags"),
                move_to_project=args.get("move_to_project"),
                operation_id=args.get("operation_id"),
            )
        if name == "ofctl_preview_complete_task":
            return e.preview_complete_task(
                task_id=str(args["task_id"]),
                completed=bool(args.get("completed", True)),
                operation_id=args.get("operation_id"),
            )
        if name == "ofctl_preview_drop_or_delete":
            return e.preview_drop_or_delete(
                item_id=str(args["id"]),
                mode=str(args["mode"]),
                kind=str(args.get("kind", "task")),
                operation_id=args.get("operation_id"),
            )
        if name == "ofctl_apply":
            return e.apply(preview=args["preview"], approval_sha256=str(args["approval_sha256"]))
        if name == "ofctl_batch_apply":
            return e.batch_apply(previews=args["previews"], approval_sha256s=args["approval_sha256s"])
        if name == "ofctl_reconcile":
            return e.reconcile(str(args["operation_id"]), args.get("preview"), args.get("observed_id"))
        if name == "ofctl_breaker_reset":
            return e.breaker_reset()

        raise OfctlError(ERR_INVALID_INPUT, f"Unknown tool: {name}")

    def handle_request(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return self._error_response(None, -32600, "Invalid Request: expected JSON object")

        # JSON-RPC 2.0 notifications omit "id" and must not receive a response
        if "id" not in req:
            return None

        req_id = req.get("id")
        method = req.get("method")
        if not isinstance(method, str):
            return self._error_response(req_id, -32600, "Invalid Request: method must be a string")

        raw_params = req.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            return self._error_response(req_id, -32602, "Invalid params: expected object")

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "ofctl", "title": "FocusCTL", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return self._error_response(req_id, -32602, "Invalid params: tool name must be a non-empty string")
            tool_args = params.get("arguments")
            if tool_args is None:
                tool_args = {}
            if not isinstance(tool_args, dict):
                return self._error_response(req_id, -32602, "Invalid params: arguments must be an object")
            try:
                out = self.dispatch_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                        "isError": not bool(out.get("ok", True)),
                    },
                }
            except OfctlError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(exc.to_dict(), ensure_ascii=False)}],
                        "isError": True,
                    },
                }
            except (KeyError, TypeError, ValueError) as exc:
                return self._error_response(req_id, -32602, f"Invalid params: {exc}")

        return self._error_response(req_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def serve(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
        while True:
            raw_line = stdin.readline(MAX_IO_BYTES + 1)
            if not raw_line:
                break
            if len(raw_line) > MAX_IO_BYTES and not raw_line.endswith("\n"):
                # Drain remainder of oversized line
                while True:
                    chunk = stdin.readline(MAX_IO_BYTES)
                    if not chunk or chunk.endswith("\n"):
                        break
                resp = self._error_response(None, -32600, f"Request exceeds {MAX_IO_BYTES} byte limit")
                stdout.write(json.dumps(resp) + "\n")
                stdout.flush()
                continue
            if len(raw_line.encode("utf-8")) > MAX_IO_BYTES:
                resp = self._error_response(None, -32600, f"Request exceeds {MAX_IO_BYTES} byte limit")
                stdout.write(json.dumps(resp) + "\n")
                stdout.flush()
                continue

            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                resp = self._error_response(None, -32700, f"Parse error: {exc}")
                stdout.write(json.dumps(resp) + "\n")
                stdout.flush()
                continue
            resp = self.handle_request(req)
            if resp is not None:
                stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                stdout.flush()
        return 0
