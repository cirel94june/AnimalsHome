"""State persistence uses only temporary SQLite databases and synthetic messages."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

import aiosqlite
from pydantic import ValidationError
from fastapi import HTTPException
from rich_ui_state import UIStateRequest, save_state, validate_values, StateConflict, StateMissing, StateInvalid
from routes import chat, chatroom

SPEC=json.dumps({"v":1,"title":"Test","children":[{"type":"choice","id":"pick","label":"Pick","options":["A","B"]},{"type":"checkbox","id":"tick","label":"Tick","value":False},{"type":"slider","id":"qty","label":"Qty","min":0,"max":10,"value":3},{"type":"counter","id":"count","label":"Count","value":0}]},separators=(",",":"))
ATT={"type":"rich_ui","v":1,"spec":SPEC}
OTHER={"type":"music","name":"example"}
def req(values, revision=0, spec=SPEC):
    return UIStateRequest(spec=spec,revision=revision,values=values)


class ValidationTests(unittest.TestCase):
    def test_strict_controls(self):
        self.assertEqual(validate_values(SPEC,{"pick":"B","qty":4,"tick":True,"count":3}),{"pick":"B","qty":4,"tick":True,"count":3})
        for v in ({"qty":True},{"qty":11},{"qty":1.0},{"pick":"X"},{"tick":1},{"count":-1},{"x":1},{"pick":{"action":"transfer"}}):
            with self.subTest(v=v),self.assertRaises(StateInvalid):validate_values(SPEC,v)
        with self.assertRaises(ValidationError):req({},True)


class StoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"db.sqlite"
        async with aiosqlite.connect(self.path) as db:
            await db.executescript("""
              CREATE TABLE messages(id TEXT PRIMARY KEY,conv_id TEXT,role TEXT,content TEXT,attachments TEXT);
              CREATE TABLE chatroom_messages(id TEXT PRIMARY KEY,room_id TEXT,sender TEXT,content TEXT,attachments TEXT);
            """)
            atts=json.dumps([OTHER,ATT])
            for role,mid in (("assistant","m"),("user","u")):
                await db.execute("INSERT INTO messages VALUES(?,?,?,?,?)",(mid,"c",role,"original",atts))
            for actor in ("aion","connor","ai3","user","system"):
                await db.execute("INSERT INTO chatroom_messages VALUES(?,?,?,?,?)",(actor,"r",actor,"original",atts))
            await db.commit()
    async def asyncTearDown(self):
        self.tmp.cleanup()
    async def save(self,kind,scope,mid,body):
        async with aiosqlite.connect(self.path) as db:return await save_state(db,kind,scope,mid,body)
    async def read(self,kind,mid):
        table="messages" if kind=="conv" else "chatroom_messages"
        async with aiosqlite.connect(self.path) as db:
            return await (await db.execute(f"SELECT content,attachments FROM {table} WHERE id=?",(mid,))).fetchone()
    async def test_persistence_and_idempotent_retry(self):
        result=await self.save("conv","c","m",req({"qty":7}))
        self.assertEqual(result,{"revision":1,"values":{"qty":7}})
        self.assertEqual(await self.save("conv","c","m",req({"qty":7})),result)
        content,atts=await self.read("conv","m")
        self.assertEqual(content,"original")
        atts=json.loads(atts)
        self.assertEqual(atts[0],OTHER);self.assertEqual(atts[1]["state"],result)
        with self.assertRaises(StateConflict):await self.save("conv","c","m",req({"qty":8}))
        self.assertEqual(await self.save("conv","c","m",req({"qty":8},1)),{"revision":2,"values":{"qty":8}})
    async def test_actor_and_scope_isolation(self):
        for kind,scope,mid in (("conv","other","m"),("conv","c","u"),("room","other","ai3"),("room","r","user"),("room","r","system")):
            with self.subTest(kind=kind,mid=mid),self.assertRaises(StateMissing):await self.save(kind,scope,mid,req({"qty":7}))
        for actor in ("aion","connor","ai3"):
            self.assertEqual((await self.save("room","r",actor,req({"qty":3})))["revision"],1)
        with self.assertRaises(StateConflict):await self.save("conv","c","m",req({"qty":7},spec=SPEC.replace("Test","Other")))
    async def test_simultaneous_devices(self):
        outcomes=await asyncio.gather(self.save("conv","c","m",req({"qty":4})),self.save("conv","c","m",req({"qty":5})),return_exceptions=True)
        self.assertEqual(sum(isinstance(x,StateConflict) for x in outcomes),1)
        self.assertEqual(sum(isinstance(x,dict) for x in outcomes),1)
    async def test_actual_route_errors_and_deleted_interface(self):
        def db():return aiosqlite.connect(self.path)
        with patch.object(chat,"get_db",db),patch.object(chatroom,"get_db",db):
            self.assertEqual(await chat.save_rich_ui_state("c","m",req({"qty":7})),{"state":{"revision":1,"values":{"qty":7}}})
            for scope,mid,body,status in (("other","m",req({"qty":7}),404),("c","u",req({"qty":7}),404),("c","m",req({"qty":6}),409),("c","m",req({"qty":99},1),400)):
                with self.assertRaises(HTTPException) as cm:await chat.save_rich_ui_state(scope,mid,body)
                self.assertEqual(cm.exception.status_code,status)
            self.assertEqual((await chatroom.save_rich_ui_state("r","ai3",req({"tick":True})))["state"]["revision"],1)
            async with db() as conn:
                await conn.execute("UPDATE chatroom_messages SET attachments='[]' WHERE id='ai3'");await conn.commit()
            with self.assertRaises(HTTPException) as cm:await chatroom.save_rich_ui_state("r","ai3",req({"qty":1},1))
            self.assertEqual(cm.exception.status_code,404)

if __name__=="__main__":unittest.main()
