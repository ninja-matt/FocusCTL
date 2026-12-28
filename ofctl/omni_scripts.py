"""Pure Omni Automation JavaScript builders for OmniFocus 4.

Design invariants for OmniFocus 4.10.3:
- Uses database globals directly: flattenedTasks, flattenedProjects, flattenedTags,
  flattenedFolders, inbox, Perspective, Task, Project, Tag, Folder, moveTasks, deleteObject.
- NEVER references app.defaultDocument or app.defaultDatabase (undefined in OmniFocus 4).
- Always converts Omni array-like collections safely via explicit loops.
- Input payload is passed as a single JSON-encoded string — zero string interpolation
  of user data into JS code.
- Enforces hard cardinality caps (1,000 projects, 5,000 tags, 30,000 DB tasks, 5,000 returned).
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

_PREAMBLE_JS = r"""
function toArr(col) {
  var out = [];
  if (!col) return out;
  col.forEach(function(item) { out.push(item); });
  return out;
}

function iso(d) {
  return d ? d.toISOString() : null;
}

function inactive(t) {
  if (t.completed) return true;
  var status = t.taskStatus;
  return status === Task.Status.Completed || status === Task.Status.Dropped;
}

function taskStatusStr(status) {
  if (status === Task.Status.Available) return "available";
  if (status === Task.Status.Blocked) return "blocked";
  if (status === Task.Status.Completed) return "completed";
  if (status === Task.Status.Dropped) return "dropped";
  if (status === Task.Status.DueSoon) return "due_soon";
  if (status === Task.Status.Next) return "next";
  if (status === Task.Status.Overdue) return "overdue";
  return "unknown";
}

function projectStatusStr(p) {
  var status = p.status;
  if (status === Project.Status.Active) return "active";
  if (status === Project.Status.OnHold) return "on_hold";
  if (status === Project.Status.Done) return "completed";
  if (status === Project.Status.Dropped) return "dropped";
  return "unknown";
}

function tagStatusStr(tg) {
  var status = tg.status;
  if (status === Tag.Status.Active) return "active";
  if (status === Tag.Status.OnHold) return "on_hold";
  if (status === Tag.Status.Dropped) return "dropped";
  return "unknown";
}

function automaticAncestor(t) {
  for (var p=t.parent; p; p=p.parent)
    if (p.completedByChildren || (p.project && p.project.completedByChildren)) return true;
  return false;
}

function serializeTask(t, includeNote) {
  var id = t.id.primaryKey, status = t.taskStatus, rule = t.repetitionRule, estimate = t.estimatedMinutes;
  var tags = toArr(t.tags).map(function(tg) {
    return { id: tg.id.primaryKey, name: tg.name };
  });
  var proj = t.containingProject;
  var parent = t.parent;
  var noteStr = t.note || "";
  var rec = {
    id: id,
    name: t.name,
    status: taskStatusStr(status),
    completed: !!t.completed,
    dropped: status === Task.Status.Dropped,
    inInbox: !!t.inInbox,
    flagged: !!t.flagged,
    effectiveFlagged: !!t.effectiveFlagged,
    dueDate: iso(t.dueDate),
    effectiveDueDate: iso(t.effectiveDueDate),
    deferDate: iso(t.deferDate),
    plannedDate: iso(t.plannedDate),
    recurrence: rule ? rule.ruleString : null,
    notifications: toArr(t.notifications).map(function(n) {
      if (n.kind === Task.Notification.Kind.Absolute) return {absolute:iso(n.absoluteFireDate)};
      if (n.kind === Task.Notification.Kind.DueRelative) return {relativeSeconds:n.relativeFireOffset};
      return {unknown:true};
    }),
    effectiveDeferDate: iso(t.effectiveDeferDate),
    completionDate: iso(t.completionDate),
    dropDate: iso(t.dropDate),
    estimatedMinutes: estimate == null ? null : estimate,
    sequential: !!t.sequential,
    completedByChildren: !!t.completedByChildren,
    hasChildren: !!t.hasChildren,
    isRepeating: rule != null,
    projectId: proj ? proj.id.primaryKey : null,
    projectName: proj ? proj.name : null,
    parentTaskId: parent ? parent.id.primaryKey : null,
    isProjectRoot: !!t.project,
    tags: tags,
    noteLength: noteStr.length,
    deepLink: "omnifocus:///task/" + id,
    modified: iso(t.modified)
  };
  if (includeNote) {
    rec.note = noteStr;
    rec.automaticAncestor = automaticAncestor(t);
  }
  return rec;
}

