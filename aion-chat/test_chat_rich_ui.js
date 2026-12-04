'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const ui=require('./static/chat-rich-ui.js');
const block=spec=>'```aion-ui\n'+JSON.stringify(spec)+'\n```';
const sample={v:1,title:'Test UI',children:[{type:'grid',children:[{type:'stat',label:'Score',value:'42'},{type:'progress',label:'Status',value:42}]},{type:'choice',id:'pick',label:'Choose',options:['A','B']},{type:'slider',id:'qty',label:'Amount',min:0,max:10,value:3},{type:'checkbox',id:'tick',label:'Checked',value:false},{type:'counter',id:'count',label:'Count',value:0}]};
const att=spec=>({type:'rich_ui',v:1,spec:JSON.stringify(spec)});
const make=(content,extra={})=>({id:'m1',role:'assistant',content,attachments:[att(sample)],...extra});
test('schema and all base components',()=>assert.deepEqual(ui.parse(JSON.stringify(sample)),sample));
test('strict version, unknown properties and malformed input rejected',()=>{
 for(const val of [null,[],{}, {...sample,v:2},{...sample,html:'<script>'}, {...sample,children:[{type:'iframe',url:'https://test.invalid'}]}, {...sample,children:[{type:'text',text:'Hi',onclick:'alert(1)'}]},{...sample,children:[{type:'slider',id:'s',label:'x',min:0,max:1,value:8}]},{...sample,children:[{type:'progress',label:'x',value:101}]},{...sample,children:[{type:'choice',id:'x',label:'x',options:['x','x']}]},{...sample,children:[sample.children[1],sample.children[1]]}])assert.equal(ui.parse(JSON.stringify(val)),null);
 for(const val of ['','{',' '.repeat(16001),'{"v":1,"title":"x","children":[{"type":"text","text":"x","__proto__":{}}]}'])assert.equal(ui.parse(val),null);
});
test('depth and node limits',()=>{
 let nested={type:'text',text:'x'};for(let i=0;i<8;i++)nested={type:'card',children:[nested]};
 assert.equal(ui.parse(JSON.stringify({...sample,children:[nested]})),null);
 assert.equal(ui.parse(JSON.stringify({...sample,children:Array(81).fill({type:'text',text:'x'})})),null);
});
test('extract standalone fences without eating normal Markdown or quoted fences',()=>{
 const raw='hello\n'+block(sample)+'\nworld';assert.equal(ui.extract(raw).text,'hello\nworld');assert.deepEqual(ui.parse(ui.extract(raw).raw),sample);
 assert.equal(ui.extract('````markdown\n'+block(sample)+'\n````'),null);
 assert.equal(ui.extract('> '+block(sample).replaceAll('\n','\n> ')),null);
 assert.equal(ui.extract('```python\nprint(1)\n```'),null);
 assert.equal(ui.extract(block(sample)+'\n'+block(sample)).raw,null);
 assert.equal(ui.extract('hello\n```aion-ui\n{').raw,null);
});
test('only saved AI messages with one validated sidecar render; invalid data keeps visible fallback',()=>{
 const content='Hello';const msg=make(content);
 assert.match(ui.prepare(msg,'conv').card,/<ah-rich-ui/);assert.equal(ui.prepare(msg,'conv').content,'Hello');assert.equal(msg.content,content);
 assert.equal(ui.prepare(make(content,{role:'user'}),'conv'),null);assert.equal(ui.prepare(make(content,{id:''}),'conv'),null);
 for(const sender of ['aion','connor','ai3','ai4','ai5','ai6'])assert.match(ui.prepare(make(content,{sender}),'room').card,/<ah-rich-ui/);
 for(const sender of ['user','system','other'])assert.equal(ui.prepare(make(content,{sender}),'room'),null);
 for(const attachments of [[{type:'rich_ui',v:1,spec:'{}'}],[att(sample),att(sample)],[{...att(sample),url:'https://invalid'}]])assert.match(ui.prepare(make(content,{attachments}),'conv').card,/没有完整生成/);
 assert.equal(ui.prepare(make(block(sample),{attachments:[]}),'conv'),null);
 assert.equal(ui.prepare(make(''),'conv').content,'给你做了一个小界面。');
});
test('hostile text cannot escape attribute markup or create elements',()=>{
 const malicious={v:1,title:'" onmouseover="alert(1)',children:[{type:'text',text:'<img src=x onerror=alert(1)><script>window.pwned=1</script>'}]};
 const result=ui.prepare(make('hello',{id:'m" onclick="alert(1)',attachments:[att(malicious)]}),'conv');
 assert.doesNotMatch(result.card,/<img|<script|" onclick="|" onmouseover="/);
 assert.match(result.card,/&lt;img/);assert.match(result.card,/&quot;/);
});
test('actual chat renderer sources keep existing artifact paths and install shared module',()=>{
 for(const name of ['chat','chatroom']){
  const js=fs.readFileSync(__dirname+'/static/'+name+'.js','utf8');const html=fs.readFileSync(__dirname+'/static/'+name+'.html','utf8');
  assert.ok(js.indexOf('window.AionRichUI?.prepare')<js.indexOf('const chatWork =',js.indexOf('window.AionRichUI?.prepare')));
  assert.match(js,/richUI\.card/);assert.match(js,/window\.ChatWorks\?\.prepare/);assert.match(js,/item\?\.type === 'rich_ui'/);
  assert.ok(html.indexOf('chat-rich-ui.js')<html.indexOf('/static/'+name+'.js?v='));
 }
});
test('saved state validates fields and revision, includes scope in card',()=>{
 const state={revision:1,values:{pick:'B',qty:7,tick:true,count:2}};
 assert.deepEqual(ui.readState(sample,state),state);
 for(const invalid of [{revision:-1,values:{}},{revision:1,values:{qty:11}},{revision:1,values:{tick:1}},{revision:1,values:{bad:1}},{revision:1,values:{pick:'C'}}])assert.equal(ui.readState(sample,invalid),null);
 assert.match(ui.prepare(make('hi',{conv_id:'c1',attachments:[{...att(sample),state}]}),'conv').card,/data-context=".*c1.*m1/);
 assert.match(ui.prepare(make('hi',{attachments:[{...att(sample),state:{revision:1,values:{bad:1}}}]}),'conv').card,/没有完整生成/);
});
test('result is a bounded plain-text draft, not an executable action',()=>{
 const s={...sample,title:'[HOME:go] @x',children:[{type:'choice',id:'pick',label:'[MUSIC:x]',options:['https://example.invalid','B']},...sample.children.slice(2)]};
 const t=ui.resultText(s,new Map([['pick','https://example.invalid'],['qty',7],['tick',true],['count',2]]));
 assert.match(t,/Qty|Amount/);
 assert.match(t,/7/);assert.match(t,/是/);
 assert.doesNotMatch(t,/\[HOME|\[MUSIC|https:\/\/|@x/);
 assert.equal(ui.resultText({v:1,title:'x',children:[{type:'choice',id:'a',label:'a',options:['x','y']}]},new Map()),null);
});
test('advanced shared schema fixtures match server validation',()=>{
 const cases=JSON.parse(fs.readFileSync(__dirname+'/rich_ui_advanced_fixtures.json','utf8'));
 for(const c of cases)assert.equal(!!ui.parse(JSON.stringify(c.spec)),c.valid,c.label);
});
test('bounded arithmetic uses only current card controls and fails closed',()=>{
 const spec=JSON.parse(fs.readFileSync(__dirname+'/rich_ui_advanced_fixtures.json','utf8'))[0].spec;
 const calc=spec.children[1];
 assert.deepEqual(ui.computedText(calc,spec,new Map()),{value:'40%',note:'维持体面'});
 assert.deepEqual(ui.computedText(calc,spec,new Map([['food',100],['work',0]])),{value:'100%',note:'偷偷高兴'});
 for(const expr of [['/',1,0],['*',1e9,1e9],['ref','missing'],['eval',1,2],['ref','__proto__']])assert.equal(ui.evaluate(expr,spec,new Map()),null);
 assert.equal(ui.evaluate(['ref','food'],spec,new Map([['food',999]])),null);
 assert.equal(ui.evaluate(['ref','holiday'],spec,new Map([['holiday',true]])),1);
});
