"""Explicit one-time import of operator-supplied project plans.

No import on startup. Existing manually created projects are never replaced.
Private plan files must stay out of the public source repository.
"""
import argparse
import json
from pathlib import Path
from uuid import uuid4

from studio_projects import ProjectLedger, STATES, _text


def validate(plan, members):
    if not isinstance(plan, dict) or set(plan) != {"projects"}:
        raise ValueError("expected projects")
    projects = plan["projects"]
    if not isinstance(projects, list) or not 1 <= len(projects) <= 100:
        raise ValueError("invalid projects")
    titles = set()
    for project in projects:
        if not isinstance(project, dict) or set(project) != {"title", "description", "tasks"}:
            raise ValueError("invalid project")
        title = _text(project["title"], 160)
        if title in titles:
            raise ValueError("duplicate project")
        titles.add(title)
        desc = project["description"]
        if not isinstance(desc, str) or len(desc) > 4000:
            raise ValueError("invalid description")
        tasks = project["tasks"]
        if not isinstance(tasks, list) or len(tasks) > 200:
            raise ValueError("invalid tasks")
        seen = set()
        for task in tasks:
            if not isinstance(task, dict) or set(task) != {"title", "owner", "status", "result"}:
                raise ValueError("invalid task")
            title = _text(task["title"], 160)
            if title in seen:
                raise ValueError("duplicate task")
            seen.add(title)
            if task["owner"] not in members or task["status"] not in STATES:
                raise ValueError("unknown owner or status")
            result = task["result"]
            if not isinstance(result, str) or len(result) > 4000 or (task["status"] == "done" and not result.strip()):
                raise ValueError("invalid result")
    return {"projects": len(projects), "tasks": sum(len(p["tasks"]) for p in projects)}


def import_initial(ledger, plan, members):
    counts = validate(plan, members)
    with ledger._db() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS studio_import_marker (id INTEGER PRIMARY KEY CHECK(id=1))")
        if db.execute("SELECT 1 FROM studio_import_marker WHERE id=1").fetchone():
            return {"status": "already_imported"}
        if db.execute("SELECT 1 FROM studio_projects LIMIT 1").fetchone():
            raise ValueError("existing projects: import refused; use normal project tools")
        for project in plan["projects"]:
            pid = uuid4().hex
            db.execute("INSERT INTO studio_projects VALUES (?, ?, ?)", (pid, project["title"].strip(), project["description"]))
            for task in project["tasks"]:
                db.execute(
                    "INSERT INTO studio_tasks (id, project_id, title, owner, status, result) VALUES (?, ?, ?, ?, ?, ?)",
                    (uuid4().hex, pid, task["title"].strip(), task["owner"], task["status"], task["result"]),
                )
        db.execute("INSERT INTO studio_import_marker VALUES (1)")
    return {"status": "imported", **counts}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--members", nargs="+", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    members = frozenset(args.members)
    counts = validate(plan, members)
    output = import_initial(ProjectLedger(args.db), plan, members) if args.apply else {"status": "dry_run", **counts}
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
