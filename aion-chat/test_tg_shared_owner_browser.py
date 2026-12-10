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
            const d=JSON.parse(options.body);window.posts.push(d);const s=window.stores[d.actor];const m=s.models.find(x=>x.model_key===d.model_key);
            if(d.action==="local_route"){s.local_control={...s.local_control,route:d.route,model:d.model,revision:d.revision+1,state:"pending"};}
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
        assert "家庭共享入口未启用" in page.locator("#runtime-notice").inner_text()
        assert page.locator("#models img").count()==0
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert page.get_by_role("button",name="确认换粮").is_disabled()
        page.once("dialog",lambda d:d.dismiss())
        page.get_by_role("button",name="允许共享").click()
        assert page.evaluate("window.posts.length")==0
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="允许共享").click()
        page.get_by_text("已授权",exact=True).wait_for()
        page.locator("#selected-model").select_option("1")
        assert not page.locator("#hourly").is_visible()
        # First use: choose and confirm, no need to open advanced settings.
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="确认换粮").click()
        page.get_by_text("已保存固定线路准备策略").wait_for()
        assert page.evaluate("window.posts[1].hourly")==20
        assert page.evaluate("window.posts[1].daily")==100
        assert page.evaluate("window.posts[1].input_bytes")==131072
        assert page.evaluate("window.posts[1].output_tokens")==4096
        assert not page.locator("#hourly").is_visible()
        page.get_by_text("高级调用设置",exact=True).click()
        assert page.locator("#hourly").is_visible()
        page.locator("#hourly").fill("4")
        page.locator("#daily").fill("20")
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="确认换粮").click()
        page.get_by_text("已保存固定线路准备策略").wait_for()
        assert not page.locator("#hourly").is_visible()
        assert page.locator("#hourly").input_value()=="4"
        assert page.locator("#daily").input_value()=="20"
        assert page.evaluate("window.posts[2].grant_revision")== "grant-rev"
        assert page.evaluate("window.posts[2].actor")=="connor"
        # Switching to a second already-granted route preserves custom limits.
        page.evaluate("""window.stores.connor.models.push({model_key:"Second-fixture",model:"gpt-second",route_name:"Second",protocol:"openai",kind:"relay",status:"granted",revision:"second-grant",ticket:"second-ticket"})""")
        page.get_by_role("button",name="刷新").click()
        page.locator("#selected-model option").nth(2).wait_for(state="attached")
        page.locator("#selected-model").select_option("2")
        assert not page.locator("#hourly").is_visible()
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="确认换粮").click()
        page.get_by_text("已保存模型：Second-fixture").wait_for()
        assert page.evaluate("window.posts[3].model_key")=="Second-fixture"
        assert page.evaluate("window.posts[3].grant_revision")=="second-grant"
        assert page.evaluate("window.posts[3].hourly")==4
        assert page.evaluate("window.posts[3].daily")==20
        page.evaluate("""Object.assign(window.stores.connor,{server_state:"ready",live_execution:true,current_receipt:null})""")
        page.get_by_role("button",name="刷新").click()
        page.get_by_text("等待当前选择的第一条 TG 请求").wait_for()
        assert "仍需实际请求确认" in page.locator("#runtime-notice").inner_text()
        page.evaluate("""window.stores.connor.current_receipt={status:"completed"}""")
        page.get_by_role("button",name="刷新").click()
        page.get_by_text("当前选择最近一次家庭执行：完成（不代表 Telegram 已送达）").wait_for()

        assert not page.locator("#hourly").is_visible()
        # Invalid custom limits reveal advanced settings, no write.
        page.get_by_text("高级调用设置",exact=True).click()
        page.locator("#hourly").fill("21")
        page.get_by_text("高级调用设置",exact=True).click()
        page.get_by_role("button",name="确认换粮").click()
        assert page.locator("#hourly").is_visible()
        assert page.evaluate("window.posts.length")==4
        assert "不能小于" in page.locator("#status").inner_text()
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
        page.get_by_role("button",name="撤销授权").first.click()
        page.get_by_role("button",name="允许共享").wait_for()
        assert not page.get_by_role("button",name="确认换粮").is_disabled()
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="撤销授权").click()
        page.get_by_role("button",name="确认换粮").wait_for()
        assert page.get_by_role("button",name="确认换粮").is_disabled()
        assert page.evaluate("window.calls.every(x=>x.header==='1' && x.url.startsWith('/api/tg-shared-library'))")
        assert page.get_by_text("尚未接入，不能修改").is_visible()
        page.evaluate("""window.stores.connor.local_control={state:"received",route:"default",model:"",revision:0,inventory:{primary:["first","second"],backup:["spare"]}}""")
        page.get_by_role("button",name="刷新").click()
        page.get_by_text("BOT 已报告接收当前设置，尚不代表调用成功").wait_for()
        page.locator("#local-route").select_option("3")
        page.once("dialog",lambda d:d.accept())
        page.get_by_role("button",name="保存原有线路模式").click()
        page.get_by_text("设置已保存，等待 BOT 接收").wait_for()
        assert page.evaluate("window.posts.at(-1).model")=="second"
        assert page.evaluate("window.posts.at(-1).route")=="primary"
        page.evaluate("""window.stores.connor.local_control.state="stale" """)
        page.get_by_role("button",name="刷新").click()
        page.get_by_text("BOT 最近没有回执，请刷新").wait_for()
        assert page.get_by_role("button",name="保存原有线路模式").is_disabled()
        assert not errors,errors
        browser.close()
