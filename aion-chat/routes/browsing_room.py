"""Family UI endpoints; protected by the app's existing access middleware."""
import asyncio
import re
from urllib.parse import urlsplit, urljoin

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field, ConfigDict

import browsing_room as room
from link_preview import link_preview_fallback, link_preview_from_html

router=APIRouter(prefix='/api/browsing-room',tags=['browsing-room'])
_manual_pending: set[str]=set()
_tasks: set[asyncio.Task]=set()


class SurfRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    actors: list[str]=Field(min_length=1,max_length=6)
    topic: str=Field(default='',max_length=300)
    material_id: str=Field(default='',max_length=64)


def cached_cover(content: str, title: str, url: str) -> str:
    """Only existing source metadata/photos, never generated or stock covers."""
    if '<meta' in content.lower():
        image=link_preview_from_html(url,content).get('image','')
        if image and not re.search(r'logo|avatar|gravatar|icon|banner',image,re.I):return urljoin(url,image)
    title_words=set(re.findall(r'[a-z]{4,}',title.lower()))
    for alt,image in re.findall(r'!\[([^\]]*)\]\((https?://[^\s)]+)',content):
        if re.search(r'logo|avatar|gravatar|icon|banner|advert|作者|头像|二维码',alt+' '+image,re.I):continue
        if not re.search(r'\.(?:jpe?g|png|webp|avif)(?:$|[?])',image,re.I):continue
        overlap=title_words & set(re.findall(r'[a-z]{4,}',alt.lower()))
        chinese=any(re.fullmatch(r'[\u3400-\u9fff]{4}',alt[i:i+4]) and alt[i:i+4] in title for i in range(max(0,len(alt)-3))) if len(alt)>=4 else False
        if len(overlap)>=2 or chinese:return image
    return ''


async def cover_metadata(store):
    async with store.db() as db:
        rows=await (await db.execute("SELECT id,url,title,content FROM browsing_materials WHERE status='success' ORDER BY read_at DESC LIMIT 40")).fetchall()
    async def one(row):
        image=cached_cover(row['content'],row['title'],row['url'])
        if not image or urlsplit(image).scheme!='https':return None
        try:return row['id'],await asyncio.wait_for(room.public_url(image),2)
        except Exception:return None
    return dict(x for x in await asyncio.gather(*(one(r) for r in rows)) if x)


async def _manual_browse(actor: str, body: SurfRequest):
    import autonomy
    store=None
    try:
        lock=autonomy.idle_autonomy_mgr._locks[actor]
        async with lock:
            store=await room.get_store()
            intent={'topic':body.topic.strip(),'shared_material_id':body.material_id}
            import json
            async def ask(prompt):
                instruction=('用户邀请你一起浏览。兴趣和是否收藏、分享仍由你决定，也可以结束，不必发消息、朋友圈或日记。'
                             '若指定共读材料，可用 read + material_id 复用同一正文；若指定主题，围绕它探索。\n'
                             '这次邀请：'+json.dumps(intent,ensure_ascii=False)+'\n')
                return await autonomy._ask_browser_json(actor,instruction+prompt)
            result=await room.run_session(actor,ask)
            await store.event('',actor,'manual_request',result.outcome,{'reason':'；'.join(result.action_trace[-1:])})
    except asyncio.CancelledError:raise
    except Exception as exc:
        if store:await store.event('',actor,'manual_request','failed',{'reason':room.safe_error(exc)})
    finally:_manual_pending.discard(actor)


@router.post('/surf',status_code=202)
async def surf(body: SurfRequest):
    gate()
    actors=list(dict.fromkeys(body.actors))
    import autonomy
    for actor in actors:
        try:room.actor_check(actor)
        except room.BrowseError as exc:raise HTTPException(422,str(exc)) from None
        if actor in _manual_pending or actor in room.ACTIVE or autonomy.idle_autonomy_mgr._locks[actor].locked():
            raise HTTPException(409,'有成员正在活动，请稍后再邀请')
        if not await room.available_for_autonomy(actor):raise HTTPException(429,'有成员今日浏览次数已满或浏览能力尚未就绪')
    if body.material_id:
        store=await room.get_store()
        try:await store.material(body.material_id)
        except room.BrowseError as exc:raise HTTPException(422,str(exc)) from None
        async with store.db() as db:
            shared=await (await db.execute('SELECT 1 FROM browsing_shares WHERE material_id=?',(body.material_id,))).fetchone()
        if not shared:raise HTTPException(422,'请先将这份材料放入共读书架')
    # No await between final reservation and scheduling: prevent double taps.
    if any(actor in _manual_pending for actor in actors):raise HTTPException(409,'邀请已在进行中')
    _manual_pending.update(actors)
    for actor in actors:
        task=asyncio.create_task(_manual_browse(actor,body));_tasks.add(task);task.add_done_callback(_tasks.discard)
    return {'accepted':actors,'status':'started'}


class ShareLink(BaseModel):
    model_config=ConfigDict(extra='forbid')
    url: str=Field(min_length=1,max_length=2048)
    note: str=Field(default='',max_length=2000)


