(()=>{"use strict";
const $=id=>document.getElementById(id);
let state="offline",busy=false,resetRequired=false,locked=false;
const reasons={native_service_offline:"独立服务尚未启动，普通口粮不受影响。",native_request_unconfirmed:"结果未确认，可能已提交；不会自动重发。",agent_disabled:"原生 Agent 已关闭。",agent_busy:"狗蛋正在处理另一条请求。",already_claimed:"这条请求已提交过，不会重复发送。",session_reset_required:"此前会话结果未确认，请显式开启新会话。",native_turn_unconfirmed:"原生请求未确认，不会自动重发。",owner_private_required:"仅主人私聊可用。"};
function render(){
 $("state").textContent=state==="enabled"?"Agent 已启用":state==="disabled"?"Agent 已关闭":"专用服务未连接";
 $("detail").textContent=resetRequired?"上次会话未确认，需要主动开启新会话。":busy?"狗蛋正在处理请求。":"原来的普通聊天线路不变。";
 $("enable").disabled=locked||busy||state!=="disabled";
 $("disable").disabled=locked||busy||state!=="enabled";
 $("reset").disabled=locked||busy||state!=="enabled";
 $("refresh").disabled=locked;
 $("text").disabled=$("send").disabled=locked||busy||resetRequired||state!=="enabled";
}
async function request(op,extra={}){
 let response;
 try{response=await fetch("/api/jasper-agent",{method:"POST",headers:{"Content-Type":"application/json","X-AH-Request":"1"},credentials:"same-origin",cache:"no-store",body:JSON.stringify({op,...extra})});}
 catch(e){throw Error("连接未确认，不会自动重发。");}
 let data;try{data=await response.json();}catch(e){throw Error("服务响应未确认，不会自动重发。");}
 if(!response.ok||data.ok!==true)throw Error(reasons[data.detail]||"请求未完成，未自动切换线路。");
 return data;
}
function apply(data){if(data.state)state=data.state;busy=!!data.busy;resetRequired=!!data.reset_required;render();}
function message(text,kind){const p=document.createElement("div");p.className="message "+kind;p.textContent=text;$("messages").append(p);$("messages").scrollTop=$("messages").scrollHeight;}
async function action(op){if(locked)return;locked=true;render();$("feedback").textContent="";
 try{apply(await request(op));if(op==="reset")message("已开启新的原生会话。","");}
 catch(e){$("feedback").textContent=e.message;}finally{locked=false;render();}}
for(const op of ["enable","disable","reset"])$(op).addEventListener("click",()=>action(op));
$("refresh").addEventListener("click",()=>action("status"));
$("turn").addEventListener("submit",async e=>{e.preventDefault();if(locked||busy||resetRequired||state!=="enabled")return;
 const text=$("text").value.trim();if(!text)return;
 const request_id=Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,"0")).join("");
 locked=true;render();$("feedback").textContent="狗蛋正在回应…";message(text,"user");$("text").value="";
 try{const result=await request("turn",{request_id,text});message(result.text,"");$("feedback").textContent="";}
 catch(e){message(e.message,"fail");$("feedback").textContent="请刷新状态后再决定下一步。";}
 finally{locked=false;render();}
});
action("status");
})();
