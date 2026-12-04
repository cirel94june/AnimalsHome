from pathlib import Path
import pytest

pw=pytest.importorskip("playwright.sync_api")
ROOT=Path(__file__).parent/"static"

def test_owner_mobile_grant_policy_pause_and_actor_isolation():
    html=(ROOT/"tg-shared-library.html").read_text()
    css=(ROOT/"tg-shared-library.css").read_text()
    js=(ROOT/"tg-shared-library.js").read_text()
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/tg-shared-library.css">','').replace('<script src="/static/tg-shared-library.js" defer></script>',''))
        page.add_style_tag(content=css)
        page.add_script_tag(content="""
        window.posts=[]; window.calls=[]; window.stores={};
        const fresh=actor=>({actor,models:[
          {model_key:"Gemini-fixture",model:"gemini-fixture",route_name:"<img src=x onerror=alert(1)>",protocol:"openai",kind:"relay",status:"not_granted",revision:"",ticket:"ticket-"+actor},
          ...(actor==="connor"?[{model_key:"Codex-Fixture",model:"gpt-fixture",kind:"sdk",status:"sdk_pending",revision:"",ticket:null}]:[])
        ],policy:null,policy_valid:false,usage:[],limits:{hourly:60,daily:300,input_bytes:262144,output_tokens:8192},live_execution:false});
        window.fetch=async (url,options)=>{
          window.calls.push({url,method:options.method||"GET",header:options.headers["X-AH-Request"]});
          if(options.method==="POST"){
            const d=JSON.parse(options.body);window.posts.push(d);const s=window.stores[d.actor];const m=s.models[0];
            if(d.action==="grant"){m.status="granted";m.revision="grant-rev";}
            if(d.action==="policy"){s.policy={...d,revision:"policy-rev",enabled:1};s.policy_valid=true;}
            if(d.action==="pause"){s.policy.enabled=0;s.policy.revision="paused-rev";}
            if(d.action==="revoke"){m.status="not_granted";m.revision="revoked";s.policy_valid=false;}
            return {ok:true,json:async()=>({ok:true,live_execution:false})};
          }
          const actor=url.split("actor=")[1];const s=window.stores[actor]||=fresh(actor);
          return {ok:true,json:async()=>structuredClone(s)};
        };
        """)
        page.add_script_tag(content=js)
        page.get_by_text("SDK 尚未接入").wait_for()
        assert page.locator("#models img").count()==0
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert page.get_by_role("button",name="保存固定线路与限额").is_disabled()
        page.once("dialog",lambda d:d.dismiss())
        page.get_by_role("button",name="允许共享").click()
        assert page.evaluate("window.posts.length")==0
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="允许共享").click()
        page.get_by_text("已授权",exact=True).wait_for()
        page.locator("#selected-model").select_option("1")
        page.locator("#hourly").fill("4")
        page.locator("#daily").fill("20")
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="保存固定线路与限额").click()
        page.get_by_text("已保存固定线路准备策略").wait_for()
        assert page.evaluate("window.posts[1].grant_revision")== "grant-rev"
        assert page.evaluate("window.posts[1].actor")=="connor"
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="暂停共享策略").click()
        page.get_by_text("已暂停共享策略").wait_for()
        page.get_by_role("button",name="🦜 狗蛋").click()
        page.get_by_text("尚未设置共享策略").wait_for()
        assert page.get_by_text("SDK 尚未接入").count()==0
        assert page.get_by_role("button",name="允许共享").count()==1
        page.get_by_role("button",name="🦊 狐狸").click()
        page.get_by_text("已暂停共享策略").wait_for()
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="撤销授权").click()
        page.get_by_role("button",name="允许共享").wait_for()
        assert page.get_by_role("button",name="保存固定线路与限额").is_disabled()
        assert page.evaluate("window.calls.every(x=>x.header==='1' && x.url.startsWith('/api/tg-shared-library'))")
        assert not errors,errors
        browser.close()
