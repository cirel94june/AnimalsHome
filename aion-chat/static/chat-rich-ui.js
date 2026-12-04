(function(root){
  'use strict';
  const MAX_SPEC=16000, MAX_NODES=80, MAX_DEPTH=7;
  const own=(o,k)=>Object.prototype.hasOwnProperty.call(o,k);
  const object=o=>o!==null&&typeof o==='object'&&!Array.isArray(o)&&Object.getPrototypeOf(o)===Object.prototype;
  const str=(s,max=800)=>typeof s==='string'&&s.length<=max;
  const num=n=>typeof n==='number'&&Number.isFinite(n);
  const id=s=>str(s,32)&&/^[a-zA-Z][a-zA-Z0-9_-]*$/.test(s);
  const keys=(o,allowed)=>Object.keys(o).every(k=>allowed.includes(k));
  const html=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  function parse(raw){
    if(!str(raw,MAX_SPEC))return null;
    try{
      const data=JSON.parse(raw);
      if(!object(data)||!keys(data,['v','title','children'])||data.v!==1||
          !str(data.title,120)||!Array.isArray(data.children)||!data.children.length)return null;
      let count=0;const controls=new Set();
      function check(n,depth){
        if(!object(n)||++count>MAX_NODES||depth>MAX_DEPTH)return false;
        const t=n.type;
        if(['card','stack','row','grid','details'].includes(t)){
          return keys(n,['type','title','children'])&&(!own(n,'title')||str(n.title,120))&&
            (t!=='details'||!!n.title)&&Array.isArray(n.children)&&n.children.length>0&&n.children.every(x=>check(x,depth+1));
        }
        if(['heading','text','caption'].includes(t))return keys(n,['type','text'])&&str(n.text);
        if(t==='stat')return keys(n,['type','label','value'])&&str(n.label,120)&&str(n.value,120);
        if(t==='progress')return keys(n,['type','label','value'])&&str(n.label,120)&&num(n.value)&&n.value>=0&&n.value<=100;
        if(!id(n.id)||controls.has(n.id)||!str(n.label,120))return false;
        controls.add(n.id);
        if(t==='choice')return keys(n,['type','id','label','options','value'])&&Array.isArray(n.options)&&n.options.length>=2&&n.options.length<=8&&
          n.options.every(x=>str(x,120)&&x.length>0)&&new Set(n.options).size===n.options.length&&
          (!own(n,'value')||n.options.includes(n.value));
        if(t==='checkbox')return keys(n,['type','id','label','value'])&&typeof n.value==='boolean';
        if(t==='slider')return keys(n,['type','id','label','min','max','value'])&&
          [n.min,n.max,n.value].every(Number.isSafeInteger)&&n.min>=-100000&&n.max<=100000&&
          n.min<n.max&&n.max-n.min<=100000&&n.value>=n.min&&n.value<=n.max;
        if(t==='counter')return keys(n,['type','id','label','value'])&&Number.isSafeInteger(n.value)&&n.value>=0&&n.value<=100000;
        return false;
      }
      return data.children.every(n=>check(n,1))?data:null;
    }catch(_){return null;}
  }

  // Recognize only standalone fenced blocks, never a fence quoted inside another code block.
  function extract(source){
    const lines=String(source??'').replace(/\r\n?/g,'\n').split('\n');
    const text=[],blocks=[];
    let fence=null,body=[];
    for(const line of lines){
      if(fence){
        const m=line.match(/^ {0,3}([~\x60]{3,})[ \t]*$/);
        const closes=m&&m[1][0]===fence.char&&m[1].split('').every(c=>c===fence.char)&&m[1].length>=fence.len;
        if(fence.rich){
          if(closes){blocks.push(body.join('\n'));body=[];fence=null;}
          else body.push(line);
        }else{ text.push(line);if(closes)fence=null; }
        continue;
      }
      const m=line.match(/^ {0,3}(\x60{3,}|~{3,})([^\n]*)$/);
      if(m){
        const rich=m[1][0]==='\x60'&&m[2].trim()==='aion-ui';
        fence={char:m[1][0],len:m[1].length,rich};
        if(!rich)text.push(line);
      }else text.push(line);
    }
    if(fence?.rich)blocks.push(null);
    if(!blocks.length)return null;
    return {text:text.join('\n').trim(),raw:blocks.length===1?blocks[0]:null};
  }
  function prepare(message,kind){
    if(!message||!str(message.id,128)||!message.id||
        !(kind==='conv'&&message.role==='assistant'||kind==='room'&&['aion','connor','ai3','ai4','ai5','ai6'].includes(message.sender)))return null;
    const atts=Array.isArray(message.attachments)?message.attachments:[];
    const candidates=atts.filter(a=>a&&a.type==='rich_ui');
    // Only a validated server-side attachment may activate a card. Fenced
    // JSON in stored text, user edits, or quoted examples remains plain text.
    if(!candidates.length)return null;
    const fallback=String(message.content||'').trim()||'给你做了一个小界面。';
    const item=candidates[0];
    const raw=candidates.length===1&&keys(item,['type','v','spec','state'])&&item.v===1?item.spec:null;
    const spec=parse(raw);
    const saved=spec?readState(spec,item.state):null;
    if(!spec||!saved)return {content:fallback,card:'<div class="ah-ui-fallback" role="note">这个小界面没有完整生成，正文仍可阅读。</div>'};
    const scope=kind==='conv'?message.conv_id:message.room_id;
    const context=str(scope,128)&&scope?JSON.stringify([kind,scope,message.id]):'';
    return {content:fallback,card:'<ah-rich-ui data-message="'+html(kind+':'+message.id)+'" data-context="'+html(context)+'" data-spec="'+html(raw)+'" data-saved="'+html(JSON.stringify(saved))+'"></ah-rich-ui>'};
  }

  const CONTROL_TYPES=new Set(['choice','checkbox','slider','counter']);
  const STORAGE_KEY='animalshome.rich-ui.drafts.v1';
  const states=new Map(), adapters=new Map();
  function controls(spec){
    const map=new Map();
    function walk(nodes){for(const n of nodes){if(CONTROL_TYPES.has(n.type))map.set(n.id,n);if(n.children)walk(n.children);}}
    walk(spec.children);return map;
  }
  function validValue(n,v){
    return n.type==='choice'?typeof v==='string'&&n.options.includes(v):
      n.type==='checkbox'?typeof v==='boolean':
      n.type==='slider'?Number.isSafeInteger(v)&&v>=n.min&&v<=n.max:
      n.type==='counter'&&Number.isSafeInteger(v)&&v>=0&&v<=100000;
  }
  function cleanValues(spec,value){
    if(!object(value)||Object.keys(value).length>80)return null;
    const fields=controls(spec),map=new Map();
    for(const [k,v] of Object.entries(value)){
      if(!fields.has(k)||!validValue(fields.get(k),v))return null;
      map.set(k,v);
    }
    return map;
  }
  function readState(spec,saved){
    if(saved===undefined)return {revision:0,values:{}};
    if(!object(saved)||!keys(saved,['revision','values'])||!Number.isSafeInteger(saved.revision)||saved.revision<0||saved.revision>2147483647||!cleanValues(spec,saved.values))return null;
    return saved;
  }
  function snapshot(spec,values){
    const result=Object.create(null);
    for(const [id,n] of controls(spec)){
      const v=values.has(id)?values.get(id):n.value;
      if(validValue(n,v))result[id]=v;
    }
    return result;
  }
  function records(){
    try{
      const data=JSON.parse(root.localStorage?.getItem(STORAGE_KEY)||'[]');
      return Array.isArray(data)?data.filter(x=>object(x)&&str(x.key,17000)&&object(x.state)).slice(0,32):[];
    }catch(_){return [];}
  }
  function persist(key,entry){
    if(!entry.persist)return false;
    try{
      let data=[{key,state:{revision:entry.revision,values:Object.fromEntries(entry.values)}} ,...records().filter(x=>x.key!==key)].slice(0,32);
      while(data.length>1&&JSON.stringify(data).length>180000)data.pop();
      root.localStorage.setItem(STORAGE_KEY,JSON.stringify(data));
      return true;
    }catch(_){return false;}
  }
  function stateFor(key,spec,saved,persistent){
    let entry=states.get(key);
    if(!entry){
      const disk=persistent?records().find(x=>x.key===key):null;
      const local=disk&&readState(spec,disk.state);
      const selected=local&&local.revision===saved.revision?local:saved;
      entry={revision:selected.revision,values:cleanValues(spec,selected.values),persist:persistent,notice:!!(local&&local.revision<saved.revision)};
    }else if(saved.revision>entry.revision){
      entry.notice=true;entry.revision=saved.revision;entry.values.clear();
      for(const [k,v] of cleanValues(spec,saved.values))entry.values.set(k,v);
    }
    states.delete(key);states.set(key,entry);
    if(states.size>128)states.delete(states.keys().next().value);
    return entry;
  }
  function safeText(value){
    return String(value).replace(/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g,' ')
      .replace(/[\[【]/g,'（').replace(/[\]】]/g,'）').replace(/</g,'‹').replace(/>/g,'›')
      .replace(/@/g,'＠').replace(/https?:/gi,x=>x.slice(0,-1)+'：').replace(/\x60/g,"'").trim();
  }
  function resultText(spec,values){
    const current=snapshot(spec,values),lines=[];
    for(const [id,n] of controls(spec)){
      if(!own(current,id))continue;
      const v=current[id];
      lines.push(safeText(n.label||id)+'：'+(typeof v==='boolean'?(v?'是':'否'):safeText(v)));
    }
    if(!lines.length)return null;
    const text='我在「'+safeText(spec.title)+'」里的互动结果：\n'+lines.join('\n');
    return text.length<=2400?text:null;
  }
  function configure(kind,adapter){if(['conv','room'].includes(kind))adapters.set(kind,adapter);}
  function contextOf(raw){
    try{const c=JSON.parse(raw);return Array.isArray(c)&&c.length===3&&['conv','room'].includes(c[0])&&c.slice(1).every(x=>str(x,128)&&x)?c:null;}catch(_){return null;}
  }
  function activeContext(context,raw){
    if(!context)return null;
    const [kind,scope,id]=context,adapter=adapters.get(kind);
    const message=adapter?.current(scope,id);
    if(!message)return null;
    const atts=Array.isArray(message.attachments)?message.attachments.filter(a=>a&&a.type==='rich_ui'):[];
    return atts.length===1&&atts[0].spec===raw?{adapter,item:atts[0],scope,id}:null;
  }
  function mount(host,spec,entry,key,context,raw){
    const state=entry.values;
    const doc=host.ownerDocument;
    function el(tag,cls,text){
      const e=doc.createElement(tag);if(cls)e.className=cls;
      if(text!==undefined)e.textContent=text;return e;
    }
    function render(n){
      const t=n.type;
      if(['card','stack','row','grid','details'].includes(t)){
        const e=el(t==='details'?'details':'div','ah-ui-'+t);
        if(n.title)e.append(el(t==='details'?'summary':'div','ah-ui-subtitle',n.title));
        const body=el('div','ah-ui-children');n.children.forEach(c=>body.append(render(c)));e.append(body);return e;
      }
      if(['heading','text','caption'].includes(t))return el('div','ah-ui-'+t,n.text);
      if(t==='stat'){
        const e=el('div','ah-ui-stat');e.append(el('div','ah-ui-caption',n.label),el('div','ah-ui-value',n.value));return e;
      }
      if(t==='progress'){
        const e=el('div','ah-ui-progress'),label=el('div','ah-ui-label',n.label+' · '+n.value+'%'),p=el('progress');
        p.max=100;p.value=n.value;p.setAttribute('aria-label',n.label);e.append(label,p);return e;
      }
      const e=el('div','ah-ui-control'),label=el('label','ah-ui-label',n.label);
      const initial=state.has(n.id)?state.get(n.id):n.value;
      const save=v=>{state.set(n.id,v);if(!persist(key,entry)&&entry.persist){const status=host.querySelector('[data-ui-save-status]');if(status)status.textContent='本机存储不可用，请用保存到家里保留进度。';}};
      if(t==='choice'){
        const select=el('select');select.setAttribute('aria-label',n.label);
        const prompt=el('option','', '请选择');prompt.value='';prompt.disabled=true;select.append(prompt);
        n.options.forEach(o=>{const option=el('option','',o);option.value=o;select.append(option);});
        select.value=initial??'';select.addEventListener('change',()=>save(select.value));label.append(select);e.append(label);
      }else if(t==='checkbox'){
        const input=el('input');input.type='checkbox';input.checked=initial;input.addEventListener('change',()=>save(input.checked));
        label.prepend(input);e.append(label);
      }else if(t==='slider'){
        const input=el('input'),out=el('output','ah-ui-number',String(initial));
        input.type='range';input.min=n.min;input.max=n.max;input.step=1;input.value=initial;input.setAttribute('aria-label',n.label);
        input.addEventListener('input',()=>{save(Number(input.value));out.textContent=input.value;});
        label.append(input);e.append(label,out);
      }else if(t==='counter'){
        const line=el('div','ah-ui-counter'),out=el('output','ah-ui-number',String(initial));
        let v=initial;const add=delta=>{v=Math.max(0,Math.min(100000,v+delta));save(v);out.textContent=String(v);};
        const minus=el('button','','−'),plus=el('button','','+');
        minus.type=plus.type='button';minus.setAttribute('aria-label',n.label+' 减少');plus.setAttribute('aria-label',n.label+' 增加');
        minus.addEventListener('click',()=>add(-1));plus.addEventListener('click',()=>add(1));
        line.append(minus,out,plus);e.append(label,line);
      }
      return e;
    }
    const card=el('section','ah-ui-root');
    card.append(el('div','ah-ui-title',spec.title));
    spec.children.forEach(n=>card.append(render(n)));
    const foot=el('div','ah-ui-foot','互动小界面 · 本地操作不调用模型');
    card.append(foot);
    if(context&&controls(spec).size){
      const status=el('div','ah-ui-caption',entry.notice?'其他设备的已保存进度较新，已恢复家里保存的版本。':'本机自动记录；保存到家里后可在其他设备刷新恢复。');
      status.setAttribute('role','status');status.setAttribute('data-ui-save-status','');
      const actions=el('div','ah-ui-actions'),saveButton=el('button','','保存到家里'),shareButton=el('button','','把结果告诉动物');
      saveButton.type=shareButton.type='button';
      saveButton.addEventListener('click',async()=>{
        const active=activeContext(context,raw);
        if(!active){status.textContent='消息已变化，请重新打开。';return;}
        saveButton.disabled=true;
        const values=snapshot(spec,state),revision=entry.revision;
        try{
          const saved=await active.adapter.save(active.scope,active.id,{spec:raw,revision,values});
          const clean=readState(spec,saved);
          if(!clean||clean.revision<revision||Object.keys(clean.values).length!==Object.keys(values).length||Object.keys(values).some(k=>!own(clean.values,k)||clean.values[k]!==values[k]))throw Error('进度回执无效');
          entry.revision=clean.revision;entry.notice=false;persist(key,entry);
          active.item.state=clean;
          status.textContent='已保存到家里。之后的操作仍先记在本机。';
        }catch(e){status.textContent=e?.message||'保存失败，请刷新后重试。';}
        finally{saveButton.disabled=false;}
      });
      shareButton.addEventListener('click',()=>{
        const active=activeContext(context,raw),text=resultText(spec,state);
        if(!active){status.textContent='消息已变化，请重新打开。';return;}
        if(!text){status.textContent='请选择内容，或减少需要提交的内容。';return;}
        try{active.adapter.draft(active.scope,text);status.textContent='已放入当前输入框，确认后发送。';}
        catch(e){status.textContent=e?.message||'无法填入输入框。';}
      });
      actions.append(saveButton,shareButton);card.append(actions,status);
    }
    host.replaceChildren(card);
  }
  if(root.customElements&&root.HTMLElement&&!root.customElements.get('ah-rich-ui')){
    class RichUI extends root.HTMLElement{
      connectedCallback(){
        if(this.dataset.ready==='1')return;
        this.dataset.ready='1';
        const raw=this.getAttribute('data-spec'),spec=parse(raw),key=this.getAttribute('data-message');
        if(!spec||!str(key,140)){this.textContent='小界面暂时无法显示。';return;}
        const context=contextOf(this.getAttribute('data-context'));
        let saved;
        try{saved=readState(spec,JSON.parse(this.getAttribute('data-saved')||'{}'));}catch(_){}
        if(!saved){this.textContent='小界面进度暂时无法读取。';return;}
        const cacheKey=JSON.stringify(context||[key])+'\n'+raw;
        mount(this,spec,stateFor(cacheKey,spec,saved,!!context),cacheKey,context,raw);
      }
    }
    root.customElements.define('ah-rich-ui',RichUI);
  }
  const api={parse,extract,prepare,controls,cleanValues,readState,resultText,configure};
  root.AionRichUI=api;
  if(typeof module==='object'&&module.exports)module.exports=api;
})(typeof globalThis!=='undefined'?globalThis:this);