function serializeProject(p) {
  var folder = p.parentFolder;
  var root = p.task, id = p.id.primaryKey;
  return {
    id: id,
    name: p.name,
    status: projectStatusStr(p),
    sequential: !!p.sequential,
    containsSingletonActions: !!p.containsSingletonActions,
    completedByChildren: !!p.completedByChildren,
    flagged: !!p.flagged,
    dueDate: iso(p.dueDate),
    deferDate: iso(p.deferDate),
    folderId: folder ? folder.id.primaryKey : null,
    folderName: folder ? folder.name : null,
    rootTaskId: root ? root.id.primaryKey : null,
    modified: root ? iso(root.modified) : null,
    childIds: toArr(p.children).map(function(c) { return c.id.primaryKey; }),
    note: p.note || "",
    deepLink: "omnifocus:///project/" + id
  };
}

function serializeTag(tg) {
  var parent = tg.parent;
  var childCount = tg.children.length;
  return {
    id: tg.id.primaryKey,
    name: tg.name,
    status: tagStatusStr(tg),
    parentId: parent ? parent.id.primaryKey : null,
    parentName: parent ? parent.name : null,
    isLeaf: childCount === 0,
    childCount: childCount,
    modified: iso(tg.modified),
    allowsNextAction: !!tg.allowsNextAction
  };
}

function serializeFolder(f) {
  var parent = f.parent;
  return {
    id: f.id.primaryKey,
    name: f.name,
    active: !!f.active,
    status: f.status === Folder.Status.Dropped ? "dropped" : "active",
    modified: iso(f.modified),
    parentId: parent ? parent.id.primaryKey : null,
    parentName: parent ? parent.name : null
  };
}

function checkCardinalityLimits(op, maxProjects, maxTags, maxDbTasks) {
  var write = op.indexOf("apply_") === 0;
  var catalog = write || op === "resolve_create_task" || op === "resolve_refs" || op === "stats";
  var pCount = catalog || op === "projects" ? flattenedProjects.length : 0;
  var tgCount = catalog || op === "tags" ? flattenedTags.length : 0;
  var tCount = write || op === "resolve_create_task" ? flattenedTasks.length : 0;
  if (pCount > maxProjects) {
    return { ok: false, error: "limit_exceeded", message: "Project count " + pCount + " exceeds limit " + maxProjects };
  }
  if (tgCount > maxTags) {
    return { ok: false, error: "limit_exceeded", message: "Tag count " + tgCount + " exceeds limit " + maxTags };
  }
  if (tCount > maxDbTasks) {
    return { ok: false, error: "limit_exceeded", message: "Task count " + tCount + " exceeds limit " + maxDbTasks };
  }
  return null;
}

function resolveUniqueTagByNameOrId(ref) {
  var byId = Tag.byIdentifier(ref);
  if (byId) return { ok: true, tag: byId };
  var matches = [];
  flattenedTags.forEach(function(tg) {
    if (tg.name === ref && tg.status !== Tag.Status.Dropped) matches.push(tg);
  });
  if (matches.length === 0) return { ok: false, error: "not_found", message: "Tag not found: " + ref };
  if (matches.length > 1) {
    return {
      ok: false,
      error: "ambiguous_name",
      message: "Multiple active tags match name: " + ref,
      candidates: matches.map(serializeTag)
    };
  }
  return { ok: true, tag: matches[0] };
}

