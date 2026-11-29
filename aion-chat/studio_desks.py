"""Read-only desk views and inert work-line preferences.

A preference is a planning record, never permission or executable configuration.
No credentials, shell commands, model selection or model calls.
"""
from studio_projects import _text

LINES = ("unconfigured", "manual", "codex", "claude", "gemini", "api")


def desk_mode(actor):
    return "manual_repair" if actor == "connor" else "discussion_only"


class StudioDesks:
    def __init__(self, ledger):
        self.ledger = ledger

    def _schema(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS studio_desk_preferences (
            actor TEXT PRIMARY KEY, preferred_line TEXT NOT NULL)""")

    def snapshot(self, actor):
        actor = _text(actor, 128)
        with self.ledger._db() as db:
            self._schema(db)
            row = db.execute("SELECT preferred_line FROM studio_desk_preferences WHERE actor=?", (actor,)).fetchone()
            tasks = [dict(r) for r in db.execute(
                """SELECT t.*,p.title AS project_title FROM studio_tasks t
                   JOIN studio_projects p ON p.id=t.project_id WHERE t.owner=?
                   ORDER BY CASE t.status WHEN 'doing' THEN 0 WHEN 'blocked' THEN 1
                   WHEN 'review' THEN 2 WHEN 'todo' THEN 3 ELSE 4 END,t.rowid""", (actor,))]
            notes = [dict(r) for r in db.execute(
                """SELECT n.*,p.title AS project_title FROM studio_notes n
                   JOIN studio_projects p ON p.id=n.project_id WHERE n.author=?
                   ORDER BY n.id DESC LIMIT 50""", (actor,))]
        return {"actor": actor, "mode": desk_mode(actor), "preferred_line": row[0] if row else "unconfigured",
                "tasks": tasks, "notes": notes}

    def set_preference(self, actor, line):
        actor = _text(actor, 128)
        if line not in LINES:
            raise ValueError("unknown preferred line")
        with self.ledger._db() as db:
            self._schema(db)
            db.execute("""INSERT INTO studio_desk_preferences VALUES (?,?)
                ON CONFLICT(actor) DO UPDATE SET preferred_line=excluded.preferred_line""", (actor,line))
        return {"actor": actor, "preferred_line": line, "mode": desk_mode(actor)}

    def discussion(self):
        with self.ledger._db() as db:
            return [dict(r) for r in db.execute(
                """SELECT n.*,p.title AS project_title FROM studio_notes n
                   JOIN studio_projects p ON p.id=n.project_id ORDER BY n.id DESC LIMIT 50""")]
