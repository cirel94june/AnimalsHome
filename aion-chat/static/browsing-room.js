/* IB travel-page presentation over the existing browsing engine. */
'use strict';
const $=id=>document.getElementById(id);
const state={data:null,members:[],view:'home',actor:'',tab:'favorites',mode:'pick',shared:'',reading:null};
const labels={finished:'已结束',round_limit:'到限后已结束',time_limit:'到限后已结束',budget_limit:'预算到限',failed:'未完成',interrupted:'已中断',disabled:'已关闭',running:'正在浏览',success:'成功',cached:'复用材料'};
let progressTimer=null;
async function api(path,body,method='POST'){
 const response=await fetch(path,body===undefined?{cache:'no-store',method:method==='DELETE'?'DELETE':'GET'}:{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const data=await response.json();
 if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:'请求没有完成，请稍后再试');
 return data;
}
function el(tag,text,cls){const node=document.createElement(tag);if(text!==undefined)node.textContent=text;if(cls)node.className=cls;return node;}
function button(text,handler,cls='text-btn'){const node=el('button',text,cls);node.type='button';node.onclick=handler;return node;}
function member(id){return state.members.find(x=>x.id===id)||{id,name:id==='user'?'小猫':id,avatar:''};}
function notice(text){$('notice').textContent=text;$('notice').hidden=!text;}
function stamp(value){if(!value)return '';return new Date(value*1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});}
function safeURL(value,sameOriginOnly=false){
 if(!value)return '';
 try{const url=new URL(value,location.origin);if(!['https:','http:'].includes(url.protocol)||url.username||url.password)return '';if(sameOriginOnly&&url.origin!==location.origin)return '';return url.href;}catch{return '';}
}
function portrait(person,cls='avatar'){
 const img=el('img');img.className=cls;img.alt=person.name;img.src=safeURL(person.avatar,true)||'/public/AIIcon.png';img.loading='lazy';return img;
}
function empty(box,text){const p=el('p',undefined,'empty');p.append(el('span','—','empty-mark'),document.createTextNode(text));box.append(p);}
function source(item){try{return new URL(item.url).hostname.replace(/^www\./,'');}catch{return '来源原文';}}
function material(id,fallback={}){return {...(state.data.materials.find(x=>x.id===id)||{}),...fallback,id};}
function statusFor(actor){return state.data.active.includes(actor)?'在外面看看':state.data.sessions.some(x=>x.actor===actor)?'已回到书桌':'在书桌旁';}
function clear(box){box.replaceChildren();}
function article(box,item,{actor='',kind='',text='',time=0,share=true,favorite=false,shareId='',shareNote='',favoriteNote=''}={}){
 const card=el('article',undefined,'journal');card.dataset.material=item.id;
 const cover=state.data.covers?.[item.id];
 if(cover&&safeURL(cover).startsWith('https://')){const img=el('img');img.src=cover;img.alt=item.title||'来源文章配图';img.loading='lazy';img.referrerPolicy='no-referrer';img.onerror=()=>img.remove();card.append(img);}
 const body=el('div',undefined,'body');body.append(el('div',[actor?member(actor).name:'',kind,stamp(time)].filter(Boolean).join(' · '),'meta'));
 body.append(el('h4',item.title||source(item)));
 if(text)body.append(el('p',text,'reflection'));
 if(favoriteNote)body.append(el('p','收藏感想：'+favoriteNote,'reflection'));
 if(shareNote)body.append(el('p','共读留言：'+shareNote,'reflection'));
 const link=el('a',source(item)+' ↗','source');link.href=safeURL(item.url);link.target='_blank';link.rel='noopener noreferrer';body.append(link);
 const actions=el('div',undefined,'card-actions');actions.append(button('读这份材料',()=>read(item.id)));
 if(share)actions.append(button('放入共读',()=>shareExisting(item)));
 actions.append(button('分享到家庭群',()=>openGroupShare(item)));
 actions.append(button('推荐给家人',()=>openRecommendation(item)));
 if(favorite)actions.append(button('取消收藏',()=>removeMaterial('/favorites/'+encodeURIComponent(actor)+'/'+encodeURIComponent(item.id),'取消这条收藏？原文和共读记录会保留。')));
 if(shareId)actions.append(button('移出共读',()=>removeMaterial('/shares/'+encodeURIComponent(shareId),'移出这条共读分享？原文和收藏会保留。')));
 body.append(actions);card.append(body);box.append(card);return card;
}
function mergedDiscoveries(data){
 const map=new Map();
 function entry(row){const key=row.actor+':'+row.material_id;if(!map.has(key))map.set(key,{actor:row.actor,material_id:row.material_id,title:row.title,url:row.url,time:0});return map.get(key);}
 for(const row of data.favorites){const e=entry(row);e.favorite=true;e.favoriteNote=row.reflection;e.time=Math.max(e.time,row.saved_at);}
 for(const row of data.shares){const e=entry(row);if(!e.shareId){e.shareId=row.id;e.shareNote=row.note;}e.time=Math.max(e.time,row.created_at);}
 return [...map.values()].map(e=>({...e,kind:e.favorite&&e.shareId?'收藏 · 共读':e.favorite?'收藏':'主动分享'})).sort((a,b)=>b.time-a.time);
}
async function removeMaterial(path,prompt){
 if(!confirm(prompt))return;
 try{await api('/api/browsing-room'+path,undefined,'DELETE');await load();notice('已移出，原文保留。');}catch(e){notice(e.message);}
}
function renderHome(){
 clear($('members'));
 for(const person of state.members){const b=button('',()=>navigate('desk',person.id),'member');b.append(portrait(person),el('span',person.name,'member-name'),el('span',statusFor(person.id),'member-state'));b.setAttribute('aria-label',person.name+'的书桌');$('members').append(b);}
 clear($('discoveries'));
 const entries=mergedDiscoveries(state.data);let shown=0;
 for(const entry of entries){article($('discoveries'),material(entry.material_id,entry),entry);if(++shown>=12)break;}
 if(!shown)empty($('discoveries'),'还没有新发现。随便看看，不必急着留下什么。');
}
function filters(box,onSelect,selected){clear(box);for(const person of state.members){const b=button('',()=>onSelect(person.id),'member-filter'+(person.id===selected?' on':''));b.append(portrait(person,''),document.createTextNode(person.name));box.append(b);}}
function renderCollections(){
 filters($('collection-members'),id=>{state.actor=id;renderCollections();},state.actor);
 clear($('collection-content'));const rows=state.data.favorites.filter(x=>x.actor===state.actor);
 for(const row of rows)article($('collection-content'),material(row.material_id,row),{actor:row.actor,kind:'收藏',text:row.reflection,time:row.saved_at,favorite:true});
 if(!rows.length)empty($('collection-content'),'这张书桌还没有收藏。');
}
function renderDesk(){
 const person=member(state.actor);clear($('desk-intro'));const about=el('div');about.append(el('h3',person.name+'的书桌'),el('p',statusFor(person.id),'hint'));$('desk-intro').append(portrait(person),about);
 $('desk-tabs').querySelectorAll('button').forEach(x=>x.classList.toggle('on',x.dataset.tab===state.tab));
 const box=$('desk-content');clear(box);let count=0;
 if(state.tab==='favorites')for(const row of state.data.favorites.filter(x=>x.actor===state.actor)){article(box,material(row.material_id,row),{actor:row.actor,kind:'收藏',text:row.reflection,time:row.saved_at,favorite:true});count++;}
 if(state.tab==='shares')for(const row of state.data.shares.filter(x=>x.actor===state.actor)){article(box,material(row.material_id,row),{actor:row.actor,kind:'主动分享',text:row.note,time:row.created_at,shareId:row.id});count++;}
 if(state.tab==='recommendations')for(const row of (state.data.recommendations||[]).filter(x=>x.recipient===state.actor)){article(box,material(row.material_id,row),{actor:row.sender,kind:'给这张书桌的推荐',text:row.note,time:row.created_at});count++;}
 if(state.tab==='history'){
  for(const event of state.data.events.filter(x=>x.actor===state.actor&&['success','cached'].includes(x.status))){
   let data={};try{data=JSON.parse(event.detail);}catch{}
   if(event.kind==='read'&&data.material_id){const item=material(data.material_id);if(!item.url)continue;article(box,item,{actor:state.actor,kind:'浏览过 · 不代表收藏',time:event.created_at});count++;}
   else if(event.kind==='search'){const note=el('div',undefined,'panel history-note');note.append(el('div','搜索过 · '+stamp(event.created_at),'meta'),el('p',data.query||'公开网页搜索'));box.append(note);count++;}
  }
 }
 if(!count)empty(box,state.tab==='recommendations'?'还没有家人的推荐。':state.tab==='history'?'还没有浏览记录。':state.tab==='shares'?'还没有主动分享的材料。':'还没有收藏，不必为了填满书桌而收藏。');
}
function renderShared(){
 const box=$('shared-content');clear(box);
 for(const row of state.data.shares){const item=material(row.material_id,row);const card=article(box,item,{actor:row.actor,kind:'共读材料',text:row.note,time:row.created_at,share:false,shareId:row.id});card.querySelector('.card-actions').append(button('邀请一起读',()=>openSurf(item.id,item.title)));}
 if(!state.data.shares.length)empty(box,'共读书架还是空的。分享一篇你想一起读的文章就好。');
}
// Keep each proven delivery, but combine multiple share sources for one article.
function mergedShareHistory(rows){
 const map=new Map();
 for(const row of rows){
  const key=row.actor+':'+row.material_id;
  if(!map.has(key))map.set(key,{actor:row.actor,material_id:row.material_id,title:row.title,url:row.url,time:0,records:[]});
  const item=map.get(key);
  if(!item.records.some(x=>x.source===row.source&&x.id===row.id))item.records.push(row);
  item.time=Math.max(item.time,row.created_at);
 }
 return [...map.values()].sort((a,b)=>b.time-a.time);
}
let archiveRows=[], archiveOffset=0, archiveLoading=false, archiveError='', archiveGeneration=0;
function renderArchive(){
 const box=$('archive-content');clear(box);
 for(const entry of mergedShareHistory(archiveRows)){
  const card=article(box,material(entry.material_id,entry),{actor:entry.actor,kind:'已分享',time:entry.time});
  const body=card.querySelector('.body'),actions=card.querySelector('.card-actions');
  const notes=el('div');
  for(const row of entry.records){
   notes.append(el('div',(row.source==='group'?'家庭群 · '+(row.group_title||'家庭群'):'共读书架')+' · '+stamp(row.created_at),'meta'));
   if(row.note)notes.append(el('p',row.note,'reflection'));
   if(row.legacy&&row.note)notes.append(el('p','旧分享仅显示当时保留的文字。','meta'));
  }
  body.insertBefore(notes,actions);
 }
 if(archiveError)empty(box,archiveError);
 else if(!archiveRows.length)empty(box,archiveLoading?'正在读取已分享的帖子…':'还没有动物分享过的帖子。');
 $('refresh-history').disabled=archiveLoading;
 $('more-history').hidden=archiveOffset===null;
 $('more-history').disabled=archiveLoading;
}
async function loadArchive(reset=false){
 if(archiveLoading&&!reset)return;
 if(reset){archiveRows=[];archiveOffset=0;}
 if(archiveOffset===null)return;
 const generation=++archiveGeneration;
 archiveLoading=true;archiveError='';renderArchive();
 try{
  const data=await api('/api/browsing-room/shared-history?offset='+archiveOffset+'&limit=50');
  if(generation!==archiveGeneration)return;
  archiveRows.push(...data.items);archiveOffset=data.next_offset;
 }catch(e){if(generation!==archiveGeneration)return;archiveError=e.message;}
 if(generation!==archiveGeneration)return;
 archiveLoading=false;renderArchive();
}
function renderSettings(){
 const data=state.data;$('enabled').checked=data.enabled;
 $('budget').textContent='今日预留 '+data.budget.daily_reserved+'/'+data.limits.daily_credits+' credits · 本月 '+data.budget.monthly_reserved+'/'+data.limits.monthly_credits;
 $('session-limits').textContent='每日每位 '+data.limits.sessions_per_actor_day+' 次；每次最多 '+data.limits.searches+' 次搜索、'+data.limits.reads+' 次阅读、'+data.limits.rounds+' 轮决策、'+Math.floor(data.limits.seconds/60)+' 分钟。';
 $('daily-search').value=data.limits.daily_search_credits;$('daily-total').value=data.limits.daily_credits;$('monthly-total').value=data.limits.monthly_credits;
 clear($('execution-log'));for(const row of data.sessions){$('execution-log').append(el('p',member(row.actor).name+' · '+stamp(row.started_at)+'\n'+(labels[row.status]||row.status)+' · '+row.rounds+' 轮 / '+row.searches+' 次搜索 / '+row.reads+' 次新读取'+(row.reason?'\n'+row.reason:''),'log-row'));}
 if(!data.sessions.length)empty($('execution-log'),'还没有执行记录。');
 clear($('failure-log'));const failures=data.events.filter(x=>x.status==='failed');for(const row of failures){let d={};try{d=JSON.parse(row.detail);}catch{}$('failure-log').append(el('p',member(row.actor).name+' · '+stamp(row.created_at)+'\n'+(d.reason||'请求未完成'),'log-row'));}if(!failures.length)empty($('failure-log'),'没有失败记录。');
}
function render(){
 const names={home:'公共浏览室',desk:member(state.actor).name+'的书桌',collections:'收藏柜',shared:'共读材料',archive:'已分享的帖子',settings:'浏览室设置'};
 $('view-title').replaceChildren(el('span',names[state.view]||names.home));$('settings').hidden=state.view==='settings';
 document.querySelectorAll('[data-view]').forEach(node=>node.hidden=node.dataset.view!==state.view);
 if(state.view==='home')renderHome();if(state.view==='desk')renderDesk();if(state.view==='collections')renderCollections();if(state.view==='shared')renderShared();if(state.view==='archive')renderArchive();if(state.view==='settings')renderSettings();
}
function navigate(view,actor=state.actor,push=true){state.view=view;state.actor=actor||state.members[0]?.id||'';if(push){const u=new URL(location.href);u.search='';if(view!=='home')u.searchParams.set('view',view);if(['desk','collections'].includes(view))u.searchParams.set('actor',state.actor);history.pushState({},'',u);}render();if(view==='archive')loadArchive(true);window.scrollTo(0,0);notice('');}
async function load(){
 const [data,registry]=await Promise.all([api('/api/browsing-room'),api('/api/actors')]);state.data=data;state.members=data.members.map(x=>({...x,...(registry.actors||[]).find(a=>a.id===x.id)}));
 if(!state.members.some(x=>x.id===state.actor))state.actor=state.members[0]?.id||'';render();
}
function configureSurf(){const named=state.mode==='named';$('topic').hidden=!named;$('topic-label').hidden=!named;$('topic').required=named;$('surf-mode').querySelectorAll('button').forEach(x=>x.classList.toggle('on',x.dataset.mode===state.mode));}
function openSurf(mid='',title=''){
 state.shared=mid;state.mode='pick';$('surf-title').textContent=mid?'一起读一篇':'一起冲浪';$('surf-topic').hidden=!!mid;$('shared-choice').hidden=!mid;$('shared-choice').textContent=title;$('surf-status').textContent='';$('topic').value='';configureSurf();
 clear($('surf-members'));for(const person of state.members){const label=el('label');const input=el('input');input.type='checkbox';input.name='surf-member';input.value=person.id;input.checked=person.id===(state.view==='desk'?state.actor:state.members[0]?.id);label.append(input,portrait(person,''),document.createTextNode(person.name));$('surf-members').append(label);}
 $('surf-submit').disabled=!state.data.enabled;if(!state.data.enabled)$('surf-status').textContent='浏览室已关闭，可在右上角设置中开启。';$('surf-dialog').showModal();
}
let recommendedMaterial=null;
function openRecommendation(item){
 recommendedMaterial=item.id;$('recommend-title').textContent=item.title||'这份材料';$('recommend-note').value='';$('recommend-status').textContent='';clear($('recommend-target'));
 for(const person of state.members){const option=el('option',person.name);option.value=person.id;$('recommend-target').append(option);}
 $('recommend-submit').disabled=!state.members.length||!state.data.enabled;$('recommend-dialog').showModal();
}
$('recommend-form').onsubmit=async e=>{
 e.preventDefault();const btn=$('recommend-submit');if(btn.disabled)return;btn.disabled=true;
 try{const data=await api('/api/browsing-room/recommend',{material_id:recommendedMaterial,recipient:$('recommend-target').value,note:$('recommend-note').value});$('recommend-status').textContent=data.duplicate?'已经推荐过这份材料。':'已放到 TA 的书桌，有空自己翻阅。';try{await load();}catch{}}
 catch(e){$('recommend-status').textContent=e.message;btn.disabled=false;}
};
$('recommend-material').onclick=()=>{if(state.reading)openRecommendation(state.reading);};
let groupMaterial=null;
async function openGroupShare(item){
 groupMaterial=item.id;$('group-title').textContent=item.title||'这份材料';$('group-note').value='';$('group-status').textContent='正在读取家庭群列表…';$('group-submit').disabled=true;clear($('group-target'));$('group-dialog').showModal();
 try{const data=await api('/api/browsing-room/groups');if(groupMaterial!==item.id||!$('group-dialog').open)return;
  for(const g of data.groups){const option=el('option',g.title);option.value=g.id;$('group-target').append(option);}
  $('group-submit').disabled=!data.groups.length||!state.data.enabled;$('group-status').textContent=!state.data.enabled?'浏览室已关闭':data.groups.length?'':'还没有可选的家庭群。';
 }catch(e){$('group-status').textContent=e.message;}
}
$('group-form').onsubmit=async e=>{
 e.preventDefault();const btn=$('group-submit');if(btn.disabled)return;btn.disabled=true;
 try{const data=await api('/api/browsing-room/share-group',{material_id:groupMaterial,group_id:$('group-target').value,note:$('group-note').value});$('group-status').textContent=data.duplicate?'之前已经分享过，没有重复发送。':'文章卡片已发送，不会自动叫醒家人。';}
 catch(e){$('group-status').textContent=e.message;btn.disabled=false;}
};
$('share-group-material').onclick=()=>{if(state.reading)openGroupShare(state.reading);};
async function shareExisting(item){
 try{await api('/api/browsing-room/share-cached',{material_id:item.id,note:''});await load();navigate('shared');notice('已放入共读材料，可以邀请家人一起读。');}catch(e){notice(e.message);}
}
let annotationDraft=null, selectionDraft=null, readGeneration=0;
const noteColors=['#f6d4df','#cce1fa','#f9d9b0','#d3e8c7'];
function noteColor(actor){
 if(actor==='user')return noteColors[0];
 const i=state.members.findIndex(m=>m.id===actor);
 return i<0?'#e4e4e4':noteColors[1+i%3];
}
function annotationSegments(content,notes){
 const chars=Array.from(content),points=new Set([0,chars.length]);
 const roots=notes.filter(n=>!n.parent_id&&Number.isInteger(n.start_offset)&&Number.isInteger(n.end_offset)&&n.start_offset>=0&&n.end_offset<=chars.length&&n.start_offset<n.end_offset&&chars.slice(n.start_offset,n.end_offset).join('')===n.quote);
 for(const n of roots){points.add(n.start_offset);points.add(n.end_offset);}
 const ordered=[...points].sort((a,b)=>a-b);
 return ordered.slice(0,-1).map((start,i)=>({text:chars.slice(start,ordered[i+1]).join(''),actors:[...new Set(roots.filter(n=>n.start_offset<=start&&n.end_offset>=ordered[i+1]).map(n=>n.actor))]}));
}
function captureSelection(){
 const root=$('read-content'),sel=window.getSelection();
 if(!state.reading||!sel||sel.rangeCount!==1||sel.isCollapsed)return null;
 const range=sel.getRangeAt(0);
 if(!root.contains(range.startContainer)||!root.contains(range.endContainer))return null;
 const prefix=document.createRange();prefix.selectNodeContents(root);prefix.setEnd(range.startContainer,range.startOffset);
 const start=Array.from(prefix.toString()).length,quote=range.toString(),end=start+Array.from(quote).length;
 if(!quote.trim()||end-start>500||Array.from(state.reading.content).slice(start,end).join('')!==quote)return null;
 return {quote,start,end,version:state.reading.version,parent_id:''};
}
document.addEventListener('selectionchange',()=>{const draft=captureSelection();if(draft)selectionDraft=draft;else if(!window.getSelection()?.isCollapsed)selectionDraft=null;});
$('mark-selection').addEventListener('pointerdown',()=>{const draft=captureSelection();if(draft)selectionDraft=draft;});
function editAnnotation(draft){
 annotationDraft=draft;$('annotation-quote').textContent=draft.quote;
 $('annotation-body').value='';$('annotation-body').required=!!draft.parent_id;
 $('annotation-form').hidden=false;$('annotation-status').textContent='';
}
$('mark-selection').onclick=()=>{
 const draft=captureSelection()||selectionDraft;
 if(!draft||draft.version!==state.reading?.version){$('annotation-status').textContent='请先选择文章中的一段文字（最多500字）。';return;}
 editAnnotation(draft);selectionDraft=null;window.getSelection()?.removeAllRanges();
};
$('annotation-cancel').onclick=()=>{annotationDraft=null;$('annotation-form').hidden=true;};
async function refreshAnnotations(mid,generation){
 const data=await api('/api/browsing-room/materials/'+encodeURIComponent(mid)+'/annotations');
 if(generation!==readGeneration||state.reading?.id!==mid)return;
 if(data.version!==state.reading.version){$('annotation-status').textContent='正文版本已变，请关闭后重新阅读。';return;}
 const notes=data.annotations,root=$('read-content');clear(root);selectionDraft=null;
 for(const seg of annotationSegments(state.reading.content,notes)){
  if(!seg.actors.length){root.append(document.createTextNode(seg.text));continue;}
  const mark=el('mark',seg.text,'article-highlight');mark.title=seg.actors.map(a=>member(a).name).join('、');
  mark.style.background=seg.actors.length===1?noteColor(seg.actors[0]):'linear-gradient(180deg,'+seg.actors.map((a,i)=>noteColor(a)+' '+(i*100/seg.actors.length)+'% '+((i+1)*100/seg.actors.length)+'%').join(',')+')';root.append(mark);
 }
 const list=$('annotation-list');clear(list);
 for(const n of notes.filter(x=>!x.parent_id)){
  const card=el('article',undefined,'panel reading-note');const who=el('p',member(n.actor).name+' · '+stamp(n.created_at),'meta');who.style.borderLeft='4px solid '+noteColor(n.actor);
  card.append(who,el('blockquote',n.quote),el('p',n.body||'仅划线'));
  for(const reply of notes.filter(x=>x.parent_id===n.id)){const line=el('div',undefined,'reading-reply');line.append(el('p',member(reply.actor).name+' · '+stamp(reply.created_at),'meta'),el('p',reply.body));card.append(line);}
  card.append(button('回复',()=>editAnnotation({quote:n.quote,version:data.version,parent_id:n.id})));list.append(card);
 }
 if(!notes.length)empty(list,'还没有划线，想写时再写。');
}
$('annotation-form').onsubmit=async e=>{
 e.preventDefault();const draft=annotationDraft,mid=state.reading?.id,generation=readGeneration,btn=$('annotation-submit');
 if(!draft||!mid||btn.disabled)return;btn.disabled=true;
 try{await api('/api/browsing-room/materials/'+encodeURIComponent(mid)+'/annotations',{...draft,body:$('annotation-body').value});if(generation!==readGeneration)return;annotationDraft=null;$('annotation-form').hidden=true;$('annotation-status').textContent='已保存到共读原文。';await refreshAnnotations(mid,generation);}
 catch(err){if(generation===readGeneration)$('annotation-status').textContent=err.message;}finally{btn.disabled=false;}
};
async function read(mid){
 const generation=++readGeneration;
 try{const data=await api('/api/browsing-room/materials/'+encodeURIComponent(mid));if(generation!==readGeneration)return;state.reading=data;annotationDraft=null;selectionDraft=null;$('annotation-form').hidden=true;$('annotation-status').textContent='';clear($('annotation-list'));$('read-title').textContent=data.title;$('read-content').textContent=data.content;$('read-source').href=safeURL(data.url);$('reader-status').textContent='';clear($('save-actor'));for(const person of state.members){const option=el('option',person.name+'的书桌');option.value=person.id;$('save-actor').append(option);}$('save-actor').value=state.actor;$('reader').showModal();try{await refreshAnnotations(mid,generation);}catch(e){if(generation===readGeneration)$('annotation-status').textContent=e.message;}}catch(e){if(generation===readGeneration)notice(e.message);}
}
$('back').onclick=()=>state.view==='home'?location.assign('/'):navigate('home');$('settings').onclick=()=>navigate('settings');$('open-surf').onclick=()=>openSurf();$('open-share').onclick=()=>{$('share-status').textContent='';$('share-dialog').showModal();};$('open-collections').onclick=()=>navigate('collections');$('open-shared').onclick=()=>navigate('shared');$('open-history').onclick=()=>navigate('archive');$('refresh-history').onclick=()=>loadArchive(true);$('more-history').onclick=()=>loadArchive();
$('desk-tabs').onclick=e=>{const b=e.target.closest('[data-tab]');if(b){state.tab=b.dataset.tab;renderDesk();}};
$('surf-mode').onclick=e=>{const b=e.target.closest('[data-mode]');if(b){state.mode=b.dataset.mode;configureSurf();}};
for(const b of document.querySelectorAll('[data-close]'))b.onclick=()=>$(b.dataset.close).close();
for(const dialog of document.querySelectorAll('dialog'))dialog.addEventListener('click',e=>{if(e.target===dialog){const r=dialog.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)dialog.close();}});
$('surf-form').onsubmit=async e=>{
 e.preventDefault();const actors=[...$('surf-members').querySelectorAll('input:checked')].map(x=>x.value);if(!actors.length){$('surf-status').textContent='先选至少一位家人吧。';return;}
 const submit=$('surf-submit');submit.disabled=true;
 try{const response=await api('/api/browsing-room/surf',{actors,topic:state.mode==='named'?$('topic').value.trim():'',material_id:state.shared});$('surf-dialog').close();await load();notice(response.accepted.map(id=>member(id).name).join('、')+' 已收到邀请，正在看看。');
  if(progressTimer)clearInterval(progressTimer);let checks=0;progressTimer=setInterval(async()=>{try{await load();if(!state.data.active.length||++checks>=65){clearInterval(progressTimer);progressTimer=null;}}catch{clearInterval(progressTimer);progressTimer=null;}},5000);
 }catch(error){$('surf-status').textContent=error.message;}finally{submit.disabled=false;}
};
$('share-form').onsubmit=async e=>{e.preventDefault();const b=e.currentTarget.querySelector('button');b.disabled=true;$('share-status').textContent='正在读取，已读过的同一链接会直接复用。';try{await api('/api/browsing-room/share',{url:$('url').value,note:$('note').value});$('share-dialog').close();await load();navigate('shared');notice('已放入共读材料。可以邀请一位或多位家人一起读。');}catch(error){$('share-status').textContent=error.message;}finally{b.disabled=false;}};
$('enabled').onchange=async()=>{try{await api('/api/capabilities/browsing_room',{enabled:$('enabled').checked},'PUT');await load();}catch(e){notice(e.message);$('enabled').checked=state.data.enabled;}};
$('limits-form').onsubmit=async e=>{e.preventDefault();try{await api('/api/browsing-room/limits',{daily_search_credits:Number($('daily-search').value),daily_credits:Number($('daily-total').value),monthly_credits:Number($('monthly-total').value)},'PUT');await load();notice('预算已保存。');}catch(error){notice(error.message);}};
$('save-material').onclick=async()=>{try{await api('/api/browsing-room/favorites',{actor:$('save-actor').value,material_id:state.reading.id,reflection:''});$('reader-status').textContent='已放到 '+member($('save-actor').value).name+' 的书桌。';await load();}catch(e){$('reader-status').textContent=e.message;}};
$('share-material').onclick=async()=>{try{await api('/api/browsing-room/share-cached',{material_id:state.reading.id,note:''});$('reader').close();await load();navigate('shared');}catch(e){$('reader-status').textContent=e.message;}};
$('post-material').onclick=async()=>{if(!confirm('作为你的朋友圈发布这篇公开文章？会沿用平时的朋友圈回复功能。'))return;try{await api('/api/moments',{content:state.reading.title+'\n'+state.reading.url,attachments:[{type:'link_preview',url:state.reading.url,title:state.reading.title}]});$('reader-status').textContent='已发布到你的朋友圈。';}catch(e){$('reader-status').textContent=e.message;}};
window.onpopstate=()=>{const p=new URLSearchParams(location.search);navigate(['desk','collections','shared','archive','settings'].includes(p.get('view'))?p.get('view'):'home',p.get('actor')||state.actor,false);};
load().then(()=>{window.onpopstate();const id=new URLSearchParams(location.search).get('material');if(id&&/^[a-f0-9]{32}$/.test(id))return read(id);}).catch(e=>notice(e.message));
