(function () {
  'use strict';
  const panel=document.getElementById('model-panel'), toggle=document.getElementById('model-toggle');
  const cards=document.getElementById('model-cards'), status=document.getElementById('model-status');
  const names={aion:'小克',connor:'狐狸',ai3:'狗蛋'};
  let loading=false;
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
      const state=el('p',!b.seen_at?'尚未接入':b.applied_revision===b.revision?'BOT 已接收 · 未做付费测试':'已保存，等待 BOT 接收');
      const stamp=el('p',b.seen_at?'最近联系：'+new Date(b.seen_at*1000).toLocaleString():'');
      const selected=el('select');selected.setAttribute('aria-label',title.textContent+'的模型');
      const choices=[['default','', '恢复原主用/备用机制']];
      for(const slot of ['primary','backup']){
        for(const model of (b.inventory[slot]||[])) choices.push([slot,model,(slot==='primary'?'主用 · ':'备用 · ')+model]);
      }
      if(!choices.some(c=>c[0]===b.route&&c[1]===b.model))choices.push([b.route,b.model,'当前选择已不在 BOT 列表：'+b.model]);
      choices.forEach((c,i)=>{const o=el('option',c[2]);o.value=String(i);o.selected=c[0]===b.route&&c[1]===b.model;selected.appendChild(o);});
      const save=el('button','保存模型');save.type='button';save.disabled=!b.seen_at;selected.disabled=!b.seen_at;
      save.onclick=async()=>{
        const [route,model]=choices[Number(selected.value)];
        save.disabled=true;selected.disabled=true;
        try{
          await request('/api/tg-group/model-control',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({actor:b.actor,route,model,revision:b.revision})});
          await refresh();status.textContent='已保存，等 BOT 下次读取。';
        }catch(e){status.textContent=e.message;save.disabled=false;selected.disabled=false;}
      };
      card.append(title,state,stamp,selected,save);cards.appendChild(card);
    }
  }
  async function refresh(){
    if(loading)return;
    loading=true;status.textContent='读取中…';
    try{const d=await request('/api/tg-group/model-control');render(d.bots);status.textContent='';}
    catch(e){status.textContent=e.message;}
    finally{loading=false;}
  }
  toggle.onclick=()=>{panel.hidden=!panel.hidden;toggle.setAttribute('aria-expanded',String(!panel.hidden));if(!panel.hidden)refresh();};
  document.getElementById('model-refresh').onclick=refresh;
})();
