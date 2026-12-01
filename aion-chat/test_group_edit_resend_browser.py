"""Exercise real edit UI with an in-memory fake API; never connect to a real room."""
from pathlib import Path
import pytest

pw = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).parent / "static"


def test_edit_resend_mobile():
    js = (ROOT / "chatroom.js").read_text(encoding="utf-8")
    edit = js[js.index("function editChatroomMsg("):js.index("async function regenerateChatroomMsg(")]
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 375, "height": 812}, is_mobile=True, has_touch=True)
        page.route("**/*", lambda route: route.abort())
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_content('<meta name="viewport" content="width=device-width, initial-scale=1"><div data-msg-id="m"><div class="bubble">original</div></div>')
        page.add_style_tag(content=(ROOT / "chatroom.css").read_text(encoding="utf-8"))
        page.add_script_tag(content="""
        const currentRoom={id:'g'};
        const crMessagesById={m:{id:'m',room_id:'g',sender:'user',content:'original',created_at:1},
          n:{id:'n',room_id:'g',sender:'aion',content:'reply',created_at:2}};
        let requests=[], reloads=0, confirms=0, allow=false, isSending=false;
        const crCanEditMessage=()=>true, crRequireModels=()=>true;
        const loadMessages=()=>{reloads++;};
        const toast=()=>{};
        window.confirm=()=>{confirms++;return allow;};
        const _crControl={active:false,retryStop:false,begin:()=>({}),fetch:async(g,url,opts)=>{requests.push({url,body:JSON.parse(opts.body)});return {};},isCurrent:()=>true,finish:()=>{}};
        const crShowGenerationStop=()=>{},crShowGenerationSend=()=>{},endStreamingBubble=()=>{},crRefocusComposerAfterSend=()=>{};
        const removeRowsAfter=()=>{},msgHTML=()=>'<div data-msg-id="m"><div class="bubble"></div></div>';
        const consumeChatroomSSE=async()=>{};
        const API='/fake',chatroomModel='fake',chatroomConnorModel='fake',crTtsEnabled=false,crTtsAionVoice='',crTtsConnorVoice='',crWhisperMode=false;
        """ + edit)
        page.evaluate("editChatroomMsg('m')")
        assert page.locator("textarea").input_value() == "original"
        assert "后续消息会被清除" in page.locator(".edit-resend-note").inner_text()
        page.get_by_role("button", name="保存并重发").click()
        assert page.evaluate("reloads") == 1
        assert page.evaluate("requests.length") == 0
        page.locator("textarea").fill("corrected")
        page.get_by_role("button", name="保存并重发").click()
        assert page.evaluate("confirms") == 1
        assert page.evaluate("requests.length") == 0
        assert page.evaluate("crMessagesById.m.content") == "original"
        page.evaluate("allow=true")
        page.get_by_role("button", name="保存并重发").click()
        assert page.evaluate("requests.length") == 1
        assert page.evaluate("requests[0].body.content") == "corrected"
        assert page.evaluate("requests[0].url") == "/fake/messages/m/edit-resend"
        assert not errors, errors
        browser.close()
