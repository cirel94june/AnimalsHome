"""Internal project ledger. No model calls, shell execution or production writes."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from uuid import uuid4


STATES = ('todo', 'doing', 'blocked', 'review', 'done')


class Conflict(Exception):
    """A concurrent editor has changed the task."""


def _text(value, limit=4000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError('invalid text')
    return value.strip()


class ProjectLedger:
    """Persistence only; caller must authenticate and authorize actor IDs.

    Pass a dedicated application-owned database path, never a chat database.
    """
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS studio_projects (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS studio_tasks (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES studio_projects(id),
                    title TEXT NOT NULL, owner TEXT NOT NULL, status TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0, result TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS studio_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id TEXT NOT NULL REFERENCES studio_projects(id),
                    task_id TEXT REFERENCES studio_tasks(id), author TEXT NOT NULL,
                    kind TEXT NOT NULL, body TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            ''')

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def create_project(self, title, description=''):
        pid = uuid4().hex
        if not isinstance(description, str) or len(description) > 4000:
            raise ValueError('invalid description')
        with self._db() as db:
            db.execute('INSERT INTO studio_projects VALUES (?, ?, ?)',
                       (pid, _text(title, 160), description))
        return pid

    def create_task(self, project_id, title, owner):
        tid = uuid4().hex
        with self._db() as db:
            db.execute('INSERT INTO studio_tasks (id, project_id, title, owner, status) VALUES (?, ?, ?, ?, ?)',
                       (tid, project_id, _text(title, 160), _text(owner, 128), 'todo'))
        return tid

    def update_task(self, task_id, revision, status, result=''):
        if status not in STATES or type(revision) is not int or revision < 0:
            raise ValueError('invalid status or revision')
        if not isinstance(result, str) or len(result) > 4000:
            raise ValueError('invalid result')
        if status == 'done' and not result.strip():
            raise ValueError('done requires a result')
        with self._db() as db:
            cur = db.execute('UPDATE studio_tasks SET status=?, result=?, revision=revision+1 WHERE id=? AND revision=?',
                             (status, result, task_id, revision))
            if cur.rowcount != 1:
                raise Conflict('task missing or revision changed')
        return revision + 1

    def add_note(self, project_id, author, kind, body, task_id=None):
        if kind not in ('idea', 'discussion', 'handoff'):
            raise ValueError('invalid note kind')
        with self._db() as db:
            if task_id is not None and not db.execute(
                    'SELECT 1 FROM studio_tasks WHERE id=? AND project_id=?', (task_id, project_id)).fetchone():
                raise ValueError('task is outside project')
            cur = db.execute('INSERT INTO studio_notes (project_id, task_id, author, kind, body) VALUES (?, ?, ?, ?, ?)',
                             (project_id, task_id, _text(author, 128), kind, _text(body)))
            return cur.lastrowid

    def list_projects(self):
        with self._db() as db:
            return [dict(row) for row in db.execute('SELECT * FROM studio_projects ORDER BY rowid')]

    def project(self, project_id):
        with self._db() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT * FROM studio_projects WHERE id=?', (project_id,)).fetchone()
            if row is None:
                raise KeyError(project_id)
            return {**dict(row),
                    'tasks': [dict(r) for r in db.execute('SELECT * FROM studio_tasks WHERE project_id=? ORDER BY rowid', (project_id,))],
                    'notes': [dict(r) for r in db.execute('SELECT * FROM studio_notes WHERE project_id=? ORDER BY id', (project_id,))]}
