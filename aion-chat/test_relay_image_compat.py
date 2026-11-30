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
