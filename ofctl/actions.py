"""Action contracts shared by named tools, generic apply and batch apply."""

import re
from datetime import datetime

from .errors import ERR_INVALID_INPUT, OfctlError

TASK_ACTIONS = {
    "create_task": "create_task",
    "update_task": "update_task",
    "set_completion": "complete_task",
    "set_flagged": "update_task",
    "drop_task": "drop_task",
    "delete_task": "delete_task",
}
GETTERS = {f"get_{kind}": kind for kind in ("task", "project", "folder", "tag")}
EXTENDED = {
    "move_task": (("id", "destination"), ("before_id", "after_id")),
    "set_planned_date": (("id", "planned_date"), ()),
    "set_recurrence": (("id", "rule"), ()),
    "add_notification": (("id", "fire_date"), ()),
    "remove_notification": (("id", "fire_date"), ()),
}
for kind in ("project", "tag", "folder"):
    EXTENDED["create_" + kind] = (("name",), ("parent_id",))
    EXTENDED["update_" + kind] = (("id",), ("name", "status") + (("note", "flagged", "sequential") if kind == "project" else ()))
    EXTENDED["move_" + kind] = (("id", "parent_id"), ())
    if kind != "project":
        EXTENDED["delete_" + kind] = (("id",), ())

NAMED = set(TASK_ACTIONS) | set(EXTENDED) | {"delete_project", "drop_project"}
STATUS = {"project": ("active", "on_hold", "completed"), "tag": ("active", "on_hold", "dropped"),
          "folder": ("active", "dropped")}


def action_kind(action):
    return action.split("_")[-1] if action.endswith(("_tag", "_folder", "_project")) else "task"


def preview_name(action):
    if action in EXTENDED:
        return action
    if action.startswith(("drop_", "delete_")):
        return "drop_or_delete"
    return TASK_ACTIONS[action]


def action_fields(action):
    required, optional = EXTENDED[action]
    fields = {key: {"type": "string"} for key in required + optional}
    for key in ("flagged", "sequential"):
        if key in fields:
            fields[key] = {"type": "boolean"}
    for key in ("rule", "planned_date", "parent_id"):
        if key in fields:
            fields[key] = {"type": ["string", "null"]}
    if "status" in fields:
        fields["status"]["enum"] = list(STATUS[action_kind(action)])
    if "destination" in fields:
        fields["destination"]["description"] = "inbox, project:<id> or task:<id>; optional sibling anchor"
    if "rule" in fields:
        fields["rule"]["description"] = "Fixed FREQ=DAILY|WEEKLY|MONTHLY|YEARLY with optional ;INTERVAL=n, or null to clear"
    return fields, list(required)


def check_fields(action, args):
    fields, required = action_fields(action)
    require(isinstance(args, dict) and set(required) <= set(args) <= set(fields), "Unexpected action fields")
    for key, value in args.items():
        spec = fields[key]
        if value is None and isinstance(spec["type"], list):
            continue
        if spec["type"] == "boolean":
            require(type(value) is bool, f"Expected boolean {key}")
        else:
            require(isinstance(value, str) and (key == "note" or value.strip()), f"Invalid {key}")
        if "enum" in spec:
            require(value in spec["enum"], f"Invalid {key}")
    if action.startswith("update_"):
        require(set(args) != {"id"}, "No changes provided")
    require(not ("before_id" in args and "after_id" in args), "Choose one sibling anchor")

TASK_CREATE = {"name", "projectId", "projectName", "parentTaskId", "tagIds", "tagNames",
               "dueDateUtc", "deferDateUtc", "estimatedMinutes", "flagged", "note", "allowDuplicate"}
TASK_UPDATE = {"name", "note", "dueDateUtc", "deferDateUtc", "estimatedMinutes", "flagged",
               "setTagIds", "moveToProjectId"}


def require(condition, message):
    if not condition:
        raise OfctlError(ERR_INVALID_INPUT, message)