class RecommendMaterial(BaseModel):
    model_config=ConfigDict(extra='forbid')
    material_id: str=Field(min_length=1,max_length=64)
    recipient: str=Field(min_length=1,max_length=32)
    note: str=Field(default='',max_length=500)


@router.post('/recommend')
async def recommend(body: RecommendMaterial):
    gate()
    try:
        created=await (await room.get_store()).recommend('user',body.recipient,body.material_id,body.note)
        return {'ok':True,'duplicate':not created}
    except room.BrowseError as exc:raise HTTPException(422,str(exc)) from None


class GroupShare(BaseModel):
    model_config=ConfigDict(extra='forbid')
    material_id: str=Field(min_length=1,max_length=64)
    group_id: str=Field(min_length=1,max_length=128)
    note: str=Field(default='',max_length=500)


@router.get('/groups')
async def groups():
    return {"groups":await (await room.get_store()).groups()}


@router.post('/share-group')
async def share_group(body: GroupShare):
    gate()
    try:
        return await room.publish_group_card(await room.get_store(),'user',body.material_id,body.group_id,body.note)
    except room.BrowseError as exc:raise HTTPException(422,str(exc)) from None


class SaveMaterial(BaseModel):
    model_config=ConfigDict(extra='forbid')
    actor: str=Field(min_length=1,max_length=32)
    material_id: str=Field(min_length=1,max_length=64)
    reflection: str=Field(default='',max_length=2000)


def gate():
    if not room.enabled():raise HTTPException(409,'公共浏览室已关闭，未执行联网请求')


@router.get('')
async def state():
    store=await room.get_store()
    snap=await store.snapshot()
    snap.update(enabled=room.enabled(),members=room.roster(),active=list(room.ACTIVE|_manual_pending),limits=await store.settings(),covers=await cover_metadata(store))
    return snap


@router.put('/limits')
async def limits(body: dict):
    try:return await (await room.get_store()).set_settings(body)
    except room.BrowseError as exc:raise HTTPException(422,str(exc)) from None


@router.post('/share')
async def share_link(body: ShareLink):
    gate()
    store=await room.get_store()
    try:
        material=await room.BrowserTools(store).read(body.url)
        gate()
        await store.share('user',material['id'],body.note)
        preview=link_preview_fallback(material['url'])
        preview.update(title=material['title'],description=material['content'][:180])
        return {'ok':True,'material_id':material['id'],'preview':preview}
    except room.BudgetStop as exc:raise HTTPException(429,str(exc)) from None
    except Exception as exc:raise HTTPException(422,room.safe_error(exc)) from None


class ShareCached(BaseModel):
    model_config=ConfigDict(extra='forbid')
    material_id: str=Field(min_length=1,max_length=64)
    note: str=Field(default='',max_length=2000)


@router.post('/share-cached')
async def share_cached(body: ShareCached):
    gate()
    try:
        sid=await (await room.get_store()).share('user',body.material_id,body.note)
        return {'ok':True,'share_id':sid}
    except room.BrowseError as exc:raise HTTPException(422,str(exc)) from None


@router.delete('/favorites/{actor}/{mid}')
async def remove_favorite(actor: str, mid: str):
    # Removal is local housekeeping; no browse/network permission needed.
    return {'ok':True,'removed':await (await room.get_store()).remove_favorite(actor,mid)}


@router.delete('/shares/{share_id}')
async def remove_share(share_id: str):
    return {'ok':True,'removed':await (await room.get_store()).remove_share(share_id)}


class AnnotationCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    version: str=Field(min_length=64,max_length=64)
    quote: str=Field(default='',max_length=500)
    start: int|None=None
    end: int|None=None
    body: str=Field(default='',max_length=1000)
    parent_id: str=Field(default='',max_length=64)


@router.get('/materials/{mid}/annotations')
async def annotations(mid: str):
    from browsing_annotations import listing
    try:return await listing(await room.get_store(),mid)
    except room.BrowseError as exc:raise HTTPException(404,str(exc)) from None


@router.post('/materials/{mid}/annotations')
async def annotate(mid: str, body: AnnotationCreate):
    from browsing_annotations import add
    try:return await add(await room.get_store(),'user',mid,body.version,quote=body.quote,
                         start=body.start,end=body.end,body=body.body,parent_id=body.parent_id)
    except room.BrowseError as exc:raise HTTPException(422,str(exc)) from None


@router.get('/materials/{mid}/screenshot')
async def material_screenshot(mid: str):
    image=await (await room.get_store()).screenshot(mid)
    if image is None:
        raise HTTPException(404,'没有当前版本的网页截图')
    return Response(content=image,media_type='image/jpeg',headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})


@router.get('/materials/{mid}')
async def material(mid: str):
    try:
        from browsing_annotations import version
        store=await room.get_store()
        data=await store.material(mid)
        return {**data,'version':version(data['content']),'has_screenshot':await store.screenshot(mid) is not None}
    except room.BrowseError as exc:raise HTTPException(404,str(exc)) from None


@router.post('/favorites')
async def favorite(body: SaveMaterial):
    gate()
    try:
        room.actor_check(body.actor)
        await (await room.get_store()).save(body.actor,body.material_id,body.reflection)
        return {'ok':True}
    except room.BrowseError as exc:raise HTTPException(422,str(exc)) from None