function resolveUniqueProjectByNameOrId(ref) {
  var byId = Project.byIdentifier(ref);
  if (byId) return { ok: true, project: byId };
  var matches = [];
  flattenedProjects.forEach(function(p) {
    if (p.name === ref && p.status !== Project.Status.Dropped) matches.push(p);
  });
  if (matches.length === 0) return { ok: false, error: "not_found", message: "Project not found: " + ref };
  if (matches.length > 1) {
    return {
      ok: false,
      error: "ambiguous_name",
      message: "Multiple projects match name: " + ref,
      candidates: matches.map(serializeProject)
    };
  }
  return { ok: true, project: matches[0] };
}
"""

_DISPATCH_JS = r"""
(function(payload) {
  try {
    var op = payload.op;
    var limits = payload.limits || { maxProjects: 1000, maxTags: 5000, maxDbTasks: 30000, maxReturned: 5000 };

    if (op === "probe") {
      return JSON.stringify({
        ok: true,
        appName: app.name,
        appVersion: app.userVersion.versionString,
        buildVersion: app.buildVersion.versionString,
        counts: {
          inbox: null,
          projects: null,
          tags: null,
          folders: null,
          tasks: null
        }
      });
    }

    var limitErr = checkCardinalityLimits(op, limits.maxProjects, limits.maxTags, limits.maxDbTasks);
    if (limitErr) return JSON.stringify(limitErr);

    function scanTasks(collection, visit) {
      var scanned = 0;
      collection.forEach(function(t) {
        if (++scanned > limits.maxDbTasks) throw limitExceeded;
        visit(t);
      });
    }
    var limitExceeded = { ok: false, error: "limit_exceeded", message: "Collection exceeds limit" };

    if (op === "verify_delete") {
      var model = {task: Task, project: Project, tag: Tag, folder: Folder}[payload.kind];
      return JSON.stringify({ok: true, kind: payload.kind, id: payload.id,
                             absent: model.byIdentifier(payload.id) == null});
    }
    if (op === "verify_extended") return JSON.stringify(verifyExtended(payload));
    if (op === "inspect_extended" || op === "apply_extended") {
      return JSON.stringify(extendedAction(payload, limits));
    }

    if (op === "stats") {
      var statsNow = Date.now(), nativeOverdue = 0;
      var totalTasks = 0, activeTasks = 0, flaggedTasks = 0, overdueTasks = 0, dueSoonTasks = 0, completedTasks = 0;
      scanTasks(flattenedTasks, function(t) {
        totalTasks++;
        if (t.completed) { completedTasks++; return; }
        var status = t.taskStatus;
        if (status === Task.Status.Completed) { completedTasks++; return; }
        if (status === Task.Status.Dropped) return;
        activeTasks++;
        if (t.effectiveFlagged) flaggedTasks++;
        if (status === Task.Status.Overdue) nativeOverdue++;
        var due = t.effectiveDueDate;
        if (due && due.getTime() < statsNow) overdueTasks++;
        if (status === Task.Status.DueSoon) dueSoonTasks++;
      });
      var projCounts = { total: 0, active: 0, on_hold: 0, completed: 0, dropped: 0 };
      flattenedProjects.forEach(function(p) {
        projCounts.total++;
        var s = projectStatusStr(p);
        if (projCounts[s] !== undefined) projCounts[s]++;
      });
      var customPerspectives = (Perspective.Custom && Perspective.Custom.all) ? toArr(Perspective.Custom.all).length : 0;
      return JSON.stringify({
        ok: true,
        complete: true,
        inbox: inbox.length,
        tasks: { total: totalTasks, active: activeTasks, flagged: flaggedTasks, overdue: overdueTasks, nativeOverdue: nativeOverdue, dueSoon: dueSoonTasks, completed: completedTasks },
        projects: projCounts,
        tags: flattenedTags.length,
        folders: flattenedFolders.length,
        customPerspectives: customPerspectives
      });
    }

    if (op === "inbox") {
      var items = [];
      scanTasks(inbox, function(t) {
        if (!payload.includeCompleted && inactive(t)) return;
        items.push(serializeTask(t, !!payload.includeNotes));
      });
      if (items.length > limits.maxReturned) {
        return JSON.stringify({ ok: false, error: "limit_exceeded", message: "Inbox exceeds maxReturned" });
      }
      return JSON.stringify({ ok: true, complete: true, total: items.length, tasks: items });
    }

    if (op === "flagged") {
      var items = [];
      scanTasks(flattenedTasks, function(t) {
        if (inactive(t)) return;
        if (t.effectiveFlagged) items.push(serializeTask(t, !!payload.includeNotes));
      });
      if (items.length > limits.maxReturned) {
        return JSON.stringify({ ok: false, error: "limit_exceeded", message: "Flagged tasks exceed maxReturned" });
      }
      return JSON.stringify({ ok: true, complete: true, total: items.length, tasks: items });
    }

    if (op === "forecast") {
      var horizonMs = new Date(payload.horizonUtc).getTime();
      var overdue = [], upcoming = [], deferred = [];
      var nowMs = new Date(payload.nowUtc).getTime();
      scanTasks(flattenedTasks, function(t) {
        if (t.completed) return;
        var due = t.effectiveDueDate;
        var dMs = due ? due.getTime() : Infinity;
        var bucket = dMs < nowMs ? overdue : dMs <= horizonMs ? upcoming : null;
        if (!bucket && payload.includeDeferred) {
          var def = t.effectiveDeferDate;
          if (def && def.getTime() <= horizonMs && def.getTime() >= nowMs - 86400000) bucket = deferred;
        }
        if (bucket && !inactive(t)) bucket.push(t);
      });
      var offset = payload.offset || 0, limit = Math.min(payload.limit || limits.maxReturned, limits.maxReturned);
      var total = upcoming.length + overdue.length + deferred.length;
      // At 50 rows even the full record keys, nulls and hashes exceed 32 KB.
      var compact = payload.autoCompact && !payload.includeNotes && Math.min(limit, total - offset) >= 50;
      var cursor = 0;
      function forecastPage(items) {
        var start = cursor;
        cursor += items.length;
        return items.slice(Math.max(0, offset - start), Math.max(0, offset + limit - start))
          .map(function(t) {
            if (!compact) return serializeTask(t, !!payload.includeNotes);
            return {id:t.id.primaryKey, name:t.name, effectiveDueDate:iso(t.effectiveDueDate),
                    effectiveDeferDate:iso(t.effectiveDeferDate)};
          });
      }
      return JSON.stringify({
        ok: true,
        complete: true,
        total: total, offset: offset, limit: limit,
        compact: compact || undefined,
        counts: {upcoming: upcoming.length, overdue: overdue.length, deferred: deferred.length},
        hasMore: offset + limit < total,
        nextOffset: offset + limit < total ? offset + limit : null,
        upcoming: forecastPage(upcoming),
        overdue: forecastPage(overdue),
        deferred: forecastPage(deferred)
      });
    }

    if (op === "projects") {
      var items = [];
      flattenedProjects.forEach(function(p) {
        var st = projectStatusStr(p);
        if (payload.status && payload.status !== "all" && st !== payload.status) return;
        items.push(serializeProject(p));
      });
      return JSON.stringify({ ok: true, complete: true, total: items.length, projects: items });
    }

    if (op === "tags") {
      var items = [];
      flattenedTags.forEach(function(tg) {
        var st = tagStatusStr(tg);
        if (payload.status && payload.status !== "all" && st !== payload.status) return;
        items.push(serializeTag(tg));
      });
      return JSON.stringify({ ok: true, complete: true, total: items.length, tags: items });
    }

    if (op === "folders") {
      if (flattenedFolders.length > limits.maxReturned) throw limitExceeded;
      var items = toArr(flattenedFolders).map(serializeFolder);
      return JSON.stringify({ ok: true, complete: true, total: items.length, folders: items });
    }

    if (op === "perspectives") {
      var builtins = ["Inbox", "Projects", "Tags", "Forecast", "Flagged", "Review"];
      var customs = [];
      if (Perspective.Custom && Perspective.Custom.all) {
        if (Perspective.Custom.all.length + builtins.length > limits.maxReturned) throw limitExceeded;
        toArr(Perspective.Custom.all).forEach(function(p) {
          customs.push({ id: p.identifier, name: p.name });
        });
      }
      return JSON.stringify({ ok: true, complete: true, builtIn: builtins, custom: customs });
    }

    if (op === "search") {
      var q = (payload.query || "").toLowerCase();
      var limit = Math.min(payload.limit || 100, limits.maxReturned);
      var offset = payload.offset || 0;
      var total = 0;
      var page = [];
      scanTasks(flattenedTasks, function(t) {
        var checkNote = q && (t.name || "").toLowerCase().indexOf(q) === -1;
        if (checkNote && !payload.includeNotes) return;
        if (payload.project) {
          var proj = t.containingProject;
          if (!proj || (proj.name !== payload.project && proj.id.primaryKey !== payload.project)) return;
        }
        if (payload.tag && !toArr(t.tags).some(function(tg) {
          return tg.name === payload.tag || tg.id.primaryKey === payload.tag;
        })) return;
        if (!payload.includeCompleted && inactive(t)) return;
        if (payload.flaggedOnly && !t.effectiveFlagged) return;
        if (checkNote && (t.note || "").toLowerCase().indexOf(q) === -1) return;
        if (total >= offset && page.length < limit) {
          page.push(serializeTask(t, !!payload.includeNotes));
        }
        total++;
      });
      return JSON.stringify({
        ok: true,
        complete: true,
        total: total,
        offset: offset,
        limit: limit,
        hasMore: offset + page.length < total,
        nextOffset: offset + page.length < total ? offset + page.length : null,
        tasks: page
      });
    }

    if (op === "show") {
      var kind = payload.kind || "task";
      if (kind === "task") {
        var t = Task.byIdentifier(payload.id);
        if (!t) return JSON.stringify({ ok: false, error: "not_found", message: "Task not found: " + payload.id });
        return JSON.stringify({ ok: true, kind: "task", item: serializeTask(t, true) });
      }
      if (kind === "project") {
        var p = Project.byIdentifier(payload.id);
        if (!p) return JSON.stringify({ ok: false, error: "not_found", message: "Project not found: " + payload.id });
        var childTasks = [];
        scanTasks(p.flattenedTasks || [], function(ct) {
          if (childTasks.length >= limits.maxReturned) throw limitExceeded;
          childTasks.push(serializeTask(ct, false));
        });
        return JSON.stringify({ ok: true, kind: "project", item: serializeProject(p), tasks: childTasks });
      }
      if (kind === "tag") {
        var tg = Tag.byIdentifier(payload.id);
        if (!tg) return JSON.stringify({ ok: false, error: "not_found", message: "Tag not found: " + payload.id });
        return JSON.stringify({ ok: true, kind: "tag", item: serializeTag(tg) });
      }
      if (kind === "folder") {
        var folder = Folder.byIdentifier(payload.id);
        if (!folder) return JSON.stringify({ok:false,error:"not_found",message:"Folder not found"});
        return JSON.stringify({ok:true,kind:"folder",item:serializeFolder(folder)});
      }
      return JSON.stringify({ ok: false, error: "invalid_input", message: "Unknown kind: " + kind });
    }

    if (op === "resolve_create_task" || op === "resolve_refs") {
      var destProj = null;
      if (payload.project) {
        var pr = resolveUniqueProjectByNameOrId(payload.project);
        if (!pr.ok) return JSON.stringify(pr);
        destProj = pr.project;
      }
      var resolvedTags = [];
      var tagRefs = payload.tags || [];
      for (var i = 0; i < tagRefs.length; i++) {
        var tr = resolveUniqueTagByNameOrId(tagRefs[i]);
        if (!tr.ok) return JSON.stringify(tr);
        resolvedTags.push(op === "resolve_refs" ? {id:tr.tag.id.primaryKey} : serializeTag(tr.tag));
      }
      if (op === "resolve_refs") return JSON.stringify({
        ok:true, project:destProj ? {id:destProj.id.primaryKey} : null, tags:resolvedTags
      });
      var dupes = [];
      var parent = payload.parentTaskId ? Task.byIdentifier(payload.parentTaskId) : null;
      if (payload.parentTaskId && !parent) return JSON.stringify({ok:false,error:"not_found",message:"Missing parent"});
      var scopeTasks = toArr(parent ? parent.children : destProj ? destProj.flattenedTasks : inbox);
      scopeTasks.forEach(function(st) {
        if (!st.completed && st.taskStatus !== Task.Status.Dropped && st.name === payload.name) {
          dupes.push(serializeTask(st, false));
        }
      });
      return JSON.stringify({
        ok: true,
        project: destProj ? serializeProject(destProj) : null,
        tags: resolvedTags,
        duplicates: dupes
      });
    }

    if (op === "apply_create_task") {
      var container = inbox.ending;
      if (payload.projectId) {
        var p = Project.byIdentifier(payload.projectId);
        if (!p) return JSON.stringify({ ok: false, error: "not_found", message: "Project vanished before apply" });
        container = p.ending;
      } else if (payload.parentTaskId) {
        var pt = Task.byIdentifier(payload.parentTaskId);
        if (!pt) return JSON.stringify({ ok: false, error: "not_found", message: "Parent task vanished before apply" });
        container = pt.ending;
      }
      var siblings = payload.projectId ? p.flattenedTasks : payload.parentTaskId ? pt.children : inbox;
      if (!payload.allowDuplicate && toArr(siblings).some(function(s) {
        return !s.completed && s.taskStatus !== Task.Status.Dropped && s.name === payload.name;
      })) return JSON.stringify({ok:false,error:"duplicate_name",message:"Duplicate in destination"});
      if (payload.tagIds.some(function(id){return !Tag.byIdentifier(id);}))
        return JSON.stringify({ok:false,error:"not_found",message:"Missing tag"});
      var task = new Task(payload.name, container);
      if (payload.note !== undefined && payload.note !== null) task.note = payload.note;
      if (payload.dueDateUtc) task.dueDate = new Date(payload.dueDateUtc);
      if (payload.deferDateUtc) task.deferDate = new Date(payload.deferDateUtc);
      if (payload.estimatedMinutes !== undefined && payload.estimatedMinutes !== null) task.estimatedMinutes = payload.estimatedMinutes;
      if (payload.flagged !== undefined) task.flagged = !!payload.flagged;
      if (payload.tagIds && payload.tagIds.length) {
        payload.tagIds.forEach(function(tid) {
          var tg = Tag.byIdentifier(tid);
          if (tg) task.addTag(tg);
        });
      }
      var readBack = Task.byIdentifier(task.id.primaryKey);
      return JSON.stringify({ ok: true, item: serializeTask(readBack || task, true) });
    }

    if (op === "apply_update_task") {
      var t = Task.byIdentifier(payload.id);
      if (!t) return JSON.stringify({ ok: false, error: "not_found", message: "Task not found: " + payload.id });
      if (t.project) return JSON.stringify({ok:false,error:"invalid_input",message:"Project root"});
      if (payload.moveToProjectId && (automaticAncestor(t) || t.hasChildren || !Project.byIdentifier(payload.moveToProjectId)))
        return JSON.stringify({ok:false,error:"invalid_input",message:"Invalid move"});
      if (payload.setTagIds && payload.setTagIds.some(function(id){return !Tag.byIdentifier(id);}))
        return JSON.stringify({ok:false,error:"not_found",message:"Missing tag"});
      if (payload.name !== undefined) t.name = payload.name;
      if (payload.note !== undefined) t.note = payload.note;
      if (payload.hasOwnProperty("dueDateUtc")) t.dueDate = payload.dueDateUtc ? new Date(payload.dueDateUtc) : null;
      if (payload.hasOwnProperty("deferDateUtc")) t.deferDate = payload.deferDateUtc ? new Date(payload.deferDateUtc) : null;
      if (payload.hasOwnProperty("estimatedMinutes")) t.estimatedMinutes = payload.estimatedMinutes;
      if (payload.flagged !== undefined) t.flagged = !!payload.flagged;
      if (payload.setTagIds) {
        t.clearTags();
        payload.setTagIds.forEach(function(tid) {
          var tg = Tag.byIdentifier(tid);
          if (tg) t.addTag(tg);
        });
      }
      if (payload.moveToProjectId) {
        var dest = Project.byIdentifier(payload.moveToProjectId);
        if (!dest) return JSON.stringify({ ok: false, error: "not_found", message: "Destination project not found" });
        moveTasks([t], dest.ending);
      }
      var rb = Task.byIdentifier(t.id.primaryKey);
      return JSON.stringify({ ok: true, item: serializeTask(rb || t, true) });
    }

    if (op === "apply_complete_task") {
      var t = Task.byIdentifier(payload.id);
      if (!t) return JSON.stringify({ ok: false, error: "not_found", message: "Task not found: " + payload.id });
      if (t.project || t.hasChildren || automaticAncestor(t))
        return JSON.stringify({ok:false,error:"invalid_input",message:"Group, root or automatic ancestor"});
      if (payload.completed) {
        t.markComplete();
      } else {
        t.markIncomplete();
      }
      var rb = Task.byIdentifier(t.id.primaryKey);
      return JSON.stringify({ ok: true, item: serializeTask(rb || t, true) });
    }

    if (op === "apply_drop_or_delete") {
      var kind = payload.kind || "task";
      var obj = kind === "project" ? Project.byIdentifier(payload.id) : Task.byIdentifier(payload.id);
      if (!obj) return JSON.stringify({ ok: false, error: "not_found", message: "Target not found: " + payload.id });
      if ((kind === "task" && (obj.project || automaticAncestor(obj))) || obj.hasChildren || (kind === "project" && obj.flattenedTasks.length))
        return JSON.stringify({ok:false,error:"invalid_input",message:"Nonempty target"});
      if (payload.mode === "drop") {
        if (kind === "project") {
          obj.status = Project.Status.Dropped;
          return JSON.stringify({ ok: true, mode: "drop", item: serializeProject(obj) });
        } else {
          obj.drop(true);
          return JSON.stringify({ ok: true, mode: "drop", item: serializeTask(obj, true) });
        }
      } else if (payload.mode === "delete") {
        deleteObject(obj);
        return JSON.stringify({ ok: true, mode: "delete", deletedId: payload.id, kind: kind });
      }
      return JSON.stringify({ ok: false, error: "invalid_input", message: "mode must be drop or delete" });
    }

    return JSON.stringify({ ok: false, error: "invalid_input", message: "Unknown op: " + op });
  } catch (e) {
    if (e === limitExceeded && limitExceeded) return JSON.stringify(limitExceeded);
    return JSON.stringify({ ok: false, error: "internal_error", message: String(e && e.message ? e.message : e) });
  }
})
"""


@cache
def _extended_js() -> str:
    return Path(__file__).with_name("extended.js").read_text(encoding="utf-8")


def build_omni_automation_script(payload: dict[str, Any]) -> str:
    """Wrap payload safely into an Omni Automation script with zero string interpolation."""
    serialized_payload = json.dumps(payload, ensure_ascii=True)
    extra = ""
    if payload.get("op") in ("inspect_extended", "apply_extended", "verify_extended"):
        extra = _extended_js()
    return f"{_PREAMBLE_JS}\n{extra}\n({_DISPATCH_JS})({serialized_payload});"


def build_jxa_transport_script(omni_js: str) -> str:
    """Build JXA wrapper that calls Application('OmniFocus').evaluateJavascript(script)."""
    js_literal = json.dumps(omni_js, ensure_ascii=True)
    return (
        "function run() {\n"
        "  var app = Application('OmniFocus');\n"
        "  var result = app.evaluateJavascript(" + js_literal + ");\n"
        "  return typeof result === 'string' ? result : JSON.stringify(result);\n"
        "}\n"
    )