def validate_preview(plan, action=None):
    require(isinstance(plan, dict), "Expected a preview object")
    op = plan.get("operation")
    p = plan.get("payload")
    target = plan.get("targetId")
    require(isinstance(op, str) and isinstance(p, dict) and isinstance(plan.get("operationId"), str)
            and plan["operationId"].strip(), "Invalid operation")
    if action:
        require(op == TASK_ACTIONS.get(action, action), "Wrong preview for action")
    if op.startswith("create_"):
        require(target is None and plan.get("revisionBefore") is None, "Invalid create target")
    else:
        require(isinstance(target, str) and target and p.get("id") == target
                and isinstance(plan.get("revisionBefore"), str) and plan["revisionBefore"],
                "Missing revision or mismatched target")
    kind = action_kind(op)
    scope = [f"{kind}:{target}"]
    if op in ("create_task", "update_task"):
        for key in ("projectId", "parentTaskId", "moveToProjectId"):
            if key in p and not (op == "create_task" and p[key] is None):
                require(isinstance(p[key], str) and p[key].strip(), f"Invalid {key}")
        for key in ("tagIds", "setTagIds"):
            if key in p:
                require(isinstance(p[key], list) and all(isinstance(x, str) and x.strip() for x in p[key]),
                        "Invalid tag IDs")
        for key in ("dueDateUtc", "deferDateUtc"):
            if p.get(key) is not None:
                validate_utc(p[key])
        if "name" in p:
            require(isinstance(p["name"], str) and p["name"].strip(), "Invalid name")
        if "flagged" in p:
            require(type(p["flagged"]) is bool, "Expected boolean flagged")
        if p.get("estimatedMinutes") is not None:
            require(type(p["estimatedMinutes"]) is int and p["estimatedMinutes"] >= 0, "Invalid estimate")
        if "note" in p:
            require(isinstance(p["note"], str) or (op == "create_task" and p["note"] is None), "Invalid note")
    if op in EXTENDED:
        require(set(p) == {"op", "action", "id", "args", "snapshot"} and p["op"] == "apply_extended"
                and p["action"] == op and isinstance(p["snapshot"], dict), "Invalid action payload")
        check_fields(op, p["args"])
        args = p["args"]
        if args.get("rule") is not None:
            require(re.fullmatch(r"FREQ=(DAILY|WEEKLY|MONTHLY|YEARLY)(;INTERVAL=[1-9][0-9]{0,2})?",
                                 args["rule"]), "Unsupported recurrence")
        for key in ("planned_date", "fire_date"):
            if args.get(key) is not None:
                validate_utc(args[key])
        require(p["args"].get("id") == target and p["id"] == target, "Wrong action target")
        scope = p["snapshot"].get("scope")
        require(isinstance(scope, list) and scope, "Missing scope")
    elif op == "create_task":
        require(p.get("op") == "apply_create_task" and not (set(p) - TASK_CREATE - {"op"})
                and isinstance(p.get("name"), str) and p["name"].strip()
                and not (p.get("projectId") and p.get("parentTaskId")), "Invalid task creation")
        require(type(p.get("allowDuplicate", False)) is bool and isinstance(p.get("tagIds"), list),
                "Invalid duplicate policy or tags")
        scope = ["destination:" + (p.get("parentTaskId") or p.get("projectId") or "inbox")]
    elif op == "update_task":
        fields = set(p) - {"op", "id"}
        require(p.get("op") == "apply_update_task" and fields and fields <= TASK_UPDATE, "Invalid update")
        if action == "set_flagged":
            require(fields == {"flagged"}, "Flag action requires a flag-only preview")
        if "moveToProjectId" in p:
            scope.append("destination:" + p["moveToProjectId"])
    elif op == "complete_task":
        require(set(p) == {"op", "id", "completed"} and p["op"] == "apply_complete_task"
                and type(p["completed"]) is bool, "Invalid completion")
    elif op in ("drop_task", "delete_task", "drop_project", "delete_project"):
        mode = op.split("_")[0]
        require(p == {"op": "apply_drop_or_delete", "kind": kind, "id": target, "mode": mode},
                "Wrong kind or removal mode")
    else:
        raise OfctlError(ERR_INVALID_INPUT, "Unknown action")
    require(plan.get("affectedScope") == scope, "Unexpected affected scope")


def validate_utc(value):
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError) as exc:
        raise OfctlError(ERR_INVALID_INPUT, "Expected a UTC preview date") from exc
