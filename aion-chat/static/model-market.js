(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const state = { providers: [], models: [], query: '', exactModel: '', catalogFresh: false, onlyConfigured: false, onlyRegistered: false, provider: 'all', groupFilter: 'all', billing: 'all', status: 'all', currency: 'cny', priceSort: 'comparison-asc', comparisonMode: 'plain', profile: null, maxPrice: '', shown: 20, busy: false };
  let declarationBusy = false;
  const esc = value => String(value == null ? '' : value).replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
  const number = value => value === null || value === undefined || value === '' ? null : (Number.isFinite(Number(value)) ? Number(value) : null);
  const fmt = value => { const n = number(value); return n === null ? '未公布' : n.toLocaleString('zh-CN',{maximumFractionDigits:4}); };
  const date = ts => ts ? new Date(ts * 1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : '未获取';
  const link = (url,label) => /^https?:\/\//i.test(String(url || '')) ? '<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(label) + '</a>' : '';
  function quoted(row, currency) {
    return row.price_quote && row.price_quote[currency] || null;
  }
  function metricValue(row, metric, currency) {
    if (!state.catalogFresh || row.pricing_available === false || providerById(row.provider_id).status !== 'ok' || row.price_scope === 'public_base') return null;
    if (metric === 'comparison') {
      const estimates = row.comparison_quote && row.comparison_quote[currency];
      const estimate = estimates ? number(estimates[state.comparisonMode]) : null;
      return estimate !== null && estimate >= 0 ? estimate : null;
    }
    const values = quoted(row, currency);
    const n = values ? number(values[metric]) : null;
    return n !== null && n >= 0 ? n : null;
  }
  function money(n, currency) {
    const v = number(n);
    if (v === null || v < 0) return '未公布';
    const prefix = currency === 'cny' ? '¥' : '$';
    return prefix + (v > 0 && v < 0.000001 ? v.toExponential(3) : v.toLocaleString('zh-CN',{maximumFractionDigits:6}));
  }
  function priceText(row) {
    if (row.pricing_available === false) return '暂无公开报价';
    const selected = state.currency;
    const values = quoted(row, selected);
    const currency = values ? selected : 'nominal';
    const rates = values || quoted(row, currency);
    if (!rates) return row.billing_expr ? '动态/专属计费，需看具体规则，不参与单价排序' : '未核实单价，不参与价格排序';
    const labels = [['input','输入'],['output','输出'],['cache_read','缓存读'],['cache_write','缓存写'],['cache_write_1h','缓存写 1h'],['cache_write_12h','缓存写 12h']];
    const unit = currency === 'cny' ? '人民币充值参考价' : '名义美元额度价';
    const suffix = selected !== currency ? ' · 人民币折算未知，不参与当前价格排序' : '';
    if (row.quota_type === 1) return '<div class="market-price-unit">' + unit + ' / 次' + suffix + '</div><div class="market-price-grid"><span>每次<strong>' + esc(money(rates.request,currency)) + '</strong></span></div>';
    return '<div class="market-price-unit">' + unit + ' / 百万 Token' + suffix + '</div><div class="market-price-grid">' + labels.filter(([key]) => ['input','output','cache_read','cache_write'].includes(key) || rates[key] != null).map(([key,label]) => '<span>' + label + '<strong>' + esc(money(rates[key],currency)) + '</strong></span>').join('') + '</div>';
  }
  function providerById(id) { return state.providers.find(p => p.id === id) || {}; }
  // Search aliases are display-only; never use this normalization for credentials,
  // price, model ID or monitor association.
  const searchText = value => String(value ?? '').normalize('NFKC').toLowerCase().replace(/[-_\s]+/g,' ');
  function queryMatches(row) {
    const q = searchText(state.query.trim());
    if (!q) return true;
    const hay = searchText([row.model_name,row.provider,row.group,row.vendor,row.tags].join(' '));
    return hay.includes(q.trim());
  }
  function monitorState(row) {
    if (!state.catalogFresh || providerById(row.provider_id).monitor_status !== 'ok' || !row.monitor || row.monitor.sample_sufficient === false || row.monitor.total_requests === 0) return 'unknown';
    return ['healthy','warning','error'].includes(row.monitor.status) ? row.monitor.status : 'unknown';
  }
  function filteredRows() {
    return state.models.filter(row => {
      if (!state.exactModel || row.model_name !== state.exactModel) return false;
      if (state.onlyConfigured && !row.configured) return false;
      if (state.onlyRegistered && !isRegistered(row)) return false;
      if (state.groupFilter !== 'all' && groupKey(row) !== state.groupFilter) return false;
      if (state.provider !== 'all' && row.provider_id !== state.provider) return false;
      if (state.billing === 'token' && row.quota_type !== 0) return false;
      if (state.billing === 'request' && row.quota_type !== 1) return false;
      if (state.status !== 'all' && monitorState(row) !== state.status) return false;
      const metric = state.priceSort.split('-')[0];
      if (state.maxPrice !== '') {
        const cap = number(state.maxPrice);
        const value = metricValue(row, metric, state.currency);
        if (cap === null || cap < 0 || value === null || value > cap) return false;
      }
      return true;
    }).sort((a,b) => {
      const [metric, direction] = state.priceSort.split('-');
      const av = metricValue(a,metric,state.currency), bv = metricValue(b,metric,state.currency);
      if (av === null && bv !== null) return 1;
      if (av !== null && bv === null) return -1;
      if (av !== null && bv !== null && av !== bv) return direction === 'desc' ? bv-av : av-bv;
      return a.provider.localeCompare(b.provider,'zh-CN') || a.model_name.localeCompare(b.model_name) || a.group.localeCompare(b.group,'zh-CN');
    });
  }
  const isRegistered = row => (row.configured_routes || []).some(r => r.group_association?.status === 'owner_declared');
  const groupKey = row => JSON.stringify([row.provider_id,row.group]);
  function renderGroupFilter() {
    const groups = new Map();
    for (const row of state.models) {
      if (state.provider !== 'all' && row.provider_id !== state.provider) continue;
      if (state.exactModel && row.model_name !== state.exactModel) continue;
      groups.set(groupKey(row), (state.provider === 'all' ? row.provider + ' · ' : '') + row.group);
    }
    const previous = state.groupFilter;
    $('groupFilter').innerHTML = '<option value="all">全部分组</option>' + [...groups].sort((a,b)=>a[1].localeCompare(b[1],'zh-CN')).map(([key,name])=>'<option value="' + esc(key) + '">' + esc(name) + '</option>').join('');
    state.groupFilter = groups.has(previous) ? previous : 'all';
    $('groupFilter').value = state.groupFilter;
  }
  function declarationOptions(row, route) {
    // A route-wide choice can originate from any configured model on that route.
    // Model-only fallback must still match this exact model and internal key.
    const options = new Map(), ambiguous = new Set();
    for (const candidate of state.models) {
      if (candidate.provider_id !== row.provider_id) continue;
      for (const r of candidate.configured_routes || []) {
        const a = r.group_association;
        if (r.route_id !== route.route_id || !(a?.route_ticket || a?.ticket)) continue;
        const scope = a.route_ticket ? 'route' : 'model';
        if (scope === 'model' && (candidate.model_name !== row.model_name || r.model_key !== route.model_key)) continue;
        if (a.status === 'owner_declared' && a.scope === 'route') continue;
        const action = {provider_id:row.provider_id,group:candidate.group,route_id:route.route_id,
          model_key:r.model_key,model_name:candidate.model_name,ticket:a.route_ticket || a.ticket,
          clear:false,scope,coverage:a.route_coverage,total:a.route_total,legacy:a.legacy_groups || [],
          routeName:route.route_name || route.route_id};
        const old = options.get(candidate.group);
        if (!old || (old.scope === 'model' && scope === 'route')) {
          options.set(candidate.group,action);
        } else if (old.scope === 'model' && scope === 'model') {
          ambiguous.add(candidate.group);
        } else if (old.scope === 'route' && scope === 'route' &&
                    (old.coverage !== action.coverage || old.total !== action.total)) {
          ambiguous.add(candidate.group);
        }
      }
    }
    for (const group of ambiguous) options.delete(group);
    return [...options.values()].sort((a,b)=>a.group.localeCompare(b.group,'zh-CN'));
  }
  function renderDiscovery(rows) {
    const byProvider = new Map(), visible = new Map();
    for (const row of state.models) {
      if (!state.exactModel || row.model_name !== state.exactModel) continue;
      const item = byProvider.get(row.provider_id) || {total:0,models:new Set(),healthy:0,unknown:0,monitored:0};
      item.total++;
      item.models.add(row.model_name);
      const status = monitorState(row);
      if (status === 'healthy') item.healthy++;
      if (status === 'unknown') item.unknown++; else item.monitored++;
      byProvider.set(row.provider_id,item);
    }
    for (const row of rows) visible.set(row.provider_id,(visible.get(row.provider_id)||0)+1);
    const total = [...byProvider.values()].reduce((n,x)=>n+x.total,0);
    const healthySites = [...byProvider.values()].filter(x=>x.healthy>0).length;
    $('discoverySummary').textContent = '搜索命中 ' + byProvider.size + ' 家 · ' + total + ' 条目录记录；' + healthySites + ' 家有公开正常记录。当前筛选剩余 ' + visible.size + ' 家 · ' + rows.length + ' 条。';
    const items = state.providers.filter(p=>byProvider.has(p.id));
    $('discoveryProviders').innerHTML = '<button type="button" data-discovery-provider="all" aria-pressed="' + (state.provider==='all') + '">全部站点</button>' +
      items.map(p=>{
        const item=byProvider.get(p.id);
        return '<button type="button" data-discovery-provider="' + esc(p.id) + '" aria-pressed="' + (state.provider===p.id) + '"><strong>' + esc(p.name) + '</strong><span>' + item.models.size + ' 个模型 ID · ' + item.total + ' 条记录</span><span>' + (item.healthy ? '公开正常 '+item.healthy+' 条' : '未见公开正常记录') + ' · 未知 '+item.unknown+' 条</span></button>';
      }).join('');
  }
  function renderCatalogHistory() {
    const history=state.publicHistory||{};
    const rows=(history.events||[]).filter(event=>{
      const provider=providerById(event.provider_id);
      return (state.provider==='all'||state.provider===event.provider_id) &&
        (state.groupFilter==='all'||groupKey({provider_id:event.provider_id,group:event.group_name})===state.groupFilter) &&
        queryMatches({model_name:event.model_name,provider:provider.name,group:event.group_name});
    });
    $('catalogHistoryCount').textContent=history.status==='unavailable'?'暂不可读':rows.length+' 条匹配';
    $('catalogHistoryEvents').innerHTML=rows.slice(0,100).map(e=>'<div class="market-own-model"><strong>'+esc(e.model_name)+'</strong><span>'+esc(providerById(e.provider_id).name||e.provider_id)+' · '+esc(e.group_name)+'</span><span>'+esc(e.kind==='listed'?'本次目录新列出':'本次目录未列出')+' · '+esc(date(e.observed_at))+'（上次 '+esc(date(e.previous_at))+'）</span></div>').join('')+
      (rows.length>100?'<p class="market-own-note">显示前100条匹配；可缩小搜索范围。</p>':'') || '<p class="market-own-note">暂无匹配的已观察变动；首次成功读取仅建立基线。</p>';
  }
  let modelChoicesShown=18;
  let expandedSuppliers=new Set();
  function matchingModelIds() {
    const ids=new Set(state.models.filter(queryMatches).map(r=>r.model_name));
    const q=searchText(state.query.trim());
    for(const route of state.ownRoutes || []) for(const m of route.models || [])
      if(searchText([route.route_name,route.provider,m.model_name,m.model_key,m.group].join(' ')).includes(q)) ids.add(m.model_name);
    return [...ids].filter(Boolean).sort((a,b)=>a.localeCompare(b));
  }
  function refreshExactModel() {
    const values=matchingModelIds();
    if(!values.includes(state.exactModel)) state.exactModel='';
    // A single exact search result can be selected directly. Never show mixed-model prices.
    if(!state.exactModel && state.query.trim() && values.length===1)state.exactModel=values[0];
    $('exactModel').innerHTML='<option value="">请选择型号（'+values.length+'）</option>'+values.map(id=>'<option value="'+esc(id)+'">'+esc(id)+'</option>').join('');
    $('exactModel').value=state.exactModel;
    renderModelChoices();
  }
  function renderModelChoices() {
    const area=$('modelChoices'), values=matchingModelIds();
    if(state.exactModel){area.innerHTML='<div class="market-selected-model"><div><small>正在比较</small><strong>'+esc(state.exactModel)+'</strong></div><button type="button" data-change-model>更换型号</button></div>';return;}
    const counts=new Map();
    for(const r of state.models) {
      if(!counts.has(r.model_name)) counts.set(r.model_name,new Set());
      counts.get(r.model_name).add(r.provider_id);
    }
    const saved=new Set((state.ownRoutes||[]).flatMap(r=>r.models.map(m=>m.model_name)));
    values.sort((a,b)=>Number(saved.has(b))-Number(saved.has(a))||(counts.get(b)?.size||0)-(counts.get(a)?.size||0)||a.localeCompare(b));
    area.innerHTML='<p class="market-choose-hint">'+(values.length?'请选择一个型号，才展开对应的供应商与价格。':'没有匹配型号，试试其他搜索词。')+'</p><div class="market-model-grid">'+values.slice(0,modelChoicesShown).map(m=>'<button type="button" data-model-choice="'+esc(m)+'"><strong>'+esc(m)+'</strong><small>'+ (counts.get(m)?.size||0)+' 家公开来源'+(saved.has(m)?' · 已有线路':'')+'</small></button>').join('')+'</div>'+(values.length>modelChoicesShown?'<button type="button" class="market-show-more" data-more-models>查看更多型号（还有 '+(values.length-modelChoicesShown)+' 个）</button>':'');
  }
  function pickModel(value){
    state.exactModel=value;state.provider='all';state.groupFilter='all';state.shown=20;expandedSuppliers.clear();ownEvidenceShown=6;
    $('exactModel').value=value;$('providerFilter').value='all';renderGroupFilter();
    renderModelChoices();renderOwnFeed();renderResults();
  }
  function priceCells(row) {
    const q=quoted(row,state.currency);
    if(!q || !state.catalogFresh || row.pricing_available===false || ![0,1].includes(row.quota_type) || providerById(row.provider_id).status!=='ok' || row.price_scope==='public_base') return '<span class="market-dim">当前分组单价未知</span>';
    if(row.quota_type===1) return '<span>每次 <b>'+esc(money(q.request,state.currency))+'</b></span>';
    return ['input','output','cache_read','cache_write'].map((k,i)=>'<span>'+['输入','输出','缓存读','缓存写'][i]+' <b>'+esc(money(q[k],state.currency))+'</b></span>').join('');
  }
  function compactEvidence(r) {
    const labels={observed:'近期完成较稳定',attention:'需要留意',unknown:'样本不足 / 未知'};
    const cls=r.kind==='observed'?'positive':r.kind==='attention'?'caution':'muted';
    const pct=r.total&&r.dated ? (100*r.ratio).toFixed(0)+'% · '+r.c+'/'+r.total+' 完成' : '无近期有效结果样本';
    return '<span class="market-signal '+cls+'">'+labels[r.kind]+'</span><small>'+esc(pct)+'</small>';
  }
  function publicEvidence(row,ownIndex) {
    const links=(row.configured_routes||[]).filter(r=>r.group_association?.status==='owner_declared');
    const evidence=links.map(r=>ownIndex.get(JSON.stringify([r.route_id,r.model_key,row.model_name,row.group]))).filter(Boolean);
    let personal='';
    if(!state.ownFresh) personal='本机记录未刷新';
    else if(evidence.length===1) return compactEvidence(evidence[0]);
    else if(evidence.length>1) personal=evidence.length+' 条已登记线路，查看各自记录';
    else personal=isRegistered(row)?'已登记 · 暂无匹配近期记录':row.configured?'同名线路 · 分组未确认':'尚未配置';
    return '<span class="market-signal muted">'+esc(personal)+'</span>';
  }
  function renderCompactQuotes(rows) {
    const index=new Map();
    for(const route of state.ownRoutes||[]) for(const m of route.models||[]) {
      if(m.group_status==='owner_declared' && m.group && !route.ambiguous)
        index.set(JSON.stringify([route.route_id,m.model_key,m.model_name,m.group]),ownEvidence(route,m));
    }
    const suppliers=new Map();
    rows.forEach((r,i)=>{if(!suppliers.has(r.provider_id))suppliers.set(r.provider_id,[]);suppliers.get(r.provider_id).push({r,i});});
    const selected=state.exactModel;
    $('comparisonHint').textContent=!selected?'':(!state.catalogFresh?'报价未刷新，当前价格与监控暂不参与比较。':'同型号 · 100次请求参考费用。最低价只代表已知报价，不代表一定可用。');
    $('quoteComparison').innerHTML=[...suppliers].map(([id,items])=>{
      const first=items[0].r, costs=items.map(x=>metricValue(x.r,'comparison',state.currency)).filter(x=>x!==null);
      const min=costs.length?Math.min(...costs):null;
      const states=items.map(x=>monitorState(x.r));
      const normal=states.filter(x=>x==='healthy').length, warn=states.filter(x=>x==='warning'||x==='error').length;
      const own=items.filter(x=>isRegistered(x.r)).length;
      const open=expandedSuppliers.has(id);
      const rowsHtml=items.map(({r,i})=>{
        const m=monitorState(r),mon=r.monitor;
        const label={healthy:'公开正常',warning:'公开波动',error:'公开异常',unknown:'未知 / 无充分样本'}[m];
        const rate=m!=='unknown'&&number(mon?.success_rate)!==null?fmt(mon.success_rate)+'%'+(mon.time_window?' · '+mon.time_window:''):'非本机实测';
        const cost=metricValue(r,'comparison',state.currency);
        return '<article class="market-compare-row"><div class="market-compare-name"><strong>'+esc(r.group)+'</strong></div><div class="market-compare-cost"><b>'+esc(cost===null?'未知':money(cost,state.currency))+'</b><small>100次参考</small></div><div class="market-compare-rates">'+priceCells(r)+'</div><div class="market-compare-state">'+publicEvidence(r,index)+'</div><div class="market-compare-state"><span class="market-signal '+(m==='healthy'?'positive':m==='warning'?'caution':m==='error'?'negative':'muted')+'">'+label+'</span><small>'+esc(rate)+'</small></div><button type="button" class="market-row-detail" data-quote-detail="'+i+'">详情</button></article>';
      }).join('');
      return '<details class="market-supplier-quote" data-supplier-id="'+esc(id)+'"'+(open?' open':'')+'><summary><div class="market-supplier-name"><strong>'+esc(first.provider)+'</strong><small>'+new Set(items.map(x=>x.r.group)).size+' 个分组 · '+own+' 个已登记</small><small>公开正常 '+normal+' · 异常/波动 '+warn+' · 未知 '+(items.length-normal-warn)+'</small></div><div class="market-supplier-cost"><b>'+esc(min===null?'未知':money(min,state.currency))+'</b><small>'+(min===null?'无可比报价':'已知最低 / 100次')+'</small></div><span class="market-supplier-chevron"></span></summary><div class="market-compare-head"><span>分组</span><span>100次参考</span><span>单价 / 百万 Token</span><span>我的调用记录</span><span>站方监控</span><span></span></div>'+rowsHtml+'</details>';
    }).join('');
  }
  function renderResults() {
    const rows = filteredRows();
    $('allQuoteDetails').hidden=true;
    $('quoteDetails').hidden=!state.exactModel;
    if(!state.exactModel) $('quoteDetails').open=false;
    $('supplierOverview').hidden=!state.exactModel;
    renderCatalogHistory();
    renderDiscovery(rows);
    renderCompactQuotes(rows);
    const cards = rows.map(row => [row]);
    state.declarationActions = [];
    state.directoryActions = [];
    $('resultCount').textContent = new Set(rows.map(r=>r.provider_id)).size + ' 家 · ' + rows.length + ' 条';
    $('resultCaption').textContent = !state.exactModel?'先选择一个具体型号，再比较各站分组。':(state.query ? '搜索「' + state.query + '」 · ' : '') + '当前显示 ' + rows.length + ' 条报价；点击站点展开分组。未知价格不参与排序。';
    $('marketEmpty').hidden = state.exactModel ? cards.length !== 0 : matchingModelIds().length !== 0;
    $('marketResults').innerHTML = cards.map(groupRows => {
      const first = groupRows[0];
      const provider = providerById(first.provider_id);
      const status = !state.catalogFresh ? '上次快照 · 当前未刷新' : first.pricing_available === false ? '仅监控记录 · 无匹配报价' : provider.status === 'ok' ? '公开价格目录已更新' : provider.status === 'stale' ? '显示旧报价，需复核' : '价格暂不可读';
      const observationState = monitorState(first);
      const monitorPill = first.monitor ? '<span class="market-pill status-' + esc(observationState) + '">' + esc(observationState === 'unknown' ? '监控未知／旧数据' : first.monitor.label || '已监控') + '</span>' : '<span class="market-pill warn">未匹配监控</span>';
      const pills = [
        isRegistered(first) ? '<span class="market-pill good">有线路登记为此组 · 权限未核验</span>' : first.configured ? '<span class="market-pill warn">仅同名线路 · 非本组已用证明</span>' : '<span class="market-pill warn">本机尚未配置</span>',
        first.quota_type === 1 ? '<span class="market-pill">按次</span>' : first.quota_type === 0 ? '<span class="market-pill">按量</span>' : '<span class="market-pill warn">计费类型未知</span>',
        monitorPill,
        ...(Array.isArray(first.protocols)?first.protocols:[]).map(p => '<span class="market-pill">' + esc(p) + '</span>')
      ].filter(Boolean).join('');
      const configuredRoutes = Array.isArray(first.configured_routes) ? first.configured_routes : [];
      const routeDetails = configuredRoutes.length ? configuredRoutes.map(route => {
        const association = route.group_association;
        const otherGroup = association?.status === 'declared_elsewhere';
        const activity = otherGroup ? null : (route.activity || null);
        const healthCount = activity ? Number(activity.completed || 0) + Number(activity.failed || 0) + Number(activity.interrupted || 0) : 0;
        const hasUsage = activity && Number(activity.requests || 0) > 0;
        let activityText = '近30天暂无调用记录';
        if (activity && healthCount > 0) {
          const settled = Number(activity.completed || 0) + Number(activity.failed || 0);
          const normalRate = settled > 0 ? (Number(activity.completed || 0) * 100 / settled).toFixed(1) + '%' : '样本不足';
          activityText = '近30天已结束调用正常率（不含中断） ' + normalRate + '：正常结束 ' + fmt(activity.completed || 0) + ' · 异常 ' + fmt(activity.failed || 0) + ' · 中断 ' + fmt(activity.interrupted || 0);
          const errorLabels = {ProviderErrorMarker:'上游错误提示',TimeoutError:'超时',ReadTimeout:'读取超时',ConnectTimeout:'连接超时',HTTPStatusError:'HTTP 状态错误',RuntimeError:'运行错误',ValueError:'返回数据错误'};
          const errors = Object.entries(activity.error_types || {}).sort((a,b) => Number(b[1])-Number(a[1])).slice(0,3);
          if (errors.length) activityText += ' · 异常类型：' + errors.map(([name,count]) => (errorLabels[name] || name) + ' ' + fmt(count)).join('、');
        } else if (hasUsage) {
          activityText = '近30天用量账本：' + fmt(activity.requests) + ' 次记录';
        }
        if (hasUsage) {
          activityText += ' · 输入 ' + fmt(activity.prompt || 0) + ' / 输出 ' + fmt(activity.completion || 0) + ' Token';
          if (Number(activity.cache_read || 0)) activityText += ' · 缓存读 ' + fmt(activity.cache_read);
          if (Number(activity.cache_write || 0)) activityText += ' · 缓存写 ' + fmt(activity.cache_write);
          if (Number(activity.estimated || 0)) activityText += ' · 估算 ' + fmt(activity.estimated) + ' 次';
          if (!healthCount) activityText += ' · 旧记录没有结果状态';
          if (number(activity.cost_cny) !== null && number(activity.cost_cny) >= 0) activityText += ' · 小本本单价估算 ¥' + fmt(activity.cost_cny) + '（' + (activity.cost_basis === 'call' ? '按次' : '按量') + '）';
        }
        if (activity && activity.last_seen) activityText += ' · 最近追踪 ' + date(activity.last_seen);
        else if (activity && activity.last_day) activityText += ' · 最近记账 ' + esc(activity.last_day);
        let associationHtml = '';
        if (association) {
          const labels = {ambiguous_quote:'该组报价重复，不能确认关联',unassigned:'实际分组待确认，不是本组已配置',owner_declared:(association.scope === 'route' ? '整条线路已登记为此分组' : '已登记为此分组') + '（未核实权限）',identity_changed:'地址、凭据或模型已改变，旧关联待确认',declared_elsewhere:'已登记其他分组：' + (association.group || '') + '（非此报价组）'};
          associationHtml = '<div class="market-route-meta">' + esc(labels[association.status] || '分组待确认') + '</div>';
          if ((association.ticket || association.route_ticket) && association.status === 'owner_declared') {
            const scope = association.scope === 'route' ? 'route' : 'model';
            const action = {provider_id:first.provider_id,group:first.group,route_id:route.route_id,model_key:route.model_key,model_name:first.model_name,ticket:scope === 'route' ? association.route_ticket : association.ticket,clear:true,scope,routeName:route.route_name || route.route_id};
            if (action.ticket) {
            const index = state.declarationActions.push(action) - 1;
            associationHtml += '<button type="button" class="market-declare" data-declaration-index="' + index + '">' + (scope === 'route' ? '撤销整条线路登记' : '撤销分组登记') + '</button>';
            }
          }
          const choices = declarationOptions(first,route);
          if (choices.length) {
            const options = choices.map(action=>'<option value="' + (state.declarationActions.push(action)-1) + '">' + esc(action.group + (action.scope === 'route' ? ' · 整条线路 ' + action.coverage + '/' + action.total + ' 个模型列在该组' : ' · 仅此模型')) + '</option>').join('');
            const legacy = association.legacy_groups || [];
            const note = legacy.length ? '<div class="market-route-meta">旧逐模型登记：' + esc(legacy.join('、')) + '。统一登记后以新记录为准；旧记录保留。</div>' : '';
            associationHtml += '<div class="market-group-choice">' + note + '<label>这条线路实际使用的分组<select aria-label="实际使用的分组" data-group-choice><option value="">请选择实际分组（不默认当前报价）</option>' + options + '</select></label><button type="button" class="market-declare" data-group-submit disabled>保存所选分组</button></div>';
          }
        }
        const directory = route.directory_evidence;
        let directoryHtml = '';
        if (directory && !otherGroup) {
          const labels = {unchecked:'本 Key 的模型目录尚未核验',listed:'本 Key 请求的目录包含此模型 ID',not_listed:'本 Key 请求的目录未列出此模型 ID',unavailable:'本 Key 的模型目录暂不可读'};
          directoryHtml = '<div class="market-route-meta">' + esc(labels[directory.status] || labels.unchecked) + (directory.checked_at ? ' · ' + esc(date(directory.checked_at)) : '') + '（不证明分组、余额或实际调用权限）</div>';
          if (directory.ticket) {
            const index = state.directoryActions.push({provider_id:first.provider_id,route_id:route.route_id,model_key:route.model_key,model_name:first.model_name,ticket:directory.ticket,confirmed:true})-1;
            directoryHtml += '<button type="button" class="market-declare" data-directory-index="' + index + '">核验本 Key 模型目录</button>';
          }
        }
        return '<div class="market-route-entry"><div class="market-route-title">' + esc(route.route_name || route.route_id) + ' <span>' + esc(route.route_scope || '本机线路') + '</span></div><div class="market-route-meta">内部模型键：' + esc(route.model_key) + ' · ' + (route.protocol === 'anthropic' ? 'Anthropic' : 'OpenAI 兼容') + '</div><div class="market-route-meta">' + esc(otherGroup ? '本线路历史不归入此报价组' : (association?.status === 'owner_declared' ? '线路历史（含旧配置，非分组实测）：' : '同名线路历史（分组未确认）：') + activityText) + '</div>' + associationHtml + directoryHtml + '</div>';
      }).join('') : (first.configured ? '<div class="market-route-meta">本机存在同名配置，但无法解析到具体线路。</div>' : '<div class="market-route-meta">本机尚未配置这个站点与模型 ID。</div>');
      const routePanel = '<div class="market-route-details">' + routeDetails + '<div class="market-route-caveat">匹配范围仅为站点地址 + 上游模型 ID；分组登记仅表示主人确认对应关系，不验证权限或余额；角色专属线路不开放此操作。历史用量按原线路 ID 和内部模型键统计，可能包含旧地址或旧凭据，不代表当前分组实测或回答质量。</div></div>';
      const estimate = metricValue(first, 'comparison', state.currency);
      const costPanel = '<div class="market-comparison-cost"><span>100次请求参考费用 · 此报价组</span><strong>' + esc(estimate === null ? '暂不能估算' : money(estimate,state.currency)) + '</strong><small>' + (estimate === null ? '当前口径报价或所需费率不完整' : state.comparisonMode === 'cached' ? '按共同缓存结构估算' : '按共同文本用量，不计缓存') + '</small></div>';
      const groups = groupRows.map(row => {
        let html = '<div class="market-group"><div class="market-group-top"><span class="market-group-name">' + esc(row.group) + (row.auto_group ? ' · 默认推荐组' : '') + '</span><span class="market-group-ratio">' + (row.pricing_available === false ? '仅监控 · 无公开报价' : row.price_scope === 'public_base' ? '公开基础价 · 实际分组价格未知，不参与分组排序' : row.group_ratio === null ? '分组倍率未公布' : '分组倍率 ' + fmt(row.group_ratio) + '×') + '</span></div>';
        html += '<div class="market-price-line">' + priceText(row) + '</div>';
        if (row.monitor && row.monitor.latency_ms !== null && row.monitor.latency_ms !== undefined) html += '<div class="market-group-desc">监控响应耗时 ' + esc(fmt(row.monitor.latency_ms)) + ' ms</div>';
        if (row.group_description) html += '<div class="market-group-desc">' + esc(row.group_description) + '</div>';
        if (row.billing_expr) html += '<details class="market-formula"><summary>查看原始计费公式</summary><code>' + esc(row.billing_expr) + '</code></details>';
        html += '</div>';
        return html;
      }).join('');
      const monitor = first.monitor;
      let monitorText = '实时监控尚未接入';
      if (monitor) {
        const bits = [observationState === 'unknown' ? '状态未知／旧数据' : monitor.label || '已监控'];
        if (monitor.group) bits.push('监控组 ' + monitor.group);
        bits.push(monitor.sample_kind === 'probe' ? '公开探测，名称匹配不证明分组或本 Key 实测' : '公开模型监控，非本 Key 或分组实测');
        if (observationState !== 'unknown' && number(monitor.success_rate) !== null) bits.push(fmt(monitor.success_rate) + (monitor.sample_kind === 'probe' ? '% 探测可用率' : '% 成功率'));
        if (provider.monitor_status==='ok' && number(monitor.reported_success_rate)!==null) bits.push('站方报告 '+fmt(monitor.reported_success_rate)+'%（样本数未知，不计为正常）');
        if (provider.monitor_status==='ok' && number(monitor.first_token_avg_ms)!==null) bits.push('首 token 均值 '+fmt(monitor.first_token_avg_ms)+' ms');
        if (number(monitor.total_requests) !== null) bits.push(fmt(monitor.total_requests) + ' 次请求');
        if (monitor.sample_kind === 'probe' && number(monitor.probe_checks) !== null) bits.push(fmt(monitor.probe_checks) + ' 次探测');
        if (number(monitor.average_use_time_sec) !== null) bits.push(fmt(monitor.average_use_time_sec) + ' 秒均耗时');
        if (number(monitor.first_token_p50_ms) !== null) bits.push('首 token P50 ' + fmt(monitor.first_token_p50_ms) + ' ms');
        if (number(monitor.empty_rate) !== null) bits.push('空响应 ' + fmt(monitor.empty_rate) + '%');
        if (monitor.sample_sufficient === false) bits.push('样本不足');
        if (monitor.time_window) bits.push(monitor.time_window);
        if (number(monitor.updated_at) !== null) bits.push('更新 ' + date(number(monitor.updated_at)));
        else if (monitor.updated_at) bits.push('更新 ' + String(monitor.updated_at));
        monitorText = '监控：' + bits.join(' · ');
      } else if (provider.monitor_status === 'ok') monitorText = '监控页有数据，但未匹配到此模型';
      return '<article class="market-card"><div class="market-card-head"><div><div class="market-card-provider">' + esc(first.provider) + (first.vendor ? ' · ' + esc(first.vendor) : '') + '</div><div class="market-card-model">' + esc(first.model_name) + '</div></div></div><div class="market-card-meta">' + pills + '</div>' + costPanel + routePanel + '<div class="market-groups">' + groups + '</div><div class="market-card-links">' + link(first.price_url,'价格页') + (first.monitor_url ? link(first.monitor_url,'监控页') : '') + '<span class="market-card-status">' + esc(status) + ' · ' + esc(monitorText) + '</span></div></article>';
    }).join('');
    $('showMore').hidden = true;
    $('showMore').textContent = '再显示 ' + Math.min(20,cards.length-state.shown) + ' 条线路';
  }
  function providerState(provider) {
    const labels = {
      ok: '公开报价已读取 · ' + provider.model_count + ' 个模型',
      stale: '本次更新失败，显示旧报价 · ' + provider.model_count + ' 个模型',
      auth_or_private: provider.message || '价格接口需要授权或当前路径不公开',
      needs_review: '价格入口发生跳转，待确认地址',
      connection_error: '暂时无法连接，待复查',
      not_found: '公开接口路径未找到',
      timeout: '读取超时',
      invalid_data: '返回格式暂不支持',
      upstream_error: provider.message || '上游暂时返回错误',
      unavailable: provider.message || '暂时无法读取',
      not_integrated: '尚未接入公开价格接口'
    };
    return labels[provider.status] || provider.message || '待检查';
  }
  function renderProviders() {
    $('providerDirectory').innerHTML = state.providers.map(provider => {
      const monitorText = provider.monitor_status === 'ok' ? '监控已读取 · ' + provider.monitor_count + ' 条' : provider.monitor_status === 'stale' ? '监控显示旧数据' : provider.monitor_status === 'unavailable' ? (provider.monitor_message || '监控暂时读不到') : (provider.monitor_message || '监控数据待接入');
      const groups=Array.isArray(provider.monitor_group_observations)?provider.monitor_group_observations:[];
      const groupText=groups.length?'<details class="market-formula"><summary>'+groups.length+' 个公开分组汇总（非模型实测）</summary>'+groups.map(g=>'<div class="provider-state">'+esc(g.group)+' · '+esc(g.fresh && number(g.reported_rate)!==null?'站方报告 '+fmt(g.reported_rate)+'%（样本数未知）':'旧数据／未知')+'</div>').join('')+'</details>':'';
      return '<div class="provider-item"><span class="provider-indicator ' + esc(provider.status) + '"></span><div class="provider-info"><button type="button" class="provider-name market-provider-link" data-provider-browse="'+esc(provider.id)+'">' + esc(provider.name) + (provider.configured ? ' · 已配置' : '') + '</button><div class="provider-state">价格：' + esc(providerState(provider)) + (provider.fetched_at ? ' · ' + date(provider.fetched_at) : '') + '</div><div class="provider-state">状态：' + esc(monitorText) + (provider.monitor_fetched_at ? ' · ' + date(provider.monitor_fetched_at) : '') + '</div>'+groupText+'</div><div class="provider-links">' + link(provider.price_url,'价格入口') + (provider.monitor_url ? link(provider.monitor_url,'监控') : '') + '</div></div>';
    }).join('');
  }
  function renderSummary(payload) {
    const ok = state.providers.filter(p => p.status === 'ok').length;
    const uniqueModels = new Set(state.models.map(row => row.provider_id + '|' + row.model_name)).size;
    $('providerCount').textContent = ok + '/' + state.providers.length;
    $('modelCount').textContent = state.models.filter(r=>r.pricing_available !== false).length.toLocaleString('zh-CN');
    const monitorSources = state.providers.filter(p => p.monitor_status === 'ok').length;
    $('monitorCount').textContent = monitorSources + '/' + state.providers.filter(p => p.monitor_url).length;
    const times = state.providers.flatMap(p => [p.fetched_at,p.monitor_fetched_at]).filter(Boolean);
    $('updatedAt').textContent = times.length ? date(Math.max(...times)) : '未获取';
    $('providerSummary').textContent = state.providers.length + ' 家收藏';
    if (payload.refresh_limited) $('marketError').textContent = '刚刚刷新过，暂时沿用已有缓存；稍后可以再次刷新。';
    else if (state.providers.some(p => p.status !== 'ok' && p.status !== 'stale')) $('marketError').textContent = '部分站点没有公开价格接口或暂时读不到；这不代表它们的模型不可用。';
    else $('marketError').textContent = '';
    $('marketError').hidden = !$('marketError').textContent;
  }
  function ownQuoteText(model) {
    const labels={unassigned:'未确认实际分组，不能确定价格',source_unknown:'报价来源暂不可读或已过期',ambiguous:'此组报价重复，不能确认单价',not_listed:'登记组暂无此模型报价',unknown_price:'此组计费规则或价格未公布'};
    const q=model.group_quote;
    const currency=q?.price_quote?.[state.currency] ? state.currency : q?.price_quote?.cny ? 'cny' : 'nominal';
    const rates=q?.price_quote?.[currency];
    if (!rates) return esc(labels[model.group_price_status] || '分组报价尚未核实');
    const unit=(currency==='cny'?'人民币充值参考价':'名义美元额度价')+(currency!==state.currency?'（当前口径未知，不参与排序）':'');
    const estimate=q.comparison_quote?.[currency]?.[state.comparisonMode];
    const amounts=q.quota_type===1 ? '每次 '+money(rates.request,currency) :
      '每百万 Token：输入 '+money(rates.input,currency)+' · 输出 '+money(rates.output,currency)+
      ' · 缓存读 '+money(rates.cache_read,currency)+' · 缓存写 '+money(rates.cache_write,currency);
    return esc(unit+' · '+amounts+(number(estimate)!==null?' · 100次参考 '+money(estimate,currency):''));
  }
  function ownGroupControls(route) {
    const g=route.group_management;
    if (!g) return '';
    const choices=(g.choices||[]).map(a=>{
      const index=state.ownGroupActions.push({...a,routeName:route.route_name})-1;
      return '<option value="'+index+'">'+esc(a.group+' · '+a.coverage+'/'+a.total+' 个模型列在该组'+(a.description?' · '+a.description:''))+'</option>';
    }).join('');
    let html='<div class="market-own-group-controls"><p class="market-own-note">'+esc(g.current_group?'实际分组登记：'+g.current_group:g.status==='identity_changed'?'线路身份已变化，旧登记待确认':g.legacy_groups?.length?'旧逐模型登记：'+g.legacy_groups.join('、'):'实际分组待登记')+'</p>';
    if (choices) html+='<label>整条线路实际分组<select aria-label="库存实际分组" data-own-group-choice><option value="">请选择实际分组</option>'+choices+'</select></label><button class="market-declare" type="button" data-own-group-save disabled>保存分组登记</button>';
    if (g.clear) {
      const index=state.ownGroupActions.push({...g.clear,routeName:route.route_name})-1;
      html+='<button type="button" class="market-declare" data-own-group-clear="'+index+'"'+(declarationBusy||state.busy?' disabled':'')+'>撤销整条线路登记</button>';
    }
    return html+'</div>';
  }
  // Historical outcomes use their own denominator, separate from usage.
  const count = v => Number.isSafeInteger(v) && v >= 0 ? v : 0;
  let ownEvidenceShown=6;
  function ownEvidence(route, model) {
    const r=model.recent_activity;
    const c=count(r?.completed), f=count(r?.failed), i=count(r?.interrupted);
    const total=c+f+i;
    const age=state.ownGeneratedAt+(performance.now()-state.ownLoadedAt)/1000-number(r?.last_seen);
    const dated=state.ownGeneratedAt>0 && number(r?.last_seen)>0 && Number.isFinite(age) && age>=0 && age<=172800;
    const ratio=total?c/total:0;
    const issue=route.ambiguous || model.group_status==="identity_changed" ||
        ["not_listed","unavailable"].includes(model.directory_evidence?.status);
    const kind=issue || (dated && (f>0 || i>0) && ratio<0.9) ? "attention" :
        dated && total>=10 && ratio>=0.9 ? "observed" : "unknown";
    return {route,model,c,f,i,total,ratio,kind,dated,issue};
  }
  function ownCost(model) {
    if(!state.ownFresh||model.group_price_status!=='quoted')return null;
    const v=number(model.group_quote?.comparison_quote?.[state.currency]?.[state.comparisonMode]);
    return v!==null&&v>=0?v:null;
  }
  function renderOwnEvidence(routes) {
    const area=$("ownEvidenceRows"), more=$("ownEvidenceMore");
    if(state.ownFresh!==true){
      area.replaceChildren();more.hidden=true;
      $("ownEvidenceSummary").textContent="家庭记录尚未刷新，暂不提供近期判断。";
      return;
    }
    const rows=routes.flatMap(route=>route.models.map(model=>ownEvidence(route,model)));
    const totals={observed:0,attention:0,unknown:0};
    rows.forEach(r=>totals[r.kind]++);
    $("ownEvidenceSummary").textContent=rows.length+" 个匹配配置 · "+totals.observed+" 有较充分完成证据 · "+totals.attention+" 需留意 · "+totals.unknown+" 样本不足或未知"+(state.ownGeneratedAt?" · 快照 "+date(state.ownGeneratedAt):" · 快照时间未知");
    const rank={observed:0,attention:1,unknown:2};
    const filter=$("ownEvidenceFilter").value;
    const sort=$("ownSort").value;
    const cost=r=>ownCost(r.model);
    const visible=rows.filter(r=>filter==="all"||r.kind===filter).sort((a,b)=>{
      if(sort==="price") {
        const x=cost(a),y=cost(b);
        if(x===null && y!==null)return 1;
        if(x!==null && y===null)return -1;
        if(x!==null && y!==null && x!==y)return x-y;
      }
      if(sort==="usage") {
        const x=count(a.model.recent_activity?.requests),y=count(b.model.recent_activity?.requests);
        if(x!==y)return y-x;
      }
      return rank[a.kind]-rank[b.kind] || Number(b.dated)-Number(a.dated) ||
        b.total-a.total || a.route.route_name.localeCompare(b.route.route_name,"zh-CN");
    });
    area.innerHTML=visible.slice(0,ownEvidenceShown).map(r=>{
      const m=r.model;
      const estimate=ownCost(m);
      const countText="结果记录 "+r.total+" · 完成 "+r.c+" · 失败 "+r.f+" · 中断 "+r.i;
      const history=r.total?countText+" · "+(r.dated?"最近 "+date(m.recent_activity.last_seen):"最近结果时间未知或过期"):"暂无明确结果记录";
      const flags=r.issue?" · 当前目录或线路身份有待核实":"";
      const ledger=count(m.recent_activity?.requests);
      return '<article class="market-evidence-card" data-evidence="'+r.kind+'"><div class="market-own-main"><div class="market-compare-name"><strong>'+esc(r.route.provider)+'</strong><span>'+esc(r.route.route_name+(m.group?" · "+m.group:" · 分组待确认"))+'</span><small>'+esc(m.model_name)+'</small></div><div class="market-compare-cost"><b>'+esc(estimate===null?"未知":money(estimate,state.currency))+'</b><small>100次参考</small></div><div class="market-compare-state">'+compactEvidence(r)+'</div></div>'+
        '<p class="market-evidence-price">'+ownQuoteText(m)+'</p><p>'+esc(history+flags)+'</p><p>'+esc(m.recent_activity&&Number.isSafeInteger(m.recent_activity.requests)?"用量账本 "+ledger+" 次（独立口径）":"暂无用量账本数据")+'</p></article>';
    }).join("")||'<p class="market-own-note">没有符合筛选的已保存口粮。</p>';
    more.hidden=visible.length<=ownEvidenceShown;
  }
  function renderOwnFeed() {
    const query=searchText($('ownFeedSearch').value.trim());
    const routes=(state.ownRoutes || []).map(route=>({...route,models:route.models.filter(model=>
      (state.exactModel ? model.model_name===state.exactModel : searchText([route.route_name,route.provider,model.model_name,model.model_key,model.group].join(' ')).includes(query)))})).filter(route=>route.models.length);
    $('ownFeedOverview').hidden=!state.exactModel;
    renderOwnEvidence(state.exactModel?routes:[]);
    state.ownChecks=(state.ownFresh?routes:[]).filter(r=>r.directory_check).map(r=>({name:r.route_name,body:r.directory_check})).slice(0,8);
    $('ownCheckBatch').disabled=declarationBusy || state.busy || !state.ownChecks.length;
    $('ownCheckBatch').textContent='核验搜索命中的 '+state.ownChecks.length+' 条线路目录'+(routes.filter(r=>r.directory_check).length>8?'（本次最多8条）':'');
    const suppliers=new Map();
    for (const route of routes) {
      const id=route.provider_id ? 'provider:'+route.provider_id : 'endpoint:'+(route.endpoint_bucket||route.route_id);
      if (!suppliers.has(id)) suppliers.set(id,{name:route.provider,provider_id:route.provider_id,endpoints:new Map()});
      const supplier=suppliers.get(id), endpoint=route.endpoint_bucket||route.route_id;
      if (!supplier.endpoints.has(endpoint)) supplier.endpoints.set(endpoint,[]);
      supplier.endpoints.get(endpoint).push(route);
    }
    $('ownFeedCount').textContent=suppliers.size+' 家 · '+routes.length+' 个分组线路 · '+routes.reduce((n,r)=>n+r.models.length,0)+' 个模型配置';
    state.ownGroupActions=[];
    const groupLabels={owner_declared:'已登记',group_not_in_catalog:'登记组暂未匹配目录',identity_changed:'线路身份改变，待确认',unassigned:'分组未登记',unknown:'分组未知'};
    const renderRoute=route=>'<details class="market-own-route"><summary><strong>'+esc(route.group_management?.current_group||route.route_name)+'</strong><span>'+esc(route.group_management?.current_group?'线路别名：'+route.route_name:'实际分组待确认 · '+route.provider)+' · '+route.models.length+' 个模型'+(route.ambiguous?' · 线路身份不明确':'')+'</span></summary>'+
      ownGroupControls(route)+
      (route.discovery ? '<p class="market-own-note">本 Key 目录 '+esc(route.discovery.directory_count)+' 个 ID · '+esc(route.discovery.new_count)+' 个未配置 ID · '+esc(date(route.discovery.checked_at))+'</p>'+
        '<p class="market-own-note">未配置且有公开目录佐证：'+esc(route.discovery.public_new_count||0)+' 个（非实际可用证明）</p>'+
        (route.discovery.public_new_ids?.length ? '<div class="market-own-model">'+route.discovery.public_new_ids.map(id=>'<span>'+esc(id)+'</span>').join('')+'</div>' : '')+
        (route.discovery.public_new_count>60 ? '<p class="market-own-note">仅展示前60个公开匹配 ID。</p>' : '') : '')+
      route.models.map(model=>{
        const a=model.activity;
        const settled=a ? Number(a.completed||0)+Number(a.failed||0) : 0;
        const history=settled ? '近30天正常结束 '+fmt(a.completed||0)+' / '+fmt(settled)+'（不含中断）' : '暂无可判断的历史结果';
        const recent=model.recent_activity;
        const n=recent ? Number(recent.completed||0)+Number(recent.failed||0) : 0;
        const recentText=n ? '今天及昨天：正常 '+fmt(recent.completed||0)+' / '+fmt(n)+'（不含中断）' : '今天及昨天：无正常结束或失败样本';
        const interrupted=recent && recent.interrupted ? ' · 中断 '+fmt(recent.interrupted) : '';
        const observed=recent?.last_seen ? ' · 最后结果 '+date(recent.last_seen) : '';
        const e=model.directory_evidence;
        const labels={listed:'本 Key 目录列出',not_listed:'本 Key 目录未列出',unavailable:'目录读取失败',unchecked:'尚未核验本 Key 目录'};
        const publicText=model.public_directory==='listed'?'公开报价目录列出':model.public_directory==='not_listed'?'当前公开报价目录未列出':'公开报价目录未知';
        const q=model.group_quote;
        const obs=q?.monitor;
        const sourceOk=providerById(route.provider_id).monitor_status==='ok';
        const monitor=sourceOk && obs?.status && obs.status!=='unknown' ? '公开监控：'+(obs.label||obs.status)+(number(obs.success_rate)!==null?' · '+fmt(obs.success_rate)+'%':'')+' · '+(obs.time_window||'')+'（非本 Key 实测）' : sourceOk && number(obs?.reported_success_rate)!==null ? '站方报告 '+fmt(obs.reported_success_rate)+'%（样本数未知，非本 Key 实测）' : '无可判断的匹配公开监控';
        return '<div class="market-own-model"><strong>'+esc(model.model_name)+'</strong><span>'+esc((groupLabels[model.group_status]||'分组未知')+(model.group?' · '+model.group:''))+'</span><span class="market-own-price">'+ownQuoteText(model)+'</span>'+
          (q?.group_description?'<span>站方分组介绍：'+esc(q.group_description)+'</span>':'')+
          '<span>'+esc(publicText)+' · '+esc(e ? (labels[e.status]||labels.unchecked)+(e.checked_at?' · '+date(e.checked_at):'') : '不支持目录核验')+'</span><span>'+esc(monitor)+'</span><span>'+esc(recentText+interrupted+observed)+'</span><span>'+esc(history)+'</span></div>';
      }).join('')+'</details>';
    $('ownFeedRoutes').innerHTML=[...suppliers.values()].map(supplier=>{
      const groups=[...supplier.endpoints.values()];
      const total=groups.reduce((n,g)=>n+g.length,0);
      return '<section class="market-own-supplier"><header><strong>'+esc(supplier.name)+'</strong><span>'+groups.length+' 个保存地址 · '+total+' 个分组线路</span></header>'+
        groups.map((group,i)=>{
          const source=group.find(r=>!r.ambiguous && r.route_id);
          return '<div class="market-own-endpoint"><div class="market-own-endpoint-heading"><p class="market-own-note">'+(groups.length>1?'地址 '+(i+1)+' · ':'同一保存地址 · ')+group.length+' 个独立线路</p>'+
            (source?'<a class="market-own-settings" href="/settings?group_for='+esc(encodeURIComponent(source.route_id))+'">＋ 同址新增分组</a>':'')+'</div>'+group.map(renderRoute).join('')+'</div>';
        }).join('')+'</section>';
    }).join('') || '<p class="market-own-note">没有匹配的已保存线路。</p>';
  }
  function render(payload) {
    const previous = $('providerFilter').value;
    $('providerFilter').innerHTML = '<option value="all">全部站点</option>' + state.providers.map(p => '<option value="' + esc(p.id) + '">' + esc(p.name) + '</option>').join('');
    $('providerFilter').value = state.providers.some(p => p.id === previous) ? previous : 'all';
    state.provider = $('providerFilter').value;
    renderGroupFilter();
    state.profile = payload.comparison_profile || null;
    const profile = state.profile;
    const cacheOption = $('comparisonMode').querySelector('option[value="cached"]');
    cacheOption.disabled = !(profile && profile.cache_profile_available);
    if (cacheOption.disabled && state.comparisonMode === 'cached') {
      state.comparisonMode = 'plain'; $('comparisonMode').value = 'plain'; resetPriceCap();
    }
    $('comparisonProfile').textContent = profile && profile.source === 'home_chat'
      ? '近7天家庭聊天 ' + fmt(profile.samples) + ' 次记账样本（含估算 ' + fmt(profile.estimated) + ' 次）。平均每次输入约 ' + fmt(Math.round(profile.prompt)) + '、输出约 ' + fmt(Math.round(profile.completion)) + ' Token。各线路使用相同用量。'
      : '家庭用量不足，暂用示例：每次输入 10,000、输出 500 Token，不计缓存。';
    renderSummary(payload || {});
    renderProviders();
    state.publicHistory=payload.public_history||{};
    state.ownRoutes=Array.isArray(payload.own_routes) ? payload.own_routes : [];
    state.ownGeneratedAt=number(payload.generated_at);
    state.ownLoadedAt=performance.now();
    state.ownFresh=true; state.catalogFresh=true;
    refreshExactModel();
    renderOwnFeed();
    renderResults();
  }
  async function load(force) {
    if (state.busy) return;
    state.busy = true;
    $('refreshButton').disabled = true;
    $('refreshButton').textContent = force ? '正在刷新…' : '正在读取…';
    if (!state.models.length) $('marketResults').innerHTML = '<div class="market-loading"><span class="market-spinner"></span>正在读取公开价格目录…</div>';
    try {
      const response = await fetch(force ? '/api/model-market/refresh' : '/api/model-market/catalog', {
        method: force ? 'POST' : 'GET', credentials:'same-origin',
        headers: {'X-AH-Request':'1','Accept':'application/json'}
      });
      if (!response.ok) throw new Error('读取失败（HTTP ' + response.status + '）');
      const payload = await response.json();
      state.providers = Array.isArray(payload.providers) ? payload.providers : [];
      state.models = Array.isArray(payload.models) ? payload.models : [];
      render(payload);
    } catch (error) {
      state.ownFresh=false;state.catalogFresh=false;renderOwnFeed();renderResults();
      $('marketError').textContent = (error.message || '读取失败') + '。请稍后重试。';
      $('marketError').hidden = false;
      if (!state.models.length) $('marketResults').innerHTML = '<div class="market-empty"><strong>暂时没有拿到报价</strong><span>检查连接后点右上角刷新。</span></div>';
    } finally {
      state.busy = false;
      $('refreshButton').disabled = declarationBusy;
      $('refreshButton').textContent = '刷新报价';
      $('ownCheckBatch').disabled = declarationBusy || !state.ownChecks?.length;
    }
  }
  function applySearch(value) {
    state.query=value;state.exactModel='';state.provider='all';state.groupFilter='all';state.shown=20;ownEvidenceShown=6;modelChoicesShown=18;expandedSuppliers.clear();$('providerFilter').value='all';renderGroupFilter();
    $('modelSearch').value=value;$('ownFeedSearch').value=value;
    refreshExactModel();renderOwnFeed();renderResults();
  }
  $("ownFeedSearch").addEventListener("input",e=>applySearch(e.target.value));
  document.querySelectorAll("[data-own-query]").forEach(b=>b.addEventListener("click",()=>applySearch(b.dataset.ownQuery)));
  $("ownEvidenceFilter").addEventListener("change",()=>{ownEvidenceShown=6;renderOwnFeed();});
  $("ownSort").addEventListener("change",()=>{ownEvidenceShown=6;renderOwnFeed();});
  $("ownEvidenceMore").addEventListener("click",()=>{ownEvidenceShown+=12;renderOwnFeed();});
  $('exactModel').addEventListener('change',e=>pickModel(e.target.value));
  $('modelChoices').addEventListener('click',e=>{
    const btn=e.target.closest('button');if(!btn)return;
    if(btn.hasAttribute('data-model-choice'))pickModel(btn.dataset.modelChoice);
    else if(btn.hasAttribute('data-change-model'))pickModel('');
    else if(btn.hasAttribute('data-more-models')){modelChoicesShown+=18;renderModelChoices();}
  });
  $('quoteComparison').addEventListener('toggle',e=>{
    const node=e.target;if(!node.matches('.market-supplier-quote'))return;
    if(node.open)expandedSuppliers.add(node.dataset.supplierId);else expandedSuppliers.delete(node.dataset.supplierId);
  },true);

  $('quoteComparison').addEventListener('click',e=>{
    const btn=e.target.closest('[data-quote-detail]');
    if(!btn)return;
    $('quoteDetails').open=true;
    const card=$('marketResults').children[Number(btn.dataset.quoteDetail)];
    if(card){
      for(const item of $('marketResults').children)item.hidden=item!==card;
      $('allQuoteDetails').hidden=false;
      card.scrollIntoView({block:'start',behavior:'auto'});
    }
  });
  $('allQuoteDetails').addEventListener('click',()=>{
    for(const item of $('marketResults').children)item.hidden=false;
    $('allQuoteDetails').hidden=true;
  });
  $('ownFeedRoutes').addEventListener('change',e=>{
    if (!e.target.matches('[data-own-group-choice]')) return;
    e.target.closest('.market-own-group-controls').querySelector('[data-own-group-save]').disabled=declarationBusy||state.busy||!e.target.value;
  });
  $('ownFeedRoutes').addEventListener('click',async e=>{
    const button=e.target.closest('button[data-own-group-save],button[data-own-group-clear]');
    if (!button||declarationBusy||state.busy) return;
    const value=button.hasAttribute('data-own-group-clear') ? button.dataset.ownGroupClear : button.closest('.market-own-group-controls').querySelector('[data-own-group-choice]').value;
    if (value==='') return;
    const action=state.ownGroupActions[Number(value)];
    if (!action) return;
    const question=action.clear?'撤销线路「'+action.routeName+'」的「'+action.group+'」分组登记？旧逐模型记录不会恢复；不修改实际线路。':
      '将线路「'+action.routeName+'」整体登记为「'+action.group+'」？当前 '+action.coverage+'/'+action.total+' 个模型列在该组。旧逐模型记录将不再生效；不修改 Key、实际线路或证明权限。';
    if (!window.confirm(question)) return;
    declarationBusy=true; button.disabled=true; $('refreshButton').disabled=true; $('ownCheckBatch').disabled=true;
    try {
      const {coverage,total,description,routeName,...body}=action;
      const response=await fetch('/api/model-market/group-declaration',{method:'POST',credentials:'same-origin',headers:{'X-AH-Request':'1','Content-Type':'application/json','Accept':'application/json'},body:JSON.stringify(body)});
      if (!response.ok) {
        const payload=await response.json().catch(()=>({}));
        throw new Error(typeof payload.detail==='string'?payload.detail:'登记失败（HTTP '+response.status+'）');
      }
      $('ownCheckStatus').textContent=action.clear?'分组登记已撤销。':'分组登记已保存。';
      await load(false);
    } catch (error) {
      $('ownCheckStatus').textContent=error.message||'登记失败，请刷新重试';
    } finally {
      declarationBusy=false; $('refreshButton').disabled=state.busy; renderOwnFeed();
    }
  });
  $('ownCheckBatch').addEventListener('click',async () => {
    if (declarationBusy || state.busy || !state.ownChecks?.length) return;
    const checks=state.ownChecks.slice();
    if (!window.confirm('确认读取以下 '+checks.length+' 条已保存线路的模型目录？\n'+checks.map(c=>c.name).join('、')+'\n只发送目录 GET，不发聊天请求，不验证实际调用权限，不自动修改配置。')) return;
    declarationBusy=true; $('ownCheckBatch').disabled=true; $('refreshButton').disabled=true;
    let done=0, failed=0;
    try {
      for (const check of checks) {
        $('ownCheckStatus').textContent='正在读取 '+(done+failed+1)+' / '+checks.length+'：'+check.name;
        try {
          const response=await fetch('/api/model-market/directory-check',{method:'POST',credentials:'same-origin',headers:{'X-AH-Request':'1','Content-Type':'application/json','Accept':'application/json'},body:JSON.stringify(check.body)});
          if (!response.ok) {failed++;continue;}
          const result=await response.json();
          if (result.status==='listed'||result.status==='not_listed') done++; else failed++;
        } catch (_) {failed++;}
      }
      await load(false);
      $('ownCheckStatus').textContent='目录读取成功 '+done+' 条线路；未完成或不可读 '+failed+' 条。不是推理可用性测试。';
    } finally {
      declarationBusy=false; $('refreshButton').disabled=state.busy; renderOwnFeed();
    }
  });
  $('modelSearch').addEventListener('input', e => { applySearch(e.target.value); });
  $('providerFilter').addEventListener('change', e => { state.provider = e.target.value; state.groupFilter = 'all'; renderGroupFilter(); state.shown = 20; renderResults(); });
  $('groupFilter').addEventListener('change', e => { state.groupFilter = e.target.value; state.shown = 20; renderResults(); });
  $('onlyRegistered').addEventListener('change', e => { state.onlyRegistered = e.target.checked; state.shown = 20; renderResults(); });
  $('billingFilter').addEventListener('change', e => {
    state.billing = e.target.value;
    if (state.billing === 'request' && !state.priceSort.startsWith('request-') && !state.priceSort.startsWith('comparison-')) {
      state.priceSort = 'request-asc'; $('priceSort').value = state.priceSort; resetPriceCap();
    } else if (state.billing === 'token' && state.priceSort.startsWith('request-')) {
      state.priceSort = 'input-asc'; $('priceSort').value = state.priceSort; resetPriceCap();
    }
    updateCapLabel(); state.shown = 20; renderResults();
  });
  $('statusFilter').addEventListener('change', e => { state.status = e.target.value; state.shown = 20; renderResults(); });
  function resetPriceCap() { state.maxPrice = ''; $('maxPrice').value = ''; }
  function updateCapLabel() {
    $('priceCapLabel').textContent = state.priceSort.startsWith('comparison-') ? '100次口粮费最高不超过（选定币种）' : '所选单价最高不超过（选定币种）';
  }
  $('comparisonMode').addEventListener('change', e => {
    state.comparisonMode = e.target.value;
    if (state.priceSort.startsWith('comparison-')) resetPriceCap();
    state.shown = 20; renderOwnFeed(); renderResults();
  });
  $('currencyFilter').addEventListener('change', e => { state.currency = e.target.value; resetPriceCap(); state.shown = 20; renderOwnFeed(); renderResults(); });
  $('priceSort').addEventListener('change', e => {
    state.priceSort = e.target.value;
    state.billing = state.priceSort.startsWith('comparison-') ? 'all' : state.priceSort.startsWith('request-') ? 'request' : 'token';
    $('billingFilter').value = state.billing;
    resetPriceCap(); updateCapLabel(); state.shown = 20; renderResults();
  });
  $('maxPrice').addEventListener('input', e => { state.maxPrice = e.target.value; state.shown = 20; renderResults(); });
  $('onlyConfigured').addEventListener('change', e => { state.onlyConfigured = e.target.checked; state.shown = 20; renderResults(); });
  $('clearSearch').addEventListener('click', () => { applySearch(''); $('modelSearch').focus(); });
  document.querySelectorAll('[data-query]').forEach(button => button.addEventListener('click', () => {
    applySearch(button.dataset.query);
  }));
  $('discoveryProviders').addEventListener('click', e => {
    const button=e.target.closest('button[data-discovery-provider]');
    if (!button) return;
    state.provider=button.dataset.discoveryProvider;
    $('providerFilter').value=state.provider;
    state.groupFilter='all'; renderGroupFilter(); state.shown=20; expandedSuppliers=new Set(state.provider==='all'?[]:[state.provider]); renderResults();
  });
  $('resetFilters').addEventListener('click', () => {
    Object.assign(state,{provider:'all',groupFilter:'all',billing:'all',status:'all',onlyConfigured:false,onlyRegistered:false,priceSort:'comparison-asc',shown:20});
    renderOwnFeed();
    $('providerFilter').value='all'; renderGroupFilter();
    $('billingFilter').value='all'; $('statusFilter').value='all'; $('onlyConfigured').checked=false; $('onlyRegistered').checked=false;
    $('priceSort').value='comparison-asc'; resetPriceCap(); updateCapLabel(); renderResults();
  });
  $('marketResults').addEventListener('change', e => {
    if (!e.target.matches('[data-group-choice]')) return;
    const button = e.target.closest('.market-group-choice').querySelector('[data-group-submit]');
    button.disabled = !e.target.value;
  });
  $('marketResults').addEventListener('click', async e => {
    const button = e.target.closest('button[data-declaration-index],button[data-directory-index],button[data-group-submit]');
    if (!button || state.busy || declarationBusy) return;
    const checking = button.hasAttribute('data-directory-index');
    const choice = button.hasAttribute('data-group-submit') ? button.closest('.market-group-choice').querySelector('[data-group-choice]').value : null;
    if (choice === '') return;
    const action = checking ? state.directoryActions[Number(button.dataset.directoryIndex)] : state.declarationActions[Number(choice === null ? button.dataset.declarationIndex : choice)];
    if (!action) return;
    const scopeNote = action.scope === 'route' ? '整条线路登记，仅在站方确实列出该组的模型上显示对应关系；未公布倍率仍无可比报价。' + (action.clear ? '撤销后不会恢复旧逐模型登记。' : '当前 ' + action.coverage + '/' + action.total + ' 个模型列在该组，旧逐模型记录将不再生效。') : '仅此模型。';
    const question = checking ? '使用本机已保存的 Key 向当前相同站点查询模型目录？只发目录 GET 请求，不发送聊天内容、不切换线路，也不证明分组权限或余额。' : action.clear ? '撤销分组登记？' + scopeNote : '确认把线路「' + (action.routeName || action.route_id) + '」' + (action.scope === 'route' ? '整体' : '的模型「' + action.model_name + '」') + '登记为你选择的「' + action.group + '」？\n' + scopeNote + '\n此选择与当前报价卡无关，只登记对应关系，不会调用模型、换线路或证明权限。';
    if (!window.confirm(question)) return;
    declarationBusy = true; button.disabled = true;
    $('refreshButton').disabled = true;
    try {
      const {coverage,total,legacy,routeName,...body} = action;
      const response = await fetch(checking ? '/api/model-market/directory-check' : '/api/model-market/group-declaration', {
        method:'POST',credentials:'same-origin',headers:{'X-AH-Request':'1','Content-Type':'application/json','Accept':'application/json'},body:JSON.stringify(body)
      });
      if (!response.ok) {
        const payload = await response.json().catch(()=>({}));
        throw new Error(typeof payload.detail === 'string' ? payload.detail : (checking ? '目录核验失败' : '登记失败')+'（HTTP '+response.status+'）');
      }
      await load(false);
    } catch (error) {
      $('marketError').textContent = error.message || (checking ? '目录核验失败，请刷新重试' : '登记失败，请刷新重试');
      $('marketError').hidden = false;
    } finally {
      declarationBusy = false; button.disabled = false;
      $('refreshButton').disabled = state.busy;
      $('ownCheckBatch').disabled = state.busy || !state.ownChecks?.length;
    }
  });
  $('showMore').addEventListener('click', () => { state.shown += 20; renderResults(); });
  $('providerDirectory').addEventListener('click',e=>{
    const btn=e.target.closest('[data-provider-browse]');if(!btn)return;
    const provider=providerById(btn.dataset.providerBrowse);
    applySearch(provider.name||'');
    $('modelSearch').focus();$('modelSearch').scrollIntoView({block:'center'});
  });
  document.querySelectorAll('.market-jumps a').forEach(a=>a.addEventListener('click',()=>{
    const target=document.querySelector(a.getAttribute('href'));if(target?.tagName==='DETAILS')target.open=true;
    if(target?.id==='ownFeedOverview'&&!state.exactModel) $('modelSearch').focus();
  }));
  $('refreshButton').addEventListener('click', () => { if (!declarationBusy) load(true); });
  load(false);
})();