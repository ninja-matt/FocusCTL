"""Exercise the generated JavaScript and the installer without touching OmniFocus."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ofctl.omni_scripts import build_omni_automation_script
from ofctl.mcp_server import McpStdioServer
from unittest.mock import Mock


class StudioTests(unittest.TestCase):
    def test_large_default_forecast_avoids_full_serialization(self):
        setup = """
        var Task={Status:{Completed:4,Dropped:5}},flattenedTasks=[];
        for (var i=0;i<50;i++) flattenedTasks.push({id:{primaryKey:String(i)}, name:"test",
          taskStatus:1, effectiveDueDate:new Date(0),get note(){throw Error("unused note");}});
        """
        data = self.run_js(setup, op="forecast", autoCompact=True, nowUtc="2026-01-01T00:00:00Z",
                           horizonUtc="2026-01-02T00:00:00Z")
        self.assertTrue(data["compact"])
        self.assertEqual(len(data["overdue"]), 50)
        self.assertEqual(set(data["overdue"][0]), {"id", "name", "effectiveDueDate", "effectiveDeferDate"})

    def test_sparse_search_skips_status_and_private_notes(self):
        setup = """
        var flattenedTasks=[{name:'other',get taskStatus(){throw Error('unused status');},
          get note(){throw Error('notes disabled');}}];
        """
        self.assertEqual(self.run_js(setup, op="search", query="missing")["total"], 0)
        setup = """
        var flattenedTasks=[{name:'other',completed:true,get note(){throw Error('inactive');}},
          {id:{primaryKey:'hit'},name:'other',note:'needle',taskStatus:1}];
        var Task={Status:{Available:1,Completed:2,Dropped:3}};
        """
        self.assertEqual(self.run_js(setup, op="search", query="needle", includeNotes=True)["total"], 1)

    def test_stats_reads_computed_properties_once(self):
        setup = """
        var flattenedProjects=[], flattenedTags=[], inbox=[], flattenedFolders=[], Perspective={};
        var Task={Status:{Overdue:2}}, reads=0, dates=0;
        var flattenedTasks=[{get taskStatus(){if (++reads>1) throw Error('status'); return 2;},
          get effectiveDueDate(){if (++dates>1) throw Error('date'); return new Date(0);}}];
        """
        self.assertEqual(self.run_js(setup, op="stats")["tasks"]["overdue"], 1)

    def test_forecast_effective_dates_and_continuation(self):
        setup = """
        var flattenedProjects=[], flattenedTags=[], inbox=[], flattenedFolders=[], Perspective={};
        var Task={Status:{Dropped:1,Overdue:2,DueSoon:3,Blocked:4,Completed:5}};
        var flattenedTasks=[
          {completed:false,taskStatus:5,effectiveDueDate:new Date(0)},
          {id:{primaryKey:'inherited'},taskStatus:4,effectiveDueDate:new Date(0)},
          {id:{primaryKey:'future'},taskStatus:3,effectiveDueDate:new Date('2099-01-02T00:00:00Z')},
          {id:{primaryKey:'past'},taskStatus:2,effectiveDueDate:new Date(0)},
          {taskStatus:1,effectiveDueDate:new Date(0)}, {completed:true,effectiveDueDate:new Date(0)}
        ];
        """
        args = dict(op="forecast", nowUtc="2099-01-01T00:00:00Z", horizonUtc="2099-01-02T00:00:00Z", limit=2)
        first = self.run_js(setup, **args)
        self.assertEqual(first["upcoming"][0]["id"], "future")
        self.assertEqual(first["overdue"][0]["id"], "inherited")
        last = self.run_js(setup, offset=first["nextOffset"], **args)
        self.assertEqual([t["id"] for t in last["overdue"]], ["past"])
        self.assertIsNone(last["nextOffset"])
        counts = self.run_js(setup, op="stats")["tasks"]
        self.assertEqual(counts["overdue"], first["counts"]["overdue"])
        self.assertEqual((counts["nativeOverdue"], counts["dueSoon"]), (1, 1))
        self.assertEqual(counts["completed"], 2)
        self.assertEqual(self.run_js(setup, op="search")["total"], 3)

    def test_search_bytes_preserve_cursor(self):
        engine = Mock()
        engine.search.return_value = dict(total=80, offset=5, tasks=[
            {"id": i, "name": '🌱"' * 300} for i in range(5, 80)])
        page = McpStdioServer(engine).dispatch_tool("ofctl_search", {"limit": 75, "offset": 5})
        self.assertLess(len(json.dumps(json.dumps(page, ensure_ascii=False), ensure_ascii=False).encode()), 42000)
        self.assertEqual([t["id"] for t in page["tasks"]], list(range(5, page["nextOffset"])))

    def run_js(self, setup, **payload):
        script = setup + "\n" + build_omni_automation_script(payload)
        return json.loads(subprocess.check_output(
            ["/usr/bin/osascript", "-l", "JavaScript", "-"], text=True, input=script
        ))

    def test_point_reads_without_database_globals(self):
        data = self.run_js('var app = {name:"OmniFocus", userVersion:{versionString:"4.10.3"},'
                           'buildVersion:{versionString:"190.4"}};', op="probe")
        self.assertEqual(data["appVersion"], "4.10.3")
        self.assertEqual(data["buildVersion"], "190.4")
        self.assertTrue(all(v is None for v in data["counts"].values()))
        missing = self.run_js("var Task = {byIdentifier:function(){return null;}};", op="show", id="missing")
        self.assertEqual(missing["error"], "not_found")

    def test_delete_uses_fresh_evaluation_for_absence(self):
        setup = """
        var flattenedTasks=[], flattenedProjects=[], flattenedTags=[];
        var Task={byIdentifier:function(){return {};}}, Project=Task, Tag=Task, Folder=Task;
        function deleteObject(obj) {} // Same evaluation still sees the object.
        """
        result = self.run_js(setup, op="apply_drop_or_delete", kind="task", mode="delete", id="t")
        self.assertEqual(result["deletedId"], "t")
        for kind in ("task", "project", "tag", "folder"):
            missing = setup + kind.title() + "={byIdentifier:function(id){return id==='t'?null:{};}};"
            check = self.run_js(missing, op="verify_delete", kind=kind, id="t")
            self.assertEqual(check, {"ok": True, "kind": kind, "id": "t", "absent": True})
            self.assertFalse(self.run_js(setup, op="verify_delete", kind=kind, id="t")["absent"])

    def test_stats_traverses_tasks_once_and_stops_at_limit(self):
        setup = """
        var flattenedProjects=[], flattenedTags=[], inbox=[], flattenedFolders=[], Perspective={};
        var flattenedTasks={forEach:function(visit) {
          if(this.used) throw Error('second pass');
          this.used=true; visit({completed:true}); visit({completed:true});
        },get length(){throw Error('task prescan');}};
        """
        self.assertEqual(self.run_js(setup, op="stats")["tasks"]["total"], 2)
        self.assertEqual(self.run_js(setup, op="stats", limits={"maxDbTasks": 1})["error"], "limit_exceeded")

    def test_staged_upgrade_and_pinned_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            root = home / "Library/Application Support/OFCTL"
            current = root / "current"
            stub = home / "fake-osascript"
            stub.write_text("#!/bin/sh\ncat >/dev/null\necho '{\"ok\":true,\"appName\":\"OmniFocus\","
                            "\"appVersion\":\"4.10.3\",\"buildVersion\":\"190.4\"}'\n")
            stub.chmod(0o700)
            env = dict(HOME=str(home), PATH="/usr/bin:/bin", OFCTL_PYTHON=sys.executable,
                       OFCTL_OSASCRIPT_PATH=str(stub), OFCTL_APP_PATH=str(home))

            def run(*args, fails=False):
                script = "uninstall.sh" if args in (("--rollback",), ("--uninstall",)) else "install.sh"
                result = subprocess.run(["bash", str(Path(__file__).resolve().parents[1] / "scripts" / script), *args],
                                        env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode != 0, fails, result.stderr)

            run()
            first = current.readlink()
            run("--rollback", fails=True)
            run("--mark-stable", first.name)
            self.assertFalse((root / "journal.sqlite").exists())
            (root / "journal.sqlite").write_bytes(b"untouched")
            with (home / ".config/ofctl/release.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                run(fails=True)
                run("--uninstall", fails=True)
            env["OFCTL_OSASCRIPT_PATH"] = "/usr/bin/false"
            run(fails=True)
            self.assertEqual(current.readlink(), first)
            env["OFCTL_OSASCRIPT_PATH"] = str(stub)
            run()
            self.assertNotEqual(current.readlink(), first)
            run("--mark-stable", first.name, fails=True)
            env["OFCTL_OSASCRIPT_PATH"] = "/usr/bin/false"
            for _ in range(2):
                run("--rollback")
                self.assertEqual(current.readlink(), first)
            run("--uninstall")
            self.assertFalse((root / "stable").is_symlink())
            self.assertEqual((root / "journal.sqlite").read_bytes(), b"untouched")

    def test_over_limit_catalog_returns_no_partial_data(self):
        data = self.run_js("var flattenedFolders=[{}, {}];", op="folders", limits={"maxReturned": 1})
        self.assertEqual(data["error"], "limit_exceeded")
        self.assertNotIn("folders", data)

    def test_native_actions_against_in_memory_collections(self):
        setup = """
        var rows={}, library=[], tags=[], inbox=[], flattenedProjects=[], flattenedTags=[], flattenedTasks=[];
        function list(a){a.ending=a;return a;}
        list(library);list(tags);list(inbox);
        function Entity(name,pos){
          this.id={primaryKey:name};this.name=name;rows[name]=this;
          this.children=list([]);this.sections=this.children;this.ending=this.children;
          this.tags=[];this.projects=[];this.tasks=[];this.notifications=[];
          this.addNotification=d=>this.notifications.push({kind:1,absoluteFireDate:d});
          this.removeNotification=n=>this.notifications.splice(this.notifications.indexOf(n),1);
          this.status=1;this.taskStatus=1;this.active=true;this.before={anchor:this};
          pos.push(this);
        }
        var Task=Entity, Project=Entity, Tag=Entity, Folder=Entity;
        Entity.byIdentifier=id=>rows[id]||null;
        Entity.Status={Active:1,Available:1,OnHold:2,Dropped:3,Done:4};
        Task.RepetitionMethod={Fixed:1};
        Task.Notification={Kind:{Absolute:1,DueRelative:2}};
        Task.RepetitionRule=function(rule){this.ruleString=rule;};
        function deleteObject(o){delete rows[o.id.primaryKey];}
        function moveSections(objects,pos){pos.push(objects[0]);objects[0].parentFolder=folder;objects[0].parent=folder;}
        function moveTags(objects,pos){pos.push(objects[0]);objects[0].parent=tag;}
        function moveTasks(objects,pos){inbox.splice(inbox.indexOf(objects[0]),1);inbox.unshift(objects[0]);}
        var folder=new Folder("f",library), tag=new Tag("g",tags), project=new Project("p",library);
        new Folder("f2",library);new Tag("g2",tags);
        project.task={id:{primaryKey:"root"},modified:null};
        var other=new Task("other",inbox),t=new Task("t",inbox);
        t.notifications.push({kind:2,relativeFireOffset:120,absoluteFireDate:new Date("2027-01-01T17:00:00Z")});
        t.addNotification(new Date("2027-02-01T17:00:00Z"));
        """
        cases = [
            ("create_project", {"name":"New"}), ("create_folder", {"name":"New"}),
            ("create_tag", {"name":"New"}), ("update_project", {"id":"p","status":"on_hold"}),
            ("update_folder", {"id":"f","name":"Renamed"}), ("update_tag", {"id":"g","name":"Renamed"}),
            ("move_project", {"id":"p","parent_id":"f"}),
            ("move_tag", {"id":"g2","parent_id":"g"}),
            ("move_folder", {"id":"f2","parent_id":"f"}),
            ("update_project", {"id":"p","name":"Changed","note":"Test note"}),
            ("move_task", {"id":"t","destination":"inbox","before_id":"other"}),
            ("set_planned_date", {"id":"t","planned_date":"2027-01-01T17:00:00Z"}),
            ("set_recurrence", {"id":"t","rule":"FREQ=WEEKLY"}),
            ("add_notification", {"id":"t","fire_date":"2027-01-01T17:00:00Z"}),
            ("remove_notification", {"id":"t","fire_date":"2027-02-01T17:00:00Z"}),
            ("delete_folder", {"id":"f"}), ("delete_tag", {"id":"g"}),
        ]
        for action, args in cases:
            with self.subTest(action=action):
                preview = self.run_js(setup, op="inspect_extended", action=action, args=args)
                self.assertTrue(preview["ok"], preview)
                result = self.run_js(setup, op="apply_extended", action=action, args=args, snapshot=preview["snapshot"])
                self.assertTrue(result["ok"], result)
        for action,args in (("move_folder",{"id":"f","parent_id":"f"}),
                            ("move_tag",{"id":"g","parent_id":"g"}),
                            ("delete_tag",{"id":"g"}),
                            ("remove_notification",{"id":"t","fire_date":"2027-01-01T17:00:00Z"})):
            self.assertFalse(self.run_js(setup+"tag.tasks.push(t);", op="inspect_extended",
                                         action=action, args=args)["ok"])
