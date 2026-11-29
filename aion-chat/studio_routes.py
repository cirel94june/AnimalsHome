"""Paired-device project board. No shell, model calls or deployment endpoints."""
from pathlib import Path
import sqlite3

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from studio_projects import Conflict, ProjectLedger
from studio_service import Principal, StudioService
from studio_desks import StudioDesks
from studio_notebook import Notebook


class NoCacheJSON(JSONResponse):
    def __init__(self, *args, **kwargs):
        headers = dict(kwargs.pop("headers", None) or {})
        headers["Cache-Control"] = "no-store"
        super().__init__(*args, headers=headers, **kwargs)


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectBody(StrictBody):
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=4000)


class TaskBody(StrictBody):
    title: str = Field(min_length=1, max_length=160)
    owner: str = Field(min_length=1, max_length=128)


class UpdateBody(StrictBody):
    revision: int = Field(ge=0, strict=True)
    status: Literal["todo", "doing", "blocked", "review", "done"]
    result: str = Field(default="", max_length=4000)


class NoteBody(StrictBody):
    kind: Literal["idea", "discussion", "handoff"]
    body: str = Field(min_length=1, max_length=4000)
    task_id: str | None = Field(default=None, max_length=64)


class DeskPreferenceBody(StrictBody):
    preferred_line: Literal['unconfigured', 'manual', 'codex', 'claude', 'gemini', 'api']


def create_router(access, names_provider, db_path, repair_store_provider=None):
    router = APIRouter(default_response_class=NoCacheJSON)

    def service(_paired=Depends(access)):
        # The owner is established by the existing repair-room pairing,
        # never by a caller-supplied actor or role.
        return StudioService(ProjectLedger(db_path()), Principal("user", True))

    def names():
        return {key: value for key, value in names_provider().items() if key != "system"}

    def call(fn, *args):
        try:
            return fn(*args)
        except Conflict:
            raise HTTPException(409, "进度已经更新，请刷新后再操作。") from None
        except (KeyError, sqlite3.IntegrityError):
            raise HTTPException(404, "项目或任务不存在。") from None
        except ValueError:
            raise HTTPException(422, "请检查内容或完成说明。") from None

    @router.get("/family-studio")
    def page():
        return FileResponse(Path(__file__).parent / "static" / "family-studio.html",
                            headers={"Cache-Control": "no-store"})

    @router.get("/api/repair/studio/projects")
    def projects(svc=Depends(service)):
        return {"projects": svc.list_projects(), "members": names()}

    @router.get("/api/repair/studio/desks/{actor}")
    def desk(actor: str, svc=Depends(service)):
        if actor == "user" or actor not in names():
            raise HTTPException(404, "书桌不存在。")
        return call(StudioDesks(svc.ledger).snapshot, actor)

    @router.get("/api/repair/studio/desks/{actor}/notebook")
    def notebook(actor: str, svc=Depends(service)):
        if actor == "user" or actor not in names():
            raise HTTPException(404, "书桌不存在。")
        return {"pages": Notebook(svc.ledger, actor).list()}

    @router.get("/api/repair/studio/desks/{actor}/notebook/{page_id}")
    def notebook_page(actor: str, page_id: str, svc=Depends(service)):
        if actor == "user" or actor not in names():
            raise HTTPException(404, "书桌不存在。")
        return call(Notebook(svc.ledger, actor).read, page_id)

    @router.put("/api/repair/studio/desks/{actor}/preference")
    def preference(actor: str, body: DeskPreferenceBody, svc=Depends(service)):
        if actor == "user" or actor not in names():
            raise HTTPException(404, "书桌不存在。")
        return call(StudioDesks(svc.ledger).set_preference, actor, body.preferred_line)

    @router.get("/api/repair/studio/discussion")
    def discussion(svc=Depends(service)):
        return {"notes": StudioDesks(svc.ledger).discussion()}

    @router.post("/api/repair/studio/projects/{project_id}/repair-session", status_code=201)
    def repair_session(project_id: str, svc=Depends(service)):
        project = call(svc.project, project_id)
        if repair_store_provider is None:
            raise HTTPException(503, "维修室暂不可用。")
        task = repair_store_provider().create(("工作室 · " + project["title"])[:100], 0, studio_project_id=project_id)
        return {"task_id": task["id"]}

    @router.post("/api/repair/studio/projects", status_code=201)
    def create(body: ProjectBody, svc=Depends(service)):
        return {"id": call(svc.create_project, body.title, body.description)}

    @router.get("/api/repair/studio/projects/{project_id}")
    def detail(project_id: str, svc=Depends(service)):
        return call(svc.project, project_id)

    @router.post("/api/repair/studio/projects/{project_id}/tasks", status_code=201)
    def task(project_id: str, body: TaskBody, svc=Depends(service)):
        if body.owner not in names():
            raise HTTPException(422, "请选择现有成员。")
        return {"id": call(svc.create_task, project_id, body.title, body.owner)}

    @router.patch("/api/repair/studio/tasks/{task_id}")
    def update(task_id: str, body: UpdateBody, svc=Depends(service)):
        return {"revision": call(svc.update_task, task_id, body.revision, body.status, body.result)}

    @router.post("/api/repair/studio/projects/{project_id}/notes", status_code=201)
    def note(project_id: str, body: NoteBody, svc=Depends(service)):
        return {"id": call(svc.add_note, project_id, body.kind, body.body, body.task_id)}

    return router


def app_router():
    from config import DATA_DIR
    from repair_routes import access
    from repair_context import repair_names
    from repair_store import default_store
    return create_router(access, repair_names, lambda: DATA_DIR / "family-studio" / "projects.sqlite3", default_store)
