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
      const [data,cardData]=await Promise.all([
        request("/api/tg-shared-library?actor="+encodeURIComponent(target)),
        request("/api/actors").catch(()=>null)
      ]);
      data.homeCard=cardData?.actors?.find(a=>a.id===target)||null;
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
  function modelCard(m,current=false){
    const card=el("div",undefined,"model");
    card.append(el("strong",m.model||m.model_key),
      el("p",[m.model_key,m.route_name,m.protocol].filter(Boolean).join(" · "),"muted"));
    const line=el("div",undefined,"line");
    line.append(el("span",current?"当前固定口粮 · "+(labels[m.status]||"未知"):(labels[m.status]||"未知")));
    if(m.ticket&&m.status!=="granted"){
      line.append(action(m.status==="identity_changed"?"重新授权":"允许共享",()=>save(
        {action:m.kind==="sdk"?"sdk_grant":"grant",actor,model_key:m.model_key,revision:m.revision,ticket:m.ticket},
        "允许 "+names[actor]+" 的 TG 使用 "+(m.model||m.model_key)+"？仅登记授权，不启用实际调用。")));
    }
    if(m.revision&&["granted","identity_changed","unavailable","sdk_pending"].includes(m.status)){
      line.append(action("撤销授权",()=>save({action:"revoke",actor,model_key:m.model_key,revision:m.revision},
        "撤销 "+names[actor]+" 对 "+(m.model||m.model_key)+" 的共享授权？未发出的请求将被拒绝。")));
    }
    if(m.kind==="sdk")card.append(el("p",(m.subscription||"Codex")+" 订阅 · "+(state.sdk_ready?"运行环境已准备":"运行环境尚未就绪"),"muted"));
    card.append(line);return card;
  }
  function renderModels(){
    const currentArea=$("current-model"),area=$("models"),other=$("other-models");
    currentArea.replaceChildren();area.replaceChildren();
    if(!state){other.open=false;return;}
    if(actor==="ai3"&&!state.models.some(m=>m.subscription==="AGY"))currentArea.append(el("p","需要共享 AGY？请先在模型线路的内置订阅模型目录为狗蛋选择具体 AGY 模型，再刷新此页。","muted"));
    const selectedKey=state.policy&&state.policy.model_key;
    const current=state.models.find(m=>m.model_key===selectedKey);
    if(current)currentArea.append(modelCard(current,true));
    else currentArea.append(el("p","还没有固定口粮。先在上方选择已授权口粮。","muted"));
    const q=$("search").value.trim().toLowerCase();
    const rows=state.models.filter(m=>m.model_key!==selectedKey&&
      [m.model_key,m.model,m.route_name,m.protocol].join(" ").toLowerCase().includes(q));
    $("other-summary").textContent="查看其他可共享口粮（"+rows.length+"）";
    if(q)other.open=true;
    if(!rows.length){area.append(el("p",q?"没有符合条件的口粮。":"当前没有其他可共享口粮。","muted"));return;}
    const groups=new Map();
    rows.forEach(m=>{
      const name=m.kind==="sdk"?(m.subscription||"Codex")+" 订阅":(m.route_name||"其他 API 线路");
      if(!groups.has(name))groups.set(name,[]);
      groups.get(name).push(m);
    });
    for(const [name,items] of groups){
      const group=el("details",undefined,"model-group");
      group.open=!!q;
      const summary=el("summary",name+" · "+items.length+" 个模型");
      group.append(summary);
      items.forEach(m=>group.append(modelCard(m,false)));
      area.append(group);
    }
  }
  function renderPrivate(){
    const area=$("private-switch");area.replaceChildren();
    if(!state){area.append(el("p","共享状态尚未确认。","muted"));return;}
    const enabled=state.private_enabled===true,ready=state.live_execution===true;
    area.append(el("p",enabled?(ready?"已开启：已允许主人私聊使用固定口粮；实际接线以调用记录为准。":"开关已开启，但当前口粮或运行环境未就绪。"):
      (ready?"当前关闭。开启后仅影响此成员与你的一对一 TG 私聊。":"先完成本成员的共享接线、口粮授权和换粮。"),enabled?"switch-state":"muted"));
    area.append(action(enabled?"关闭 TG 私聊共享":"开启 TG 私聊共享",()=>save(
      {action:"private_toggle",actor,enabled:!enabled,revision:state.private_revision||""},
      enabled?"关闭 "+names[actor]+" TG 私聊共享？后续主人私聊恢复原来的 TG 模型。":
        "开启 "+names[actor]+" TG 私聊共享？后续主人一对一 TG 图文私聊使用上方固定口粮（图片须所选模型支持视觉）；群聊、后台任务和其他动物不变。"),
      !enabled,!enabled&&!ready));
  }
  function renderGroup(kind,label){
    const area=$(kind+"-switch");area.replaceChildren();
    if(!state){area.append(el("p",label+"共享状态尚未确认。","muted"));return;}
    const enabled=state[kind+"_enabled"]===true,ready=state.live_execution===true;
    const description=enabled?(ready?"已开启，群内成员文字及当轮图片使用上方口粮（图片须模型支持视觉）。":"已开启，当前口粮或运行环境未就绪。"):
      (ready?"已关闭，聊天使用原 TG 线路。":"已关闭。请先授权并选好固定口粮。");
    area.append(el("p",description,enabled?"switch-state":"muted"));
    area.append(action((enabled?"关闭":"开启")+" TG "+label+"共享",()=>save(
      {action:kind+"_toggle",actor,enabled:!enabled,revision:state[kind+"_revision"]||""},
      (enabled?"关闭":"开启")+" "+names[actor]+" TG "+label+"共享？"+
      (enabled?"本群恢复原 TG 线路。":"本群成员的文字及当轮图片回复均可使用固定口粮（图片须模型支持视觉）；消耗共享额度。")+
      "其他开关不变。"),!enabled,!enabled&&!ready));
  }
  function renderPolicy(){
    const area=$("policy");area.replaceChildren();
    const notice=$("runtime-notice");
    if(!state){notice.textContent="共享状态尚未确认。支持主人私聊及已配置大小群的回复。";return;}
    const p=state.policy, limits=state.limits;
    const ready=state.server_state==="ready";
    const selectedReady=ready&&(!(p&&p.kind==="sdk")||state.sdk_ready===true);
    notice.textContent=(ready?"家庭共享入口已启用；BOT 是否已接入仍需实际请求确认。":state.server_state==="not_configured"?"家庭共享配置不完整，实际调用不可用。":"准备模式 · 家庭共享入口未启用。")+" 支持主人私聊及已配置大小群的回复；各开关独立，已开启群聊的成员文字与当轮图片均可共享，图片须所选线路支持视觉；后台任务保留原线路。";
    area.append(el("p",p?(p.enabled?(state.policy_valid?(selectedReady?"已保存固定线路":"已保存固定线路准备策略"):"旧授权已失效，策略不可用"):"已暂停共享策略"):"尚未设置共享策略"));
    if(state.live_execution===true){
      const receipt=state.current_receipt;
      area.append(el("p",receipt?"当前选择最近一次家庭执行："+(outcomes[receipt.status]||"未知")+"（不代表 Telegram 已送达）":"等待当前选择的第一条 TG 请求","muted"));
    }
    const h=state.homeCard;
    area.append(el("p","Home 当前："+(h?.home_model_effective||"未确认"),"muted"));
    if(h)area.append(el("p","Home 后台："+(h.background_model_effective||"未确认 / 未配置"),"muted"));
    if(p)area.append(el("p","TG 独立固定口粮："+p.model_key,"muted"));
    else area.append(el("p","TG 尚未选共享口粮。","muted"));
    if(h?.native_home_selected && p && p.model_key!==h.home_model_effective)
      area.append(el("p","Home 与 TG 不是同一口粮；Home 换粮不会自动改 TG。请选择已授权的 TG 口粮后确认。","protection"));
    if(h?.native_home_selected && h.home_model_effective==="AGY · 订阅自身默认")
      area.append(el("p","AGY 共享须在 Home 内置订阅目录选定具体型号；只选默认不能绑定 TG。","protection"));
    if(p&&p.kind==="sdk"&&!state.sdk_ready)area.append(el("p","订阅已选择，但运行环境未启用；不会自动换回普通线路。","protection"));
    const rows=state.models.filter(m=>m.status==="granted"&&["relay","sdk"].includes(m.kind));
    const select=el("select");select.id="selected-model";select.setAttribute("aria-label","固定共享模型");
    const empty=el("option","请选择已授权口粮");empty.value="";select.append(empty);
    rows.forEach((m,i)=>{const option=el("option",m.model_key+" · "+(m.kind==="sdk"?(m.subscription||"Codex")+" 订阅":m.route_name));option.value=String(i+1);select.append(option);});
    if(p&&state.policy_valid){const i=rows.findIndex(m=>m.model_key===p.model_key);if(i>=0)select.value=String(i+1);}
    const modelLabel=el("label","TG 口粮");modelLabel.htmlFor=select.id;
    area.append(modelLabel,select);
    area.append(el("p","防止异常消耗 · 防重复请求、不自动重发、不自动换粮","protection"));
    const advanced=el("details",undefined,"advanced");
    advanced.append(el("summary","异常保护（一般不用管）"));
    const fields=el("div",undefined,"fields"), inputs={};
    const specs=[["hourly","每小时保护上限",limits.hourly,600],["daily","每24小时保护上限",limits.daily,6000],
      ["input_bytes","单次输入字节上限",limits.input_bytes,Math.min(limits.input_bytes,128*1024)],
      ["output_tokens","单次输出 Token 上限",limits.output_tokens,Math.min(limits.output_tokens,4096)]];
    specs.forEach(([key,label,max,def])=>{
      const box=el("div"), lab=el("label",label), input=el("input");
      input.type="number";input.min="1";input.max=String(max);input.step="1";input.id=key;
      input.value=String(p&&Number.isInteger(p[key])&&p[key]>0?p[key]:Math.min(def,max));lab.htmlFor=key;box.append(lab,input);fields.append(box);inputs[key]=input;
    });
    advanced.append(el("p","只用于异常消耗兜底。换粮沿用已保存的设置，首次选择为高位保护。","muted"),fields,
      el("p","达到限制时会停止新请求；失败和取消也计次数。输入字节限制不是 Token 数，实际费用取决于供应商。","muted"));
    area.append(advanced);
    const sdkHint=el("p","内置订阅仅限制次数、输入大小和运行时间；不承诺输出 Token 硬上限或固定费用。","muted");
    advanced.append(sdkHint);
    function adjustKind(){
      const m=rows[Number(select.value)-1], sdk=m?.kind==="sdk";
      inputs.output_tokens.parentElement.hidden=!!sdk;
      sdkHint.hidden=!sdk;
    }
    select.onchange=adjustKind;adjustKind();
    const buttons=el("div",undefined,"actions");
    buttons.append(action("确认换粮",()=>{
      const m=rows[Number(select.value)-1];
      if(!m){status("请先选择已授权口粮。");return;}
      const data={action:m.kind==="sdk"?"sdk_policy":"policy",actor,model_key:m.model_key,grant_revision:m.revision,revision:p?p.revision:""};
      for(const [key,input] of Object.entries(inputs)){
        if(m.kind==="sdk"&&key==="output_tokens")continue;
        const n=Number(input.value);
        if(!Number.isInteger(n)||n<1||n>Number(input.max)){advanced.open=true;input.focus();status("请检查高级设置中的限额范围。");return;}
        data[key]=n;
      }
      if(data.daily<data.hourly){advanced.open=true;inputs.daily.focus();status("每24小时次数不能小于每小时次数。");return;}
      save(data,"确认 "+names[actor]+" 的 TG 口粮为 "+m.model_key+"？"+(p?"将保存当前保护设置。":"首次使用建议保护设置。")+(ready&&(m.kind!=="sdk"||state.sdk_ready)?" 已开启共享的下一条符合条件的TG回复可使用此线路；保存本身不会发送推理请求。":" 目前仅保存准备配置，不会发送推理请求。"));
    },true,!rows.length));
    if(p&&p.enabled)buttons.append(action("暂停共享策略",()=>save({action:"pause",actor,revision:p.revision},"暂停 "+names[actor]+" 的共享策略？未发出的共享请求会停止；TG不会自动恢复旧线路，不会切换家庭模型。")));
    area.append(buttons);
  }
  function renderUsage(){
    const area=$("usage");area.replaceChildren();
    if(!state)return;
    const rows=Array.isArray(state.usage)?state.usage:[];
    if(!rows.length)area.append(el("p","还没有共享调用记录。","muted"));
    rows.forEach(r=>area.append(el("div",[new Date(r.admitted_at*1000).toLocaleString(),r.model_key,outcomes[r.status]||"未知",r.kind==="sdk"?(r.input_bytes+" bytes · "+(r.reported_usage?"报告用量 "+r.reported_usage.inputTokens+" 输入 / "+r.reported_usage.outputTokens+" 输出 Token":"报告用量未知")):r.input_bytes+" bytes / "+r.output_tokens+" 请求输出上限"].join(" · "),"usage")));
  }
  function render(){renderPolicy();renderPrivate();renderGroup("small_group","小群");renderGroup("big_group","大群");renderModels();renderUsage();lock();}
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
