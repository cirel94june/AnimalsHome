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
    const raw=candidates.length===1&&keys(item,['type','v','spec'])&&item.v===1?item.spec:null;
    if(!parse(raw))return {content:fallback,card:'<div class="ah-ui-fallback" role="note">这个小界面没有完整生成，正文仍可阅读。</div>'};
    // Attribute data is escaped; only the registered component interprets the validated JSON.
    return {content:fallback,card:'<ah-rich-ui data-message="'+html(kind+':'+message.id)+'" data-spec="'+html(raw)+'"></ah-rich-ui>'};
  }

  // A bounded in-memory cache: no network or persistent storage; exact revision keys avoid state crossing edits.
  const states=new Map();
  function stateFor(key){
    let state=states.get(key);
    if(!state)state=new Map();
    states.delete(key);states.set(key,state);
    if(states.size>128)states.delete(states.keys().next().value);
    return state;
  }
  function mount(host,spec,state){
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
      const save=v=>state.set(n.id,v);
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
    card.append(el('div','ah-ui-foot','互动小界面 · 本地操作'));
    host.replaceChildren(card);
  }
  if(root.customElements&&root.HTMLElement&&!root.customElements.get('ah-rich-ui')){
    class RichUI extends root.HTMLElement{
      connectedCallback(){
        if(this.dataset.ready==='1')return;
        this.dataset.ready='1';
        const raw=this.getAttribute('data-spec'),spec=parse(raw),key=this.getAttribute('data-message');
        if(!spec||!str(key,140)){this.textContent='小界面暂时无法显示。';return;}
        mount(this,spec,stateFor(key+'\n'+raw));
      }
    }
    root.customElements.define('ah-rich-ui',RichUI);
  }
  const api={parse,extract,prepare};
  root.AionRichUI=api;
  if(typeof module==='object'&&module.exports)module.exports=api;
})(typeof globalThis!=='undefined'?globalThis:this);
