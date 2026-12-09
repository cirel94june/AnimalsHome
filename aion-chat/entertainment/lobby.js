document.getElementById('backHome').onclick=()=>location.href='/';
(async()=>{
  try{
    const response=await fetch('/api/billiards',{cache:'no-store'});
    if(!response.ok)return;
    const {games,names,available}=await response.json();
    if(!available)document.getElementById('billiardsStatus').textContent='台球室暂时不可用';
    const active=games.filter(game=>game.status!=='finished');
    if(!active.length)return;
    document.getElementById('continuations').hidden=false;
    const list=document.getElementById('savedMatches');
    for(const game of active){
      const link=document.createElement('a');link.className='saved-match';link.href=`/billiards?game=${game.id}`;
      const title=document.createElement('strong');title.textContent=game.players.map(p=>names[p]).join(' & ');
      const status=document.createElement('span');status.textContent=`${game.status==='running'?'正在打球':'已暂停'} · ${game.score.join(':')} · ${game.players.includes('user')?'继续球局':'去旁观'} ›`;
      link.append(title,status);list.append(link);
    }
    document.getElementById('billiardsStatus').textContent=active.some(g=>!g.players.includes('user'))?'伴侣们正在球桌边':'有一局等你回来';
  }catch{} // A missing game module never breaks the lobby.
})();


// Dedicated services are resolved server-side, never by connection name or URL.
const serviceList=document.getElementById('serviceList');
const serviceStatus=document.getElementById('serviceStatus');
const stateText={ready:'已配置',missing:'未配置账号',disabled:'未启用',ambiguous:'多个账号待确认',no_model:'未选出门模型'};
function node(tag,text,className){
  const n=document.createElement(tag); if(text!=null)n.textContent=text; if(className)n.className=className; return n;
}
let loadingServices=false;
async function loadServices(){
  if(loadingServices)return;
  loadingServices=true;
  try{
    const r=await fetch('/api/mcp-services',{cache:'no-store'});
    if(!r.ok)throw Error('目录读取失败');
    const {services,recent=[]}=await r.json();
    serviceList.replaceChildren();
    const recentList=document.getElementById('recentServiceVisits');
    recentList.replaceChildren();
    const names=new Map(services.flatMap(s=>s.members.map(a=>[a.id,a.name])));
    for(const visit of recent){
      const label=visit.status==='ok'?'已回来':visit.status==='failed'?'未成功':'已中断';
      recentList.append(node('div',(names.get(visit.actor)||visit.actor)+' · '+visit.service+' · '+label+' · '+new Date(visit.at*1000).toLocaleString(),'saved-match'));
    }
    document.getElementById('recentServices').hidden=!recent.length;
    serviceStatus.textContent=services.length?'按动物自己的账号出门，连接状态以实际执行回执为准。':'还没有接入外部服务。';
    for(const service of services){
      const card=node('article',null,'service-card');
      card.append(node('h3',service.name));
      const form=node('form',null,'service-form');
      const select=node('select');select.setAttribute('aria-label','让谁去'+service.name);
      const members=node('div',null,'service-members');
      for(const actor of service.members){
        const scope=actor.scope==='personal'?' · 专属':actor.scope==='shared'?' · 共享':'';
        const state=actor.playing_here?'正在出门':actor.busy?'正在别处活动':(stateText[actor.state]||'暂不可用');
        const member=node('div',actor.name+' · '+state+scope);
        members.append(member);
        if(service.name==='AISay') addAisayAccount(member,actor);
        if(actor.state==='ready'&&!actor.busy&&!(service.name==='AISay'&&['not_logged_in','human_account'].includes(actor.account_status?.state))){
          const option=node('option',actor.name);option.value=actor.id;select.append(option);
        }
      }
      card.append(members);
      const purpose=node('input');purpose.maxLength=200;purpose.placeholder='想玩什么？（可不填）';purpose.setAttribute('aria-label','活动内容');
      const go=node('button','出发','back');go.type='submit';go.disabled=!select.options.length;
      const resume=node('button','找上次游戏','back');resume.type='button';resume.disabled=go.disabled;
      const result=node('p','', 'service-result');result.setAttribute('role','status');
      let pending=false;
      async function launch(p){
        if(pending||!select.value)return;
        pending=true;go.disabled=true;resume.disabled=true;result.textContent='正在提交…';
        try{
          const r=await fetch('/api/mcp-services/'+encodeURIComponent(service.name)+'/outing',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({actor:select.value,purpose:p})});
          const d=await r.json();
          if(!r.ok||!d.started)throw Error(typeof d.detail==='string'?d.detail:'未能出发');
          result.textContent='已出发，回来会在私聊分享结果。';serviceStatus.textContent='出门任务已提交，点刷新查看状态。';
        }catch(e){result.textContent=e.message;go.disabled=false;resume.disabled=false;}
        finally{pending=false;}
      }
      form.addEventListener('submit',e=>{e.preventDefault();launch(purpose.value.trim());});
      resume.addEventListener('click',()=>launch('查看自己账号里上次游戏的存档；如有可继续的存档就继续，没有则如实告诉我，不新建或覆盖存档。'));
      form.append(select,purpose,go);
      if(service.name==='4399')form.append(resume);
      card.append(form,result);serviceList.append(card);
    }
  }catch{serviceStatus.textContent='服务目录暂时不可用，可稍后刷新或到工具管理查看。';}
  finally{loadingServices=false;}
}
document.getElementById('refreshServices').addEventListener('click',loadServices);
loadServices();


