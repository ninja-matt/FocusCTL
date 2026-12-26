// Inspection and execution resolve the same IDs inside OmniFocus. Never retain native objects between calls.
function extendedAction(payload, limits) {
  const action = payload.action, a = payload.args;
  const kind = action.endsWith("_project") ? "project" : action.endsWith("_tag") ? "tag" :
    action.endsWith("_folder") ? "folder" : "task";
  const model = {project:Project, tag:Tag, folder:Folder, task:Task}[kind];
  const serialize = {project:serializeProject, tag:serializeTag, folder:serializeFolder, task:serializeTask}[kind];
  const item = a.id ? model.byIdentifier(a.id) : null;
  const key = o => o ? o.id.primaryKey : null;
  const fail = (message, error="invalid_input") => ({ok:false, error, message});
  if (a.id && !item) return fail("Target missing", "not_found");
  if (item && kind === "task" && item.project) return fail("Use the project action for project roots");
  const snapshot = {scope:[], target:a.id || null};
  const scope = snapshot.scope;
  if (item) {
    scope.push(kind + ":" + a.id);
    snapshot.modified = iso(kind === "project" ? item.task.modified : item.modified);
  }
  const moving = action.startsWith("move_"), creating = action.startsWith("create_");
  const deleting = action.startsWith("delete_");
  let position, dest, rule, alert, status;
  const ids = col => toArr(col).map(key);
  function ancestorOf(node, child) {
    while (child) {
      if (key(child) === key(node)) return true;
      child = child.parent;
    }
    return false;
  }
  function commit() {
    if (payload.op !== "apply_extended") return {ok:true, snapshot};
    // JSON key order can change when a client reserializes the preview.
    const original = payload.snapshot;
    if (!original || Object.keys(snapshot).length !== Object.keys(original).length ||
        Object.keys(snapshot).some(k => JSON.stringify(snapshot[k]) !== JSON.stringify(original[k])))
      return fail("Scope changed; preview again", "revision_mismatch");
    return null;
  }
  if (kind === "task") {
    if (moving) {
      if (item.hasChildren || automaticAncestor(item)) return fail("Move could change descendants or an ancestor");
      const match = /^(task|project):([^:]+)$/.exec(a.destination);
      if (!match && a.destination !== "inbox") return fail("Invalid destination");
      if (match) {
        dest = (match[1] === "project" ? Project : Task).byIdentifier(match[2]);
        if (!dest) return fail("Destination missing", "not_found");
        if (match[1] === "task" && (dest.project || ancestorOf(item,dest))) return fail("Invalid parent");
      }
      const src = item.parent;
      const dst = dest && match[1] === "project" ? dest.task : dest;
      const siblings = dst ? dst.children : inbox;
      snapshot.source = key(src);
      snapshot.sourceOrder = ids(src ? src.children : inbox);
      snapshot.destinationOrder = ids(siblings);
      snapshot.parents = [src ? iso(src.modified) : null, dst ? iso(dst.modified) : null];
      scope.push("source:" + (key(src) || "inbox"), "destination:" + a.destination);
      const ref = a.before_id || a.after_id;
      if (ref) {
        if (ref === a.id || !snapshot.destinationOrder.includes(ref)) return fail("Invalid sibling anchor");
        const anchor = Task.byIdentifier(ref);
        position = a.before_id ? anchor.before : anchor.after;
        scope.push("anchor:" + ref);
      } else position = dest ? dest.ending : inbox.ending;
    } else if (action === "set_recurrence") {
      if (a.rule !== null && !/^FREQ=(DAILY|WEEKLY|MONTHLY|YEARLY)(;INTERVAL=[1-9][0-9]{0,2})?$/.test(a.rule))
        return fail("Unsupported rule");
      rule = a.rule ? new Task.RepetitionRule(a.rule, Task.RepetitionMethod.Fixed) : null;
      if (rule && rule.ruleString !== a.rule) return fail("Rule was normalized; verify before using");
    } else if (action === "add_notification" || action === "remove_notification") {
      const matches = toArr(item.notifications).filter(n => {
        return n.kind === Task.Notification.Kind.Absolute && n.absoluteFireDate.getTime() === Date.parse(a.fire_date);
      });
      if (matches.length !== (action === "add_notification" ? 0 : 1)) return fail("Duplicate or missing notification");
      alert = matches[0];
    } else if (action !== "set_planned_date") return fail("Unsupported task action");
  } else {
    const tag = kind === "tag";
    const parent = !item ? null : kind === "project" ? item.parentFolder : item.parent;
    const collection = p => p ? (tag ? p.children : p.sections) : (tag ? tags : library);
    if (item) {
      snapshot.parent = key(parent);
      snapshot.children = ids(item.children);
      if (tag) {
        snapshot.assignments = ids(item.tasks).map(id=>"task:"+id).concat(ids(item.projects).map(id=>"project:"+id));
        scope.push(...snapshot.assignments);
      }
      if ((deleting || moving || a.status || "sequential" in a) && snapshot.children.length)
        return fail("Nonempty target would affect descendants");
      if (tag && (deleting || moving || a.status) && snapshot.assignments.length)
        return fail("Assigned tag cannot be removed, moved or disabled");
      scope.push(...snapshot.children.map(id=>"child:"+id));
    }
    if (moving || creating || a.name) {
      dest = moving || creating ? (a.parent_id ? (tag ? Tag : Folder).byIdentifier(a.parent_id) : null) : parent;
      if (a.parent_id && !dest) return fail("Parent missing", "not_found");
      if (moving && kind !== "project" && ancestorOf(item,dest)) return fail("Parent cycle");
      const siblings = toArr(collection(dest));
      const name = a.name || item.name;
      if (siblings.some(s=>key(s)!==a.id && s.name===name)) return fail("Duplicate sibling name", "duplicate_name");
      snapshot.siblings = siblings.map(key);
      snapshot.destination = key(dest);
      snapshot.parentModified = dest ? iso(dest.modified) : null;
      if (moving) snapshot.sourceOrder = ids(collection(parent));
      scope.push("destination:" + (key(dest) || "root"));
      position = dest ? dest.ending : collection(null).ending;
    }
    if (a.status) {
      status = model.Status[{active:"Active",on_hold:"OnHold",completed:"Done",dropped:"Dropped"}[a.status]];
      if (!status) return fail("Unsupported status");
    }
  }
  if (Object.values(snapshot).some(v=>Array.isArray(v) && v.length>limits.maxReturned))
    return fail("Affected collection exceeds limit", "limit_exceeded");
  const inspection = commit();
  if (inspection) return inspection;
  let result = item;
  if (creating) result = new model(a.name, position);
  else if (deleting) {
    deleteObject(item);
    if (model.byIdentifier(a.id)) throw Error("Deletion not confirmed");
    return {ok:true, deletedId:a.id};
  } else if (moving) {
    if (kind === "task") moveTasks([item], position);
    else if (kind === "tag") moveTags([item], position);
    else moveSections([item], position);
  } else if (action === "set_planned_date") item.plannedDate = a.planned_date ? new Date(a.planned_date) : null;
  else if (action === "set_recurrence") item.repetitionRule = rule;
  else if (action === "add_notification") item.addNotification(new Date(a.fire_date));
  else if (action === "remove_notification") item.removeNotification(alert);
  else {
    for (const field of ["name", "note", "flagged", "sequential"])
      if (field in a) item[field] = a[field];
    if (status) item.status = status;
  }
  const readback = model.byIdentifier(key(result));
  if (!readback) throw Error("Missing readback");
  const record = serialize(readback,true);
  for (const field of ["name","status","note","flagged","sequential"])
    if (field in a && record[field] !== a[field]) throw Error("Readback mismatch");
  if (moving || creating) {
    if (kind === "task") {
      const parent = dest && dest.task ? dest.task : dest;
      const order = ids(parent ? parent.children : inbox);
      const index = order.indexOf(a.id);
      if (index < 0 || (a.before_id && order[index+1] !== a.before_id) ||
          (a.after_id && order[index-1] !== a.after_id) ||
          (!a.before_id && !a.after_id && index !== order.length-1)) throw Error("Unconfirmed move");
    } else if (key(kind === "project" ? readback.parentFolder : readback.parent) !== key(dest)) {
      throw Error("Unconfirmed parent");
    }
  }
  if (action === "set_planned_date" && record.plannedDate !== (a.planned_date ? iso(new Date(a.planned_date)) : null))
    throw Error("Unconfirmed planned date");
  if (action === "set_recurrence" && record.recurrence !== a.rule) throw Error("Unconfirmed rule");
  if (a.fire_date && record.notifications.some(n=>n.absolute===iso(new Date(a.fire_date))) !== (action==="add_notification"))
    throw Error("Unconfirmed notification");
  return {ok:true, item:record};
}

