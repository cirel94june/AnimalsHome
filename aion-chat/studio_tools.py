"""Bound project tools shared by agent adapters. No model execution."""
from studio_service import StudioService


class StudioTools:
    def __init__(self, service: StudioService, members):
        self.service = service
        self.members = frozenset(members)
        if service.principal.actor not in self.members:
            raise ValueError("actor must be a configured member")

    def list_projects(self):
        return {"projects": self.service.list_projects()}

    def read_project(self, project_id: str):
        return self.service.project(project_id)

    def create_project(self, title: str, description: str = ""):
        return {"id": self.service.create_project(title, description)}

    def create_task(self, project_id: str, title: str, owner: str):
        if owner not in self.members:
            raise ValueError("owner must be a configured member")
        return {"id": self.service.create_task(project_id, title, owner)}

    def update_task(self, task_id: str, revision: int, status: str, result: str = ""):
        return {"revision": self.service.update_task(task_id, revision, status, result)}

    def add_note(self, project_id: str, kind: str, body: str, task_id: str | None = None):
        return {"id": self.service.add_note(project_id, kind, body, task_id)}

    def exposed(self):
        names = ["list_projects", "read_project", "add_note"]
        if self.service.principal.manage:
            names += ["create_project", "create_task", "update_task"]
        return {name: getattr(self, name) for name in names}
