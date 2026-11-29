import sqlite3
import tempfile
import unittest
from pathlib import Path

from studio_projects import Conflict, ProjectLedger


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'studio.sqlite3'
        self.ledger = ProjectLedger(self.path)
        self.p = self.ledger.create_project('Browser')
        self.t = self.ledger.create_task(self.p, 'Share', 'member-1')

    def test_persistence_and_handoff(self):
        self.ledger.update_task(self.t, 0, 'doing')
        self.ledger.add_note(self.p, 'member-1', 'handoff', 'Tests pending', self.t)
        other = ProjectLedger(self.path)
        data = other.project(self.p)
        self.assertEqual(data['tasks'][0]['status'], 'doing')
        self.assertEqual(data['notes'][0]['body'], 'Tests pending')
        self.assertEqual(other.list_projects()[0]['id'], self.p)

    def test_stale_update_does_not_overwrite(self):
        other = ProjectLedger(self.path)
        self.ledger.update_task(self.t, 0, 'doing')
        with self.assertRaises(Conflict):
            other.update_task(self.t, 0, 'blocked')
        self.assertEqual(other.project(self.p)['tasks'][0]['status'], 'doing')

    def test_done_requires_result(self):
        with self.assertRaises(ValueError):
            self.ledger.update_task(self.t, 0, 'done')
        self.assertEqual(self.ledger.update_task(self.t, 0, 'done', 'Tests passed'), 1)
        self.assertEqual(self.ledger.project(self.p)['tasks'][0]['result'], 'Tests passed')

    def test_isolation(self):
        other = self.ledger.create_project('Memory')
        with self.assertRaises(ValueError):
            self.ledger.add_note(other, 'member-2', 'discussion', 'Hello', self.t)
        self.ledger.add_note(other, 'member-2', 'idea', 'Hello')
        self.assertEqual(self.ledger.project(self.p)['notes'], [])
        self.assertEqual(len(self.ledger.project(other)['notes']), 1)

    def test_missing_project(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.create_task('missing', 'Test', 'member-1')
        with self.assertRaises(KeyError):
            self.ledger.project('missing')

    def test_invalid_input(self):
        with self.assertRaises(ValueError):
            self.ledger.update_task(self.t, 0, 'unknown')
        with self.assertRaises(ValueError):
            self.ledger.add_note(self.p, 'member-1', 'unknown', 'Text')
        with self.assertRaises(ValueError):
            self.ledger.create_project(' ')


if __name__ == '__main__':
    unittest.main()
