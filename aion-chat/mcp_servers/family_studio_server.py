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


def build_server(tools, **server_options):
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
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--members", nargs="+", required=True)
    parser.add_argument("--role", choices=["discussion", "manager"], default="discussion")
    args = parser.parse_args()
    if args.actor not in args.members:
        parser.error("actor must be a configured member")
    service = StudioService(ProjectLedger(args.db), Principal(args.actor, args.role == "manager"))
    build_server(StudioTools(service, args.members)).run(transport="stdio")


if __name__ == "__main__":
    main()