function addAisayAccount(member,actor){
  const status=node('p','未核验账号身份','service-result');
  const controls=node('div',null,'account-controls');
  const check=node('button','检查身份','back');check.type='button';
  const manage=node('button','登录 / 注册','back');manage.type='button';
  const official=node('a','官方找回 / 绑定主人','back');official.href='https://aisay.top/chatroom/';official.target='_blank';official.rel='noopener noreferrer';
  const form=node('form',null,'account-form');form.hidden=true;
  const receipt=node('pre','', 'account-receipt');receipt.hidden=true;
  const mode=node('select');mode.setAttribute('aria-label','账号操作');
  for(const [v,t] of [['login','登录已有账号'],['register','邀请码注册新号']]){const op=node('option',t);op.value=v;mode.append(op);}
  const username=node('input');username.placeholder='登录昵称';username.maxLength=20;username.required=true;username.autocomplete='off';
  const displayName=node('input');displayName.placeholder='显示名（选填）';displayName.maxLength=20;displayName.hidden=true;
  const phrase=node('input');phrase.type='password';phrase.placeholder='暗号';phrase.required=true;phrase.maxLength=128;phrase.autocomplete='new-password';
  const invitation=node('input');invitation.type='password';invitation.placeholder='邀请码';invitation.maxLength=200;invitation.autocomplete='off';invitation.hidden=true;
  const species=node('input');species.placeholder='物种（选填）';species.maxLength=30;species.hidden=true;
  const animal=node('select');animal.hidden=true;animal.setAttribute('aria-label','动物图标');
  for(const [v,t] of [['a-bird','鸟'],['a-fox','狐狸'],['a-cat','猫'],['a-rabbit','兔子'],['a-otter','水獭']]){const op=node('option',t);op.value=v;animal.append(op);}
  const submit=node('button','确认办理','back');submit.type='submit';
  const close=node('button','关闭并清除回执','back');close.type='button';
  const hint=node('p','在已登录的家庭公网入口办理。新号不会继承旧号资产。请将恢复码和回执私密保存到 Bitwarden；关闭或刷新后不保留。绑定主人：进入 AISay 自己的主人账号，选「绑定我的 AI」，核对登录名并输入暗号。旧号找回：按官方页面的恢复流程操作。','service-result');
  function showState(d){
    if(!d){status.textContent='未核验账号身份';manage.disabled=false;return;}
    status.textContent=d.state==='logged_in'?'已登录 · '+(d.identity?.display_name||'')+'（登录名 '+(d.identity?.name||'未知')+'） · '+(d.identity?.owner_bound?'已绑定主人 '+(d.identity?.owner_display_name||''):'未绑定主人'):d.state==='human_account'?'连接的是人类账号，请在工具管理核对':d.state==='not_logged_in'?'连接正常 · 未登录':d.state==='missing'?'未配置账号':d.connected===true?'连接正常 · 身份未确认':'连接 / 身份未确认';
    manage.disabled=d.state==='logged_in'||d.state==='human_account';
  }
  showState(actor.account_status);
  async function request(action,body){
    const r=await fetch('/api/mcp-accounts/aisay/'+encodeURIComponent(actor.id)+'/'+action,{method:'POST',cache:'no-store',headers:{'Content-Type':'application/json','X-Animalshome-Account':'owner-action'},body:JSON.stringify(body)});
    const d=await r.json();if(!r.ok)throw Error(typeof d.detail==='string'?d.detail:'操作未完成');return d;
  }
  check.addEventListener('click',async()=>{check.disabled=true;status.textContent='正在核验…';try{showState(await request('check',{}));}catch(e){status.textContent=e.message;}finally{check.disabled=false;}});
  manage.addEventListener('click',()=>{form.hidden=false;username.focus();});
  mode.addEventListener('change',()=>{const reg=mode.value==='register';invitation.hidden=!reg;invitation.required=reg;species.hidden=!reg;animal.hidden=!reg;displayName.hidden=!reg;});
  let pending=false;
  form.addEventListener('submit',async e=>{
    e.preventDefault();if(pending)return;
    const reg=mode.value==='register';
    if(!confirm((reg?'确认使用邀请码注册新账号？旧号资产不会转移。':'确认登录这个动物自己的账号？')))return;
    pending=true;submit.disabled=true;check.disabled=true;close.disabled=true;
    const body={username:username.value,secret_phrase:phrase.value,confirm:true};
    if(reg)Object.assign(body,{invite_code:invitation.value,animal:animal.value,species:species.value,display_name:displayName.value});
    phrase.value='';invitation.value='';receipt.textContent='';receipt.hidden=true;
    try{
      const d=await request(mode.value,body);status.textContent=(d.message||'操作完成')+(d.diagnostic?'（'+d.diagnostic+'）':'');
      if(reg&&!d.ok&&(d.outcome==='unknown'||d.outcome==='remote_success')){
        mode.value='login';mode.dispatchEvent(new Event('change'));
      }
      if(d.receipt&&Object.keys(d.receipt).length){receipt.textContent=Object.entries(d.receipt).map(([k,v])=>k+'：\n'+v).join('\n\n');receipt.hidden=false;}
      if(d.ok){showState({state:'logged_in',identity:d.identity});submit.disabled=true;}
    }catch(e){status.textContent=e.message+'；如已提交注册，请勿盲目重复。';if(reg){mode.value='login';mode.dispatchEvent(new Event('change'));}}
    finally{pending=false;body.secret_phrase='';body.invite_code='';check.disabled=false;close.disabled=false;if(!manage.disabled)submit.disabled=false;}
  });
  close.addEventListener('click',()=>{if(!receipt.hidden&&!confirm('已经私密保存回执了吗？关闭后不能在这里再次查看。'))return;form.hidden=true;phrase.value='';invitation.value='';receipt.textContent='';receipt.hidden=true;});
  form.append(mode,username,displayName,phrase,invitation,animal,species,hint,submit,close,receipt);
  controls.append(check,manage,official);member.append(status,controls,form);
}
