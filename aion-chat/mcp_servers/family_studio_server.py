"""Local stdio MCP for project records only.

Launch under a trusted OS account. Actor, role, members and database are
operator configuration, never tool arguments. Do not expose stdio via a
public unauthenticated bridge. Remote authentication is a separate adapter.
"""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studio_projects import ProjectLedger
from studio_service import Principal, StudioService
from studio_tools import StudioTools
from studio_notebook import NotebookTools


def build_server(tools, *, notebook=False, **server_options):
    from mcp.server.fastmcp import FastMCP
    server = FastMCP("Family Studio", **server_options)
    descriptions = {
        "list_projects": "List shared projects.",
        "read_project": "Read a project, including tasks and discussion.",
        "add_note": "Leave an idea, discussion or handoff as your configured identity; no other member is woken.",
        "create_project": "Create a shared project record, not a code directory.",
        "create_task": "Add a task and assign it to a configured family member.",
        "update_task": "Update a task using its current revision. A completed task requires a result. Does not run or deploy code.",
    }
    for name, fn in tools.exposed().items():
        server.tool(name=name, description=descriptions[name])(fn)
    if notebook:
        actor = tools.service.principal.actor
        if actor in {"user", "system"}:
            raise ValueError("notebook requires a configured animal")
        notes = NotebookTools(tools.service.ledger, actor)
        # Same store and actor as the in-app repair adapter. No caller identity parameter.
        @server.tool(description="查看自己的工作笔记目录，每次10页。offset从0开始。")
        def work_notes_list(offset: int = 0):
            return notes.dispatch("work_notes_list", {"offset":offset})

        @server.tool(description="读取自己的一页工作笔记。")
        def work_notes_read(page_id: str):
            return notes.dispatch("work_notes_read", {"page_id":page_id})

        @server.tool(description="需要时随手记一页工作笔记，不必每轮写。")
        def work_notes_create(title: str, body: str):
            return notes.dispatch("work_notes_create", {"title":title,"body":body})

        @server.tool(description="按当前版本精确替换一段笔记。")
        def work_notes_edit(page_id: str, revision: int, old_text: str, new_text: str):
            return notes.dispatch("work_notes_edit", {"page_id":page_id,"revision":revision,"old_text":old_text,"new_text":new_text})

        @server.tool(description="收起自己的过时笔记，保留内容。")
        def work_notes_archive(page_id: str, revision: int):
            return notes.dispatch("work_notes_archive", {"page_id":page_id,"revision":revision})
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--members", nargs="+", required=True)
    parser.add_argument("--role", choices=["discussion", "manager"], default="discussion")
    parser.add_argument("--notebook", action="store_true", help="Enable personal work notebook tools for this work session.")
    args = parser.parse_args()
    if args.actor not in args.members:
        parser.error("actor must be a configured member")
    service = StudioService(ProjectLedger(args.db), Principal(args.actor, args.role == "manager"))
    build_server(StudioTools(service, args.members), notebook=args.notebook).run(transport="stdio")


if __name__ == "__main__":
    main()
