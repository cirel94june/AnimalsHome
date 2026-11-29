"""Shared project operations for trusted UI, MCP and local adapters.

Authentication belongs to each adapter. Never derive Principal from a model's
tool arguments or a browser request body. This module never executes jobs.
"""
from dataclasses import dataclass

from studio_projects import ProjectLedger


@dataclass(frozen=True)
class Principal:
    actor: str
    manage: bool = False


class StudioService:
    def __init__(self, ledger: ProjectLedger, principal: Principal):
        if not isinstance(principal, Principal) or not principal.actor.strip():
            raise ValueError("authenticated principal required")
        self.ledger = ledger
        self.principal = principal

    def _require_manager(self):
        if not self.principal.manage:
            raise PermissionError("project management not enabled")

    def list_projects(self):
        return self.ledger.list_projects()

    def project(self, project_id):
        return self.ledger.project(project_id)

    def create_project(self, title, description=""):
        self._require_manager()
        return self.ledger.create_project(title, description)

    def create_task(self, project_id, title, owner):
        self._require_manager()
        return self.ledger.create_task(project_id, title, owner)

    def update_task(self, task_id, revision, status, result=""):
        self._require_manager()
        return self.ledger.update_task(task_id, revision, status, result)

    def add_note(self, project_id, kind, body, task_id=None):
        return self.ledger.add_note(
            project_id, self.principal.actor, kind, body, task_id
        )
