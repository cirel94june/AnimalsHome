from io import BytesIO
import base64
from PIL import Image

import ai_providers as ap
from config import normalize_custom_model_routes


def png():
    b=BytesIO()
    Image.new("RGBA",(30,20),(10,20,30,128)).save(b,format="PNG")
    return b.getvalue()


def test_original_bytes_and_optional_formats():
    data=png()
    assert ap._relay_image_data(data,"image/jpeg")== (data,"image/png")
    for fmt in ("jpeg","png"):
        raw,mime=ap._relay_image_data(data,"image/png",fmt)
        assert mime=="image/"+fmt
        im=Image.open(BytesIO(raw))
        assert im.format==fmt.upper() and im.size==(30,20)


def test_model_config_isolated():
    result=normalize_custom_model_routes([{"id":"r","base_url":"https://example.invalid/v1","models":[{"model":"a","image_format":"png"},{"model":"b"},{"model":"c","image_format":"bad"}]}])
    assert result[0]["models"][0]["image_format"]=="png"
    assert all("image_format" not in m for m in result[0]["models"][1:])


def test_image_conversion_only_on_wire(tmp_path,monkeypatch):
    path=tmp_path/"pic.png";raw=png();path.write_bytes(raw)
    monkeypatch.setattr(ap,"_resolve_attachment_path",lambda _:path)
    messages=[{"role":"user","content":"look","attachments":["pic.png"]}]
    result=ap.build_multimodal_messages(messages,image_format="jpeg")
    encoded=result[0]["content"][1]["image_url"]["url"]
    assert encoded.startswith("data:image/jpeg;base64,")
    assert Image.open(BytesIO(base64.b64decode(encoded.split(",",1)[1]))).format=="JPEG"
    assert path.read_bytes()==raw
    path.write_bytes(b"broken")
    result=ap.build_multimodal_messages(messages,image_format="png")
    assert "未传给模型" in result[0]["content"][1]["text"]


def test_recover_explicit_image_rejection_before_reply(tmp_path, monkeypatch):
    import asyncio
    import copy
    from test_relay_provider_errors import FakeAsyncClient, FakeStreamResponse
    path=tmp_path/"pic.png"; path.write_bytes(png())
    monkeypatch.setattr(ap,"_resolve_attachment_path",lambda _:path)
    original=[{"role":"user","content":"历史截图","attachments":["pic.png"]},{"role":"user","content":"继续聊天"}]
    snapshot=copy.deepcopy(original)
    cfg={"base_url":"https://unit-media.example/v1","model":"unit-media","cache_marker":False}
    async def run(status,body,second=None, messages=None):
        responses=[FakeStreamResponse(status_code=status,body=body)]
        if second is not None:
            responses.append(second)
        seen=[]
        class Client(FakeAsyncClient):
            def stream(self,*args,**kw):
                seen.append(copy.deepcopy(kw["json"]))
                return super().stream(*args,**kw)
        monkeypatch.setattr(ap.httpx,"AsyncClient",lambda *a,**k:Client(responses.pop(0)))
        meta={}
        chunks=[c async for c in ap.call_custom_openai(original if messages is None else messages,cfg,meta)]
        return seen,meta,chunks
    ok=lambda:FakeStreamResponse(lines=['data: {"choices":[{"delta":{"content":"文字回复"}}]}','data: [DONE]'])
    detail=b'{"error":{"message":"get file data failed: media conversion requires supported format"}}'
    seen,meta,chunks=asyncio.run(run(500,detail,ok()))
    assert len(seen)==2 and original==snapshot
    assert seen[0]["messages"][0]["content"][1]["type"]=="image_url"
    assert "未传给模型" in seen[1]["messages"][0]["content"]
    assert seen[1]["messages"][1]["content"]=="继续聊天"
    assert meta["image_media_fallback"] and meta["_reply_extra_calls"]==1
    assert "provider_error" not in meta and chunks[-1]=="文字回复"
    assert any("未看到图片" in c for c in chunks if isinstance(c,str))
    seen,meta,chunks=asyncio.run(run(500,detail,FakeStreamResponse(status_code=500,body=detail)))
    assert len(seen)==2 and "provider_error" in meta
    seen,meta,chunks=asyncio.run(run(500,b'generic internal server error'))
    assert len(seen)==1 and not meta.get("image_media_fallback")
    seen,meta,chunks=asyncio.run(run(500,detail,messages=[{"role":"user","content":"hello"}]))
    assert len(seen)==1 and not meta.get("image_media_fallback")
    seen,meta,chunks=asyncio.run(run(429,detail))
    assert len(seen)==1 and not meta.get("image_media_fallback")
