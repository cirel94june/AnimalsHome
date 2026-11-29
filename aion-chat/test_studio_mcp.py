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
