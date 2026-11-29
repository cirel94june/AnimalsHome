(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const labels = {todo:"待办",doing:"进行中",blocked:"遇到阻碍",review:"待验收",done:"已完成"};
  const kinds = {idea:"灵感",discussion:"讨论",handoff:"交接"};
  let members = {}, current = null, detail = null, save = null, saving = false;
  let generation = 0, activeDesk = null;
  let profiles = {};
  const lines = {unconfigured:"尚未决定",manual:"手动施工",codex:"Codex CLI / App Server",claude:"Claude Code",gemini:"Gemini / Google Agent",api:"兼容 API Agent"};
  function hideViews() { for(const id of ["overview","detail","desk-view","discussion-view","pairing"]) $(id).hidden=true; }
  function portrait(id) {
    const img=el("img",undefined,"avatar"); img.alt=members[id]||"家庭成员";
    img.src="/public/AIIcon.png";
    try {const u=new URL(profiles[id]?.avatar||"",location.origin);if(profiles[id]?.avatar&&u.origin===location.origin&&["http:","https:"].includes(u.protocol)&&!u.username&&!u.password)img.src=u.href;}catch{}
    return img;
  }
  function renderDesks() {
    const root=$("desks");root.replaceChildren();
    const ids=Object.keys(members).filter(id=>id!=="user").sort((a,b)=>(a==="connor"?-1:b==="connor"?1:0));
    for(const id of ids) {
      const btn=el("button",undefined,"member");btn.type="button";
      btn.append(portrait(id),el("span",members[id],"member-name"),el("span",id==="connor"?"手动施工入口":"讨论席","member-state"));
      btn.onclick=()=>openDesk(id);root.append(btn);
    }
  }
  function noteCard(n) {
    const card=el("article",undefined,"panel");
    card.append(el("p",(members[n.author]||"原成员")+" · "+kinds[n.kind]+" · "+n.created_at+" UTC","note-meta"),el("p",n.body,"note-body"));
    const link=el("button",n.project_title+" ›","text-btn");link.onclick=()=>openProject(n.project_id);card.append(link);return card;
  }
  async function openDesk(id) {
    const version=++generation;activeDesk=id;current=null;detail=null;hideViews();showNotice("");
    try {
      const data=await api("/desks/"+encodeURIComponent(id));if(version!==generation)return;
      const intro=$("desk-intro"),about=el("div");about.append(el("h3",members[id]+"的书桌"),el("p",data.mode==="manual_repair"?"手动施工入口已保留":"独立施工尚未开放","hint"));intro.replaceChildren(portrait(id),about);
      const tasks=$("desk-tasks");tasks.replaceChildren();
      for(const t of data.tasks) {
        const card=el("button",undefined,"panel project-card"),body=el("div");body.append(el("h3",t.title),el("p",t.project_title+" · "+labels[t.status],"hint"));if(t.result)body.append(el("p",t.result,"hint"));card.append(body,el("span","›"));card.onclick=()=>openProject(t.project_id);tasks.append(card);
      }
      if(!data.tasks.length)tasks.append(empty("暂时没有分配给 TA 的任务。"));
      const notes=$("desk-notes");notes.replaceChildren(...data.notes.map(noteCard));if(!data.notes.length)notes.append(empty("暂时没有 TA 留下的工作记录。"));
      const select=$("preferred-line");select.replaceChildren();
      for(const [key,name] of Object.entries(lines)){const option=el("option",name);option.value=key;select.append(option);}select.value=data.preferred_line;
      $("desk-mode").textContent=data.mode==="manual_repair"?"现阶段：可进入现有维修室手动施工；独立 Agent 尚未接通。":"现阶段：预留讨论席；独立 Agent 尚未接通。";
      $("line-status").textContent="";$("save-line").disabled=false;
      const tools=$("desk-tools");tools.replaceChildren();
      if(data.mode==="manual_repair"){const a=el("a","打开维修室 ›","secondary studio-link");a.href="/repair";a.dataset.homeRoute="/repair";tools.append(a);}
      else tools.append(el("p","当前没有独立执行工具。","hint"));
      $("notebook-pages").hidden=false;$("notebook-pages").replaceChildren(el("p","动物自己维护的随手笔记，按需翻阅。","hint"));$("notebook-page").hidden=true;
      $("desk-view").hidden=false;
    } catch(e){if(version===generation){if(e.status===401)$("pairing").hidden=false;else {showNotice(e.message);$("overview").hidden=false;}}}
  }
  async function discussion() {
    const version=++generation;current=null;detail=null;hideViews();showNotice("");
    try{const data=await api("/discussion");if(version!==generation)return;const root=$("shared-notes");root.replaceChildren(...data.notes.map(noteCard));if(!data.notes.length)root.append(empty("还没有工作交流。可以在项目里留下第一条讨论。"));$("discussion-view").hidden=false;}
    catch(e){if(version===generation){if(e.status===401)$("pairing").hidden=false;else {showNotice(e.message);$("overview").hidden=false;}}}
  }
  $("load-notebook").onclick=async()=>{
    const id=activeDesk,version=generation,root=$("notebook-pages");
    try{const data=await api("/desks/"+encodeURIComponent(id)+"/notebook");if(version!==generation)return;root.replaceChildren();$("notebook-page").hidden=true;root.hidden=false;
      for(const p of data.pages){const b=el("button",p.title+" ›","panel project-card");b.onclick=async()=>{try{const page=await api("/desks/"+encodeURIComponent(id)+"/notebook/"+encodeURIComponent(p.id));if(version!==generation)return;$("notebook-title").textContent=page.title;$("notebook-body").textContent=page.body;root.hidden=true;$("notebook-page").hidden=false;}catch(e){if(version===generation)showNotice(e.message);}};root.append(b);}
      if(!data.pages.length)root.append(empty("小本本还是空白的。想记的时候再记。"));
    }catch(e){if(version===generation)showNotice(e.message);}
  };
  $("close-notebook-page").onclick=()=>{$("notebook-page").hidden=true;$("notebook-pages").hidden=false;};
  $("back-desk").onclick=overview;$("refresh-desk").onclick=()=>openDesk(activeDesk);
  $("back-discussion").onclick=overview;$("open-discussion").onclick=discussion;
  $("save-line").onclick=async()=>{
    const id=activeDesk,version=generation,btn=$("save-line");btn.disabled=true;
    try {await api("/desks/"+encodeURIComponent(id)+"/preference","PUT",{preferred_line:$("preferred-line").value});if(version===generation)$("line-status").textContent="线路计划已保存，实际运行线路没有改变。";}
    catch(e){if(version===generation)$("line-status").textContent=e.message;}
    finally{if(version===generation)btn.disabled=false;}
  };
  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function showNotice(text) { $("notice").textContent=text; $("notice").hidden=!text; }
  async function api(path, method="GET", body) {
    const response = await fetch("/api/repair/studio"+path, {
      method, credentials:"same-origin", cache:"no-store",
      headers:{"X-Repair-Request":"1", ...(body ? {"Content-Type":"application/json"} : {})},
      ...(body ? {body:JSON.stringify(body)} : {})
    });
    let data; try { data=await response.json(); } catch { data={}; }
    if (!response.ok) {
      const err=new Error(typeof data.detail==="string"?data.detail:"操作未完成，请稍后重试。");
      err.status=response.status; throw err;
    }
    return data;
  }
  function empty(text) { return el("p",text,"empty"); }
  async function overview() {
    const version=++generation; current=null; detail=null;
    hideViews(); showNotice("");
    try {
      const data=await api("/projects");
      if(version!==generation)return;
      members=data.members;
      renderDesks();
      fetch("/api/actors",{credentials:"same-origin",cache:"no-store"}).then(r=>r.ok?r.json():null).then(registry=>{if(!registry||version!==generation)return;profiles=Object.fromEntries((registry.actors||[]).filter(a=>members[a.id]).map(a=>[a.id,{avatar:a.avatar}]));renderDesks();}).catch(()=>{});
      const list=$("projects"); list.replaceChildren();
      for(const p of data.projects) {
        const card=el("button",undefined,"panel project-card");
        const body=el("div"); body.append(el("h3",p.title),el("p",p.description||"打开项目查看进度","hint"));
        card.append(body,el("span","›")); card.onclick=()=>openProject(p.id); list.append(card);
      }
      if(!data.projects.length)list.append(empty("还没有项目。把想做的第一件事记在这里吧。"));
      $("overview").hidden=false;
    } catch(e) { if(version!==generation)return; if(e.status===401)$("pairing").hidden=false; else showNotice(e.message); }
  }
  async function openProject(id) {
    const version=++generation; showNotice("");
    try {
      const data=await api("/projects/"+encodeURIComponent(id));
      if(version!==generation)return;
      current=id; detail=data; hideViews(); $("detail").hidden=false;
      $("project-title").textContent=data.title; $("project-description").textContent=data.description;
      const count=data.tasks.filter(t=>t.status==="done").length;
      $("progress-text").textContent=data.tasks.length?count+" / "+data.tasks.length+" 项已完成":"还没有待办";
      $("progress").max=data.tasks.length||1; $("progress").value=count;
      const tasks=$("tasks"); tasks.replaceChildren();
      for(const t of data.tasks) {
        const card=el("article",undefined,"panel");
        const head=el("div",undefined,"task-head");
        const change=el("button","更新","secondary"); change.onclick=()=>editTask(t);
        head.append(el("h4",t.title,"task-title"),change);
        card.append(head,el("p",(members[t.owner]||"原成员")+" · "+labels[t.status],"task-meta"));
        if(t.result)card.append(el("p",t.result,"result"));
        tasks.append(card);
      }
      if(!data.tasks.length)tasks.append(empty("这里还没有任务。"));
      const notes=$("notes"); notes.replaceChildren();
      for(const n of [...data.notes].reverse()) {
        const card=el("article",undefined,"panel");
        card.append(el("p",(members[n.author]||"原成员")+" · "+kinds[n.kind]+" · "+n.created_at+" UTC","note-meta"),el("p",n.body,"note-body"));
        notes.append(card);
      }
      if(!data.notes.length)notes.append(empty("还没有讨论或灵感。"));
    } catch(e) { if(version===generation)showNotice(e.message); }
  }
  function field(key,label,options={}) {
    const title=el("label",label,"label"); title.htmlFor="studio-"+key;
    let input=el(options.choices?"select":options.multiline?"textarea":"input");
    input.id=title.htmlFor; input.name=key; input.required=!!options.required;
    if(options.choices) for(const [value,name] of Object.entries(options.choices)) { const o=el("option",name);o.value=value;input.append(o); }
    else { if(!options.multiline)input.type="text"; else input.rows=3;input.maxLength=options.max||4000; }
    if(options.value!==undefined)input.value=options.value;
    $("fields").append(title,input);
  }
  function editor(title, fields, handler) {
    $("editor-title").textContent=title; $("fields").replaceChildren(); $("editor-status").textContent="";
    fields.forEach(args=>field(...args)); save=handler; $("editor").showModal();
  }
  function editTask(task) {
    const pid=current;
    editor("更新进度",[["status","状态",{choices:labels,value:task.status}],["result","进展或完成说明",{multiline:true,value:task.result}]],async data=>{
      await api("/tasks/"+encodeURIComponent(task.id),"PATCH",{...data,revision:task.revision});await openProject(pid);
    });
  }
  $("project-repair").onclick=async()=>{
    const pid=current,btn=$("project-repair");if(!pid||btn.disabled)return;btn.disabled=true;
    try {const data=await api("/projects/"+encodeURIComponent(pid)+"/repair-session","POST",{});const url="/repair?task="+encodeURIComponent(data.task_id);
      try{if(window.parent!==window&&typeof window.parent.openSubPage==="function"){window.parent.openSubPage(url);return;}}catch{}
      location.assign(url);
    }catch(e){showNotice(e.message);}finally{btn.disabled=false;}
  };
  $("new-project").onclick=()=>editor("新项目",[["title","项目名称",{required:true,max:160}],["description","想做什么",{multiline:true}]],async data=>{const p=await api("/projects","POST",data);await openProject(p.id);});
  $("new-task").onclick=()=>{const pid=current;editor("新任务",[["title","要做什么",{required:true,max:160}],["owner","负责人",{choices:members,required:true}]],async data=>{await api("/projects/"+encodeURIComponent(pid)+"/tasks","POST",data);await openProject(pid);});};
  $("new-note").onclick=()=>{const pid=current;editor("给家人留句话",[["kind","类型",{choices:kinds}],["body","内容",{multiline:true,required:true}]],async data=>{await api("/projects/"+encodeURIComponent(pid)+"/notes","POST",data);await openProject(pid);});};
  $("edit-form").onsubmit=async event=>{
    event.preventDefault(); if(saving||!save)return;
    saving=true; $("submit").disabled=true; $("close-editor").disabled=true;
    try { await save(Object.fromEntries(new FormData(event.target))); $("editor").close(); }
    catch(e){$("editor-status").textContent=e.message;}
    finally{saving=false;$("submit").disabled=false;$("close-editor").disabled=false;}
  };
  $("editor").addEventListener("cancel",event=>{if(saving)event.preventDefault();});
  $("close-editor").onclick=()=>{if(!saving)$("editor").close();};
  $("retry").onclick=overview; $("back-projects").onclick=overview;
  overview();
})();
