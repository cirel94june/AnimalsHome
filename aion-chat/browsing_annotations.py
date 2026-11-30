"""Shared reading annotations. All offsets count Unicode code points, not UTF-16 units."""
import hashlib
import time
from uuid import uuid4

from browsing_room import BrowseError, clean_note

MAX_NOTES=200


def version(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


async def current(db, mid):
    row=await (await db.execute("SELECT content FROM browsing_materials WHERE id=? AND status='success'",(mid,))).fetchone()
    if not row:raise BrowseError("材料尚未成功读取")
    return row["content"]


async def listing(store,mid):
    async with store.db() as db:
        content=await current(db,mid)
        v=version(content)
        rows=await (await db.execute("SELECT * FROM browsing_annotations WHERE material_id=? AND version=? ORDER BY created_at,id LIMIT ?",(mid,v,MAX_NOTES))).fetchall()
    return {"version":v,"annotations":[dict(r) for r in rows]}


async def add(store,actor,mid,v,*,quote="",start=None,end=None,body="",parent_id=""):
    """Validate against the current article in the same write transaction.
    AI may supply a unique literal quote instead of numeric offsets.
    A reply must target an existing top-level note of the same article/version.
    """
    if not isinstance(body,str) or len(body)>1000:raise BrowseError("批注最多1000字")
    if not isinstance(quote,str) or len(quote)>500:raise BrowseError("划线最多500字")
    body=clean_note(body,1000)
    async with store.db() as db:
        await db.execute("BEGIN IMMEDIATE")
        content=await current(db,mid)
        if v!=version(content):raise BrowseError("正文版本已变，请重新打开文章")
        if parent_id:
            if not body:raise BrowseError("回复不能为空")
            parent=await (await db.execute("SELECT * FROM browsing_annotations WHERE id=? AND material_id=? AND version=? AND parent_id=''",(parent_id,mid,v))).fetchone()
            if not parent:raise BrowseError("原批注不存在或版本不一致")
            start,end,quote=parent["start_offset"],parent["end_offset"],parent["quote"]
        else:
            if not quote or not quote.strip():raise BrowseError("请选择原文")
            if start is None and end is None:
                start=content.find(quote)
                if start<0 or content.find(quote,start+1)>=0:raise BrowseError("原句不存在或重复，请选择准确位置")
                end=start+len(quote)
            if type(start) is not int or type(end) is not int or not 0<=start<end<=len(content) or content[start:end]!=quote:
                raise BrowseError("所选原句与正文不一致")
        row=await (await db.execute("SELECT id FROM browsing_annotations WHERE material_id=? AND version=? AND actor=? AND start_offset=? AND end_offset=? AND body=? AND parent_id=?",(mid,v,actor,start,end,body,parent_id))).fetchone()
        if row:return {"id":row["id"],"duplicate":True}
        count=(await (await db.execute("SELECT COUNT(*) FROM browsing_annotations WHERE material_id=? AND version=?",(mid,v))).fetchone())[0]
        if count>=MAX_NOTES:raise BrowseError("这篇文章的批注已到上限")
        nid=uuid4().hex
        await db.execute("INSERT INTO browsing_annotations VALUES(?,?,?,?,?,?,?,?,?,?)",(nid,mid,v,actor,start,end,quote,body,parent_id,time.time()))
        await db.commit()
        return {"id":nid,"duplicate":False}
