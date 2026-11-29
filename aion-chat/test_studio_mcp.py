"""Exercise real SDK stdio transport without network, models or production data."""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
except ModuleNotFoundError:
    HAS_MCP=False
else:
    HAS_MCP=True

from studio_projects import ProjectLedger


@unittest.skipUnless(HAS_MCP,"MCP SDK not installed")
class StudioMCPTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_stdio_roles_and_shared_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/"studio.db"
            ledger=ProjectLedger(db)
            pid=ledger.create_project("Test project")
            script=Path(__file__).parent/"mcp_servers"/"family_studio_server.py"
            for actor,role in [("aion","discussion"),("connor","manager")]:
                params=StdioServerParameters(command=sys.executable,
                    args=[str(script),"--db",str(db),"--actor",actor,
                          "--members","aion","connor","--role",role])
                async with stdio_client(params) as (reader,writer):
                    async with ClientSession(reader,writer) as session:
                        await asyncio.wait_for(session.initialize(),15)
                        names={t.name for t in (await session.list_tools()).tools}
                        self.assertEqual(names,{"list_projects","read_project","add_note"} |
                            ({"create_project","create_task","update_task"} if role=="manager" else set()))
                        reply=await session.call_tool("read_project",{"project_id":pid})
                        self.assertFalse(reply.isError)
                        reply=await session.call_tool("add_note",{"project_id":pid,"kind":"handoff","body":"Test note"})
                        self.assertFalse(reply.isError)
                        if role=="discussion":
                            reply=await session.call_tool("create_task",{"project_id":pid,"title":"No","owner":"aion"})
                            self.assertTrue(reply.isError)
                        else:
                            reply=await session.call_tool("create_task",{"project_id":pid,"title":"Yes","owner":"connor"})
                            self.assertFalse(reply.isError)
            project=ledger.project(pid)
            self.assertEqual([n["author"] for n in project["notes"]],["aion","connor"])
            self.assertEqual([t["title"] for t in project["tasks"]],["Yes"])

    async def test_notebooks_across_clients_and_actor_isolation(self):
        from studio_notebook import Notebook
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/"studio.db"
            ledger=ProjectLedger(db)
            script=Path(__file__).parent/"mcp_servers"/"family_studio_server.py"
            page_id=None
            for actor in ("connor","aion","connor"):
                params=StdioServerParameters(command=sys.executable,
                    args=[str(script),"--db",str(db),"--actor",actor,
                          "--members","aion","connor","--notebook"])
                async with stdio_client(params) as (reader,writer):
                    async with ClientSession(reader,writer) as session:
                        await asyncio.wait_for(session.initialize(),15)
                        names={t.name for t in (await session.list_tools()).tools}
                        self.assertTrue({"work_notes_list","work_notes_read","work_notes_create",
                                         "work_notes_edit","work_notes_archive"} <= names)
                        if page_id is None:
                            reply=await session.call_tool("work_notes_create",{"title":"Plan","body":"Try A"})
                            self.assertFalse(reply.isError)
                            page_id=Notebook(ledger,"connor").list()[0]["id"]
                            self.assertEqual(Notebook(ledger,"connor").read(page_id)["body"],"Try A")
                        elif actor=="aion":
                            reply=await session.call_tool("work_notes_read",{"page_id":page_id})
                            self.assertTrue(reply.isError)
                            reply=await session.call_tool("work_notes_edit",{"page_id":page_id,
                                "revision":0,"old_text":"A","new_text":"B"})
                            self.assertTrue(reply.isError)
                        else:
                            # Simulate an in-app edit between two MCP sessions.
                            Notebook(ledger,"connor").edit(page_id,0,"A","C")
                            reply=await session.call_tool("work_notes_edit",{"page_id":page_id,
                                "revision":0,"old_text":"A","new_text":"B"})
                            self.assertTrue(reply.isError)
                            reply=await session.call_tool("work_notes_edit",{"page_id":page_id,
                                "revision":1,"old_text":"C","new_text":"D"})
                            self.assertFalse(reply.isError)
            self.assertEqual(Notebook(ledger,"connor").read(page_id)["body"],"Try D")
            self.assertEqual(Notebook(ledger,"aion").list(),[])
