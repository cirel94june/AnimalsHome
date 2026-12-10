(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const names = {connor:"狐狸",aion:"小克",ai3:"狗蛋"};
  const labels = {granted:"已授权",not_granted:"未授权",identity_changed:"线路已变更，需重新授权",unavailable:"线路已移除或不可共享",sdk_pending:"SDK 尚未接入"};
  const outcomes = {reserved:"待发出",running:"执行中／待确认",completed:"完成",failed:"失败",cancelled:"取消",timeout:"超时",not_sent:"未发出",uncertain:"中断，结果及扣费未确认"};
  let actor="connor", state=null, busy=false, loading=false, sequence=0;
  function el(tag,text,cls){
    const node=document.createElement(tag);
    if(text!==undefined)node.textContent=String(text);
    if(cls)node.className=cls;
    return node;
  }
  function status(text){$("status").textContent=text;}
  function lock(){
    $("refresh").disabled=busy||loading;
    $("actors").querySelectorAll("button").forEach(b=>b.disabled=busy);
    document.querySelectorAll("section button,section input,section select").forEach(b=>{
      b.disabled=busy||loading||!state||b.dataset.disabled==="1";
    });
  }
  async function request(url,options={}){
    const response=await fetch(url,{...options,credentials:"same-origin",cache:"no-store",
      headers:{"X-AH-Request":"1",...(options.headers||{})}});
    if(!response.ok)throw Error(response.status===403?"需要主人登录":response.status===409?"记录已变化或不合规，请刷新核对":"读取或保存未确认");
    return response.json();
  }
  async function refresh(){
    const generation=++sequence, target=actor;
    loading=true;state=null;render();status("读取中…");
    try{
      const data=await request("/api/tg-shared-library?actor="+encodeURIComponent(target));
      if(generation!==sequence)return false;
      if(data.actor!==target||!Array.isArray(data.models)||!data.limits)throw Error("返回格式异常");
      state=data;loading=false;render();status("");return true;
    }catch(error){
      if(generation!==sequence)return false;
      state=null;loading=false;render();status(error.message||"读取失败");return false;
    }
  }
  async function save(data,prompt){
    if(busy||loading||!state||data.actor!==actor)return;
    if(!window.confirm(prompt))return;
    busy=true;lock();
    try{
      await request("/api/tg-shared-library",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
      const ok=await refresh();
      status(ok?"已保存配置；未发送推理请求。":"已提交，但刷新失败；请刷新确认，不要重复保存。");
    }catch(error){
      state=null;render();status(error.message+"。请刷新确认，不会自动重试。");
    }finally{busy=false;lock();}
  }
  function action(text,fn,primary=false,disabled=false){
    const button=el("button",text,primary?"primary":"");
    button.type="button";button.onclick=fn;
    if(disabled)button.dataset.disabled="1";
    return button;
  }
  function renderModels(){
    const area=$("models");area.replaceChildren();
    if(!state)return;
    const q=$("search").value.trim().toLowerCase();
    const rows=state.models.filter(m=>[m.model_key,m.model,m.route_name,m.protocol].join(" ").toLowerCase().includes(q));
    if(!rows.length)area.append(el("p","没有符合条件的口粮。","muted"));
    rows.forEach(m=>{
      const card=el("div",undefined,"model");
      card.append(el("strong",m.model_key),el("p",[m.route_name,m.model,m.protocol].filter(Boolean).join(" · "),"muted"));
      const line=el("div",undefined,"line");
      line.append(el("span",labels[m.status]||"未知"));
      if(m.ticket&&m.status!=="granted"){
        line.append(action(m.status==="identity_changed"?"重新授权":"允许共享",()=>save(
          {action:"grant",actor,model_key:m.model_key,revision:m.revision,ticket:m.ticket},
          "允许 "+names[actor]+" 的 TG 使用 "+m.model_key+"？仅登记授权，不启用实际调用。")));
      }
      if(m.revision&&["granted","identity_changed","unavailable","sdk_pending"].includes(m.status)){
        line.append(action("撤销授权",()=>save({action:"revoke",actor,model_key:m.model_key,revision:m.revision},
          "撤销 "+names[actor]+" 对 "+m.model_key+" 的共享授权？未发出的请求将被拒绝。")));
      }
      card.append(line);area.append(card);
    });
  }
  function renderPolicy(){
    const area=$("policy");area.replaceChildren();
    const notice=$("runtime-notice");
    if(!state){notice.textContent="共享状态尚未确认。首版仅支持主人 TG 私聊文字。";return;}
    const p=state.policy, limits=state.limits;
    const ready=state.server_state==="ready";
    notice.textContent=(ready?"家庭共享入口已启用；BOT 是否已接入仍需实际请求确认。":state.server_state==="not_configured"?"家庭共享配置不完整，实际调用不可用。":"准备模式 · 家庭共享入口未启用。")+" 首版仅支持主人 TG 私聊文字；群聊及后台任务保持原线路。";
    area.append(el("p",p?(p.enabled?(state.policy_valid?(ready?"已保存固定线路":"已保存固定线路准备策略"):"旧授权已失效，策略不可用"):"已暂停共享策略"):"尚未设置共享策略"));
    if(state.live_execution===true){
      const receipt=state.current_receipt;
      area.append(el("p",receipt?"当前选择最近一次家庭执行："+(outcomes[receipt.status]||"未知")+"（不代表 Telegram 已送达）":"等待当前选择的第一条 TG 请求","muted"));
    }
    if(p)area.append(el("p","已保存模型："+p.model_key,"muted"));
    const rows=state.models.filter(m=>m.status==="granted"&&m.kind==="relay");
    const select=el("select");select.id="selected-model";select.setAttribute("aria-label","固定共享模型");
    const empty=el("option","请选择已授权口粮");empty.value="";select.append(empty);
    rows.forEach((m,i)=>{const option=el("option",m.model_key+" · "+m.route_name);option.value=String(i+1);select.append(option);});
    if(p&&state.policy_valid){const i=rows.findIndex(m=>m.model_key===p.model_key);if(i>=0)select.value=String(i+1);}
    const modelLabel=el("label","TG 口粮");modelLabel.htmlFor=select.id;
    area.append(modelLabel,select);
    area.append(el("p","防止异常消耗 · 防重复请求、不自动重发、不自动换粮","protection"));
    const advanced=el("details",undefined,"advanced");
    advanced.append(el("summary","高级调用设置"));
    const fields=el("div",undefined,"fields"), inputs={};
    const specs=[["hourly","每小时次数",limits.hourly,20],["daily","每24小时次数",limits.daily,100],
      ["input_bytes","单次输入字节上限",limits.input_bytes,Math.min(limits.input_bytes,128*1024)],
      ["output_tokens","单次输出 Token 上限",limits.output_tokens,Math.min(limits.output_tokens,4096)]];
    specs.forEach(([key,label,max,def])=>{
      const box=el("div"), lab=el("label",label), input=el("input");
      input.type="number";input.min="1";input.max=String(max);input.step="1";input.id=key;
      input.value=String(p?p[key]:Math.min(def,max));lab.htmlFor=key;box.append(lab,input);fields.append(box);inputs[key]=input;
    });
    advanced.append(el("p","一般不需要调整。换粮会沿用已保存的限制；首次选择使用建议值。","muted"),fields,
      el("p","达到限制时会停止新请求；失败和取消也计次数。输入字节限制不是 Token 数，实际费用取决于供应商。","muted"));
    area.append(advanced);
    const buttons=el("div",undefined,"actions");
    buttons.append(action("确认换粮",()=>{
      const m=rows[Number(select.value)-1];
      if(!m){status("请先选择已授权口粮。");return;}
      const data={action:"policy",actor,model_key:m.model_key,grant_revision:m.revision,revision:p?p.revision:""};
      for(const [key,input] of Object.entries(inputs)){
        const n=Number(input.value);
        if(!Number.isInteger(n)||n<1||n>Number(input.max)){advanced.open=true;input.focus();status("请检查高级设置中的限额范围。");return;}
        data[key]=n;
      }
      if(data.daily<data.hourly){advanced.open=true;inputs.daily.focus();status("每24小时次数不能小于每小时次数。");return;}
      save(data,"确认 "+names[actor]+" 的 TG 口粮为 "+m.model_key+"？"+(p?"将保存当前保护设置。":"首次使用建议保护设置。")+(ready?" 下一条符合条件的TG私聊可使用此线路；保存本身不会发送推理请求。":" 目前仅保存准备配置，不会发送推理请求。"));
    },true,!rows.length));
    if(p&&p.enabled)buttons.append(action("暂停共享策略",()=>save({action:"pause",actor,revision:p.revision},"暂停 "+names[actor]+" 的共享策略？未发出的共享请求会停止；TG不会自动恢复旧线路，不会切换家庭模型。")));
    area.append(buttons);
  }
  function renderUsage(){
    const area=$("usage");area.replaceChildren();
    if(!state)return;
    const rows=Array.isArray(state.usage)?state.usage:[];
    if(!rows.length)area.append(el("p","还没有共享调用记录。","muted"));
    rows.forEach(r=>area.append(el("div",[new Date(r.admitted_at*1000).toLocaleString(),r.model_key,outcomes[r.status]||"未知",r.input_bytes+" bytes / "+r.output_tokens+" 请求输出上限"].join(" · "),"usage")));
  }
  function renderLocal(){
    const area=$("local-control");area.replaceChildren();
    if(!state)return;
    const c=state.local_control;
    area.append(el("p","管理 TG 原有线路，不改变家庭共享私聊的固定口粮；共享请求始终不自动换粮。","muted"));
    const states={not_connected:"尚未接入，不能修改",stale:"BOT 最近没有回执，请刷新",pending:"设置已保存，等待 BOT 接收",received:"BOT 已报告接收当前设置，尚不代表调用成功",invalid_selection:"已选模型不再可用，不自动替换"};
    area.append(el("p",states[c?.state]||"尚未接入，不能修改"));
    if(!c||c.state==="not_connected"||!c.inventory)return;
    const choices=[{route:"default",model:"",label:"允许原有自动主备轮换"}];
    for(const slot of ["primary","backup"]){
      for(const m of c.inventory[slot]||[])choices.push({route:slot,model:m,label:"固定 · "+(slot==="primary"?"主线路":"备用线路")+" · "+m});
    }
    const select=el("select");select.id="local-route";select.setAttribute("aria-label","TG 原有线路模式");
    const empty=el("option","请选择模式与模型");empty.value="";select.append(empty);
    choices.forEach((m,i)=>{const o=el("option",m.label);o.value=String(i+1);select.append(o);});
    const current=choices.findIndex(m=>m.route===c.route&&m.model===c.model);
    if(current>=0)select.value=String(current+1);
    else area.append(el("p","已保存固定模型："+c.model+"（当前未报告）","muted"));
    area.append(select,el("p","固定模式只使用一个模型，保留其他配置但不自动切换；自动模式恢复旧主备行为。","muted"));
    if(c.state==="stale")select.dataset.disabled="1";
    area.append(action("保存原有线路模式",()=>{
      const m=choices[Number(select.value)-1];
      if(!m){status("请选择原有线路模式。");return;}
      save({action:"local_route",actor,route:m.route,model:m.model,revision:c.revision},
           "确认 "+names[actor]+"："+m.label+"？仅保存选择，等待 BOT 回执，不发送模型请求。");
    },true,c.state==="stale"));
  }
  function render(){renderPolicy();renderLocal();renderModels();renderUsage();lock();}
  $("actors").querySelectorAll("button").forEach(button=>button.onclick=()=>{
    if(busy||actor===button.dataset.actor)return;
    actor=button.dataset.actor;
    $("actors").querySelectorAll("button").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.actor===actor)));
    $("search").value="";refresh();
  });
  $("refresh").onclick=()=>refresh();
  $("search").oninput=()=>{renderModels();lock();};
  refresh();
})();