function verifyExtended(payload) {
  const action = payload.action, a = payload.args;
  const kind = action.endsWith("_project") ? "project" : action.endsWith("_tag") ? "tag" :
    action.endsWith("_folder") ? "folder" : "task";
  const object = {project:Project, tag:Tag, folder:Folder, task:Task}[kind].byIdentifier(payload.id);
  const confirmed = value => ({ok:true, matches:!!value});
  if (action.startsWith("delete_")) return confirmed(!object);
  if (!object) return confirmed(false);
  const read = {project:serializeProject, tag:serializeTag, folder:serializeFolder, task:serializeTask}[kind](object,true);
  for (const field of ["name","status","note","flagged","sequential"])
    if (field in a && read[field] !== a[field]) return confirmed(false);
  if (action.startsWith("create_") || (action.startsWith("move_") && kind !== "task"))
    return confirmed((kind==="project" ? read.folderId : read.parentId) === (a.parent_id || null));
  if (action === "move_task") {
    const parent = object.parent;
    const dest = !parent ? "inbox" : parent.project ? "project:"+parent.project.id.primaryKey : "task:"+parent.id.primaryKey;
    const order = toArr(parent ? parent.children : inbox).map(t=>t.id.primaryKey);
    const index = order.indexOf(payload.id);
    return confirmed(dest === a.destination && index >= 0 && (a.before_id ? order[index+1] === a.before_id :
      a.after_id ? order[index-1] === a.after_id : index === order.length-1));
  }
  if (action === "set_recurrence") return confirmed(read.recurrence === a.rule &&
    (!a.rule || object.repetitionRule.method === Task.RepetitionMethod.Fixed));
  if (action === "set_planned_date") return confirmed(read.plannedDate === (a.planned_date ? iso(new Date(a.planned_date)) : null));
  if (a.fire_date) return confirmed(read.notifications.filter(n=>n.absolute===iso(new Date(a.fire_date))).length ===
    (action==="add_notification" ? 1 : 0));
  return confirmed(action.startsWith("update_"));
}
