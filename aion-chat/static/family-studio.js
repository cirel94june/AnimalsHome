(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const labels = {todo:"待办",doing:"进行中",blocked:"遇到阻碍",review:"待验收",done:"已完成"};
  const kinds = {idea:"灵感",discussion:"讨论",handoff:"交接"};
  let members = {}, current = null, detail = null, save = null, saving = false;
  let generation = 0;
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
    $("detail").hidden=true; $("overview").hidden=true; $("pairing").hidden=true; showNotice("");
    try {
      const data=await api("/projects");
      if(version!==generation)return;
      members=data.members;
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
      current=id; detail=data; $("overview").hidden=true; $("detail").hidden=false;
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
