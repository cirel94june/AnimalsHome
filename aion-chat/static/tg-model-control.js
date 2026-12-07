(function () {
  'use strict';
  const panel=document.getElementById('model-panel'), toggle=document.getElementById('model-toggle');
  const cards=document.getElementById('model-cards'), status=document.getElementById('model-status');
  const names={aion:'小克',connor:'狐狸',ai3:'狗蛋'};
  let loading=false,saving=false;
  function el(tag,text){const n=document.createElement(tag);if(text!=null)n.textContent=text;return n;}
  async function request(url,options){
    const res=await fetch(url,{cache:'no-store',...options});
    const data=await res.json();
    if(!res.ok)throw Error(typeof data.detail==='string'?data.detail:'请求失败');
    return data;
  }
  function render(bots){
    cards.replaceChildren();
    for(const b of bots){
      const card=el('section'), title=el('strong',names[b.actor]||b.actor);
      const valid=b.route==='default'||(b.inventory[b.route]||[]).includes(b.model);
      const state=el('p',!b.seen_at?'尚未接入':!valid?'当前固定模型不在最近上报的库存，需手动换粮':b.applied_revision===b.revision?'BOT 已接收 · 未做付费测试':'已保存，等待 BOT 接收');
      const policy=el('p',b.route==='default'?'原有主备机制（可能自动换粮）':'固定线路 · 禁止自动换粮');
      const stamp=el('p',b.seen_at?'最近联系：'+new Date(b.seen_at*1000).toLocaleString():'');
      const selected=el('select');selected.setAttribute('aria-label',title.textContent+'的模型');
      const choices=[['default','', '原有主备机制（允许自动切换）']];
      for(const slot of ['primary','backup']){
        for(const model of (b.inventory[slot]||[])) choices.push([slot,model,(slot==='primary'?'固定主用线路 · ':'固定原备用线路 · ')+model]);
      }
      if(!choices.some(c=>c[0]===b.route&&c[1]===b.model))choices.push([b.route,b.model,'当前选择已不在 BOT 列表：'+b.model]);
      choices.forEach((c,i)=>{const o=el('option',c[2]);o.value=String(i);o.selected=c[0]===b.route&&c[1]===b.model;selected.appendChild(o);});
      const save=el('button','保存模型');save.type='button';selected.disabled=!b.seen_at;
      const canSave=()=>{
        const c=choices[Number(selected.value)];
        return !!b.seen_at && !!c && (c[0]==='default'||(b.inventory[c[0]]||[]).includes(c[1]))
          && (c[0]!==b.route||c[1]!==b.model);
      };
      const updateSave=()=>{save.disabled=saving||loading||!canSave();};
      selected.onchange=updateSave;updateSave();
      save.onclick=async()=>{
        if(saving||loading||!canSave())return;
        const [route,model]=choices[Number(selected.value)];
        const warning=route==='default'?'确认恢复原主备机制？此模式可能自动切换模型并影响缓存。':
          '确认将 '+title.textContent+' 的 TG 聊天固定到 '+model+'？不改变家里模型，不自动换粮。';
        if(!window.confirm(warning))return;
        saving=true;save.disabled=true;selected.disabled=true;
        document.getElementById('model-refresh').disabled=true;
        try{
          await request('/api/tg-group/model-control',{method:'POST',credentials:'same-origin',headers:{'X-AH-Request':'1','Content-Type':'application/json'},
            body:JSON.stringify({actor:b.actor,route,model,revision:b.revision})});
          saving=false;await refresh(true);status.textContent='已保存；等待 BOT 下次读取，不代表已接收。';
        }catch(e){status.textContent=e.message;selected.disabled=false;}
        finally{saving=false;document.getElementById('model-refresh').disabled=false;updateSave();}
      };
      card.append(title,state,policy,stamp,selected,save);cards.appendChild(card);
    }
  }
  async function refresh(afterSave=false){
    if(loading||(saving&&!afterSave))return;
    loading=true;status.textContent='读取中…';
    document.getElementById('model-refresh').disabled=true;
    try{const d=await request('/api/tg-group/model-control');loading=false;render(d.bots);status.textContent='';}
    catch(e){status.textContent=e.message;if(afterSave)throw Error('已提交，但刷新失败；请刷新确认实际状态。');}
    finally{loading=false;document.getElementById('model-refresh').disabled=saving;}
  }
  toggle.onclick=()=>{panel.hidden=!panel.hidden;toggle.setAttribute('aria-expanded',String(!panel.hidden));if(!panel.hidden)refresh();};
  document.getElementById('model-refresh').onclick=()=>refresh();
})();
