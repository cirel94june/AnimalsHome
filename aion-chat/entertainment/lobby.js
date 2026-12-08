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
const stateText={ready:'可出门（已配置）',missing:'未配置账号',disabled:'未启用',ambiguous:'多个账号待确认',no_model:'未选出门模型'};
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
        members.append(node('div',actor.name+' · '+state+scope));
        if(actor.state==='ready'&&!actor.busy){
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
