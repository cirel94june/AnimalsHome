'use strict';
// Exercise the real renderer and page adapters with a tiny DOM double.
// Real Chromium coverage is in test_rich_ui_state_browser.py.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync(__dirname+'/static/chat-rich-ui.js','utf8');
const spec={v:1,title:'Night heron',children:[
 {type:'choice',id:'pick',label:'Choose',options:['A','B']},
 {type:'slider',id:'qty',label:'Amount',min:0,max:10,value:3},
 {type:'checkbox',id:'tick',label:'Checked',value:false},
 {type:'counter',id:'count',label:'Count',value:0}]};
const setup=`
class Element {
 constructor(tag='host'){this.tag=tag;this.children=[];this.attrs={};this.handlers={};this.dataset={};this.ownerDocument=doc;this.textContent='';}
 append(...nodes){this.children.push(...nodes)}
 prepend(...nodes){this.children.unshift(...nodes)}
 replaceChildren(...nodes){this.children=nodes}
 setAttribute(k,v){this.attrs[k]=String(v)}
 getAttribute(k){return this.attrs[k]??null}
 addEventListener(k,f){this.handlers[k]=f}
 all(){return [this,...this.children.flatMap(n=>n.all())]}
 querySelector(s){return this.all().find(n=>s==='[data-ui-save-status]'&&Object.hasOwn(n.attrs,'data-ui-save-status'))}
 async fire(k){return this.handlers[k]?.()}
}
const doc={createElement:t=>new Element(t),createElementNS:(ns,t)=>new Element(t)};
globalThis.HTMLElement=Element;
globalThis.customElements={get:()=>null,define:(name,cls)=>globalThis.Host=cls};
globalThis.calls=[];globalThis.drafts=[];globalThis.scope='r1';globalThis.busy=false;
globalThis.current=null;
function setupAdapter(){
 AionRichUI.configure('room',{
   current:(s,id)=>s===scope&&current?.room_id===s&&current?.id===id?current:null,
   save:async(s,id,body)=>{calls.push(body);return {revision:body.revision+1,values:JSON.parse(JSON.stringify(body.values))}},
   draft:(s,text)=>{if(busy)throw Error('draft busy');drafts.push(text);busy=true}
 });
}
function show(s='r1',id='m1',data=SPEC,saved={revision:0,values:{}}){
 const raw=JSON.stringify(data);
 current={id,room_id:s,sender:'ai3',attachments:[{type:'rich_ui',v:1,spec:raw,state:saved}]};
 const h=new Host();h.setAttribute('data-message','room:'+id);
 h.setAttribute('data-context',JSON.stringify(['room',s,id]));
 h.setAttribute('data-spec',raw);h.setAttribute('data-saved',JSON.stringify(saved));
 h.connectedCallback();globalThis.host=h;
}
function find(name){return host.all().find(n=>n.attrs['aria-label']===name||n.tag==='button'&&n.textContent===name)}
function status(){return host.querySelector('[data-ui-save-status]').textContent}
`;
function make(storage=new Map(),fail=false){
 const ctx=vm.createContext({localStorage:{getItem:k=>storage.get(k)||null,setItem:(k,v)=>{if(fail)throw Error('quota');storage.set(k,v)}}});
 vm.runInContext('const SPEC='+JSON.stringify(spec)+';'+setup,ctx);
 vm.runInContext(source+'\nsetupAdapter();show();',ctx);
 return {ctx,storage,run:s=>vm.runInContext(s,ctx)};
}
test('actual renderer persists local controls without API calls; reload restores; explicit save and draft are scoped',async()=>{
 const a=make();
 await a.run(`(async()=>{find('Choose').value='B';await find('Choose').fire('change');
 find('Amount').value='7';await find('Amount').fire('input');await find('Count 增加').fire('click');
 const checkbox=host.all().find(n=>n.type==='checkbox');checkbox.checked=true;await checkbox.fire('change')})()`);
 assert.equal(a.run('calls.length+drafts.length'),0);
 assert.ok(a.storage.size);
 const b=make(a.storage);
 assert.equal(b.run("find('Choose').value"),'B');assert.equal(b.run("find('Amount').value"),7);
 assert.equal(b.run("host.all().find(n=>n.type==='checkbox').checked"),true);
 assert.equal(b.run("host.all().filter(n=>n.tag==='output').at(-1).textContent"),'1');
 await b.run("find('保存到家里').fire('click')");
 assert.equal(b.run('calls.length'),1);
 assert.equal(b.run('current.attachments[0].state.revision'),1);
 assert.match(b.run('status()'),/已保存到家里/);
 await b.run("find('把结果告诉动物').fire('click')");
 assert.match(b.run('drafts[0]'),/Amount：7/);
 await b.run("find('把结果告诉动物').fire('click')");
 assert.equal(b.run('drafts.length'),1);
 b.run("scope='r2';busy=false");
 await b.run("find('保存到家里').fire('click')");await b.run("find('把结果告诉动物').fire('click')");
 assert.equal(b.run('calls.length'),1);assert.equal(b.run('drafts.length'),1);
 assert.match(b.run('status()'),/消息已变化/);
});
test('new device and scope/revision isolation; unavailable storage is reported',async()=>{
 const a=make();
 a.run("show('r1','m1',SPEC,{revision:2,values:{qty:8}})");
 assert.equal(a.run("find('Amount').value"),8);
 a.run("show('r2','m1')");assert.equal(a.run("find('Amount').value"),3);
 a.run("show('r1','m1',{...SPEC,title:'edited'})");assert.equal(a.run("find('Amount').value"),3);
 const b=make(new Map(),true);
 await b.run("find('Amount').value='5';find('Amount').fire('input')");
 assert.match(b.run('status()'),/本机存储不可用/);
});
test('actual page adapter guards busy drafts, current room and message identity',()=>{
 for(const [name,kind] of [['chat','conv'],['chatroom','room']]){
  const js=fs.readFileSync(__dirname+'/static/'+name+'.js','utf8');
  const start=js.indexOf("window.AionRichUI?.configure('"+kind+"'");
  const end=js.indexOf('\n});',start)+4;
  assert.ok(start>=0&&end>start);
  const input={value:'existing',focus(){}};
  const data={id:'m',role:'assistant',sender:'ai3',conv_id:'c',room_id:'c'};
  const context={window:{AionRichUI:{configure(k,a){context.adapter=a}}},currentConvId:'c',currentMessagesConvId:'c',currentMessages:[data],currentRoom:{id:'c'},crMessagesById:{m:data},crIsAiSender:s=>s==='ai3',sending:false,isSending:false,isAiChatting:false,_chatControl:{},_crControl:{},pendingAttachments:[],inputEl:input,$:()=>input,autoResize(){},resizeInput(){}};
  vm.runInNewContext(js.slice(start,end),context);
  assert.equal(context.adapter.current('c','m'),data);
  assert.equal(context.adapter.current('other','m'),null);
  assert.throws(()=>context.adapter.draft('c','report'),/已有内容/);
  assert.equal(input.value,'existing');
  input.value='';context.pendingAttachments.push({});
  assert.throws(()=>context.adapter.draft('c','report'),/已有内容/);
  context.pendingAttachments.length=0;
  context.adapter.draft('c','report');assert.equal(input.value,'report');
 }
});
test('advanced simulator updates computed outputs and conditional notes without a network call',async()=>{
 const a=make();
 const advanced=JSON.parse(fs.readFileSync(__dirname+'/rich_ui_advanced_fixtures.json','utf8'))[0].spec;
 a.run("show('r1','advanced',"+JSON.stringify(advanced)+")");
 assert.equal(a.run("find('幸福指数').textContent"),'40%');
 assert.ok(a.run("host.all().some(n=>n.textContent==='维持体面')"));
 await a.run("find('口粮').value='100';find('口粮').fire('input')");
 await a.run("find('拉磨').value='0';find('拉磨').fire('input')");
 assert.equal(a.run("find('幸福指数').textContent"),'100%');
 assert.ok(a.run("host.all().some(n=>n.textContent==='偷偷高兴')"));
 await a.run("find('摸摸 增加').fire('click')");
 await a.run("host.all().find(n=>n.type==='checkbox').checked=true;host.all().find(n=>n.type==='checkbox').fire('change')");
 assert.equal(a.run("find('奖励').textContent"),'11.0');
 assert.equal(a.run("find('上一页').disabled"),true);
 await a.run("find('下一页').fire('click')");
 assert.equal(a.run("find('下一页').disabled"),true);
 assert.equal(a.run("host.all().filter(n=>n.className==='ah-ui-card').map(n=>n.hidden).join(',')"),'true,false');
 assert.equal(a.run("host.all().filter(n=>n.tag==='polyline').length"),1);
 assert.equal(a.run("host.all().filter(n=>n.tag==='progress').length"),2);
 assert.equal(a.run('calls.length+drafts.length'),0);
 await a.run("find('把结果告诉动物').fire('click')");
 assert.match(a.run('drafts[0]'),/幸福指数（计算结果）：100%/);
 assert.equal(a.run('calls.length'),0);
});
