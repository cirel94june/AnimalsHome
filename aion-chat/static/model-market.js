(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const state = { providers: [], models: [], query: 'opus-4-6', onlyConfigured: false, provider: 'all', billing: 'all', shown: 80, busy: false };
  const esc = value => String(value == null ? '' : value).replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
  const number = value => Number.isFinite(Number(value)) ? Number(value) : null;
  const fmt = value => { const n = number(value); return n === null ? '未公布' : n.toLocaleString('zh-CN',{maximumFractionDigits:4}); };
  const date = ts => ts ? new Date(ts * 1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : '未获取';
  const link = (url,label) => /^https?:\/\//i.test(String(url || '')) ? '<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(label) + '</a>' : '';
  function formulaSummary(expr) {
    if (!expr) return '';
    const vars = [['cc1h','缓存写入 1h'],['cr','缓存读取'],['cc','缓存写入'],['p','输入'],['c','输出']];
    const found = [];
    for (const pair of vars) {
      const re = new RegExp('(?:^|[^A-Za-z0-9_])' + pair[0] + '\\s*\\*\\s*([0-9]+(?:\\.[0-9]+)?)','i');
      const match = String(expr).match(re);
      if (match) found.push(pair[1] + ' × ' + match[1]);
    }
    return found.join(' · ');
  }
  function priceText(row) {
    if (row.quota_type === 1) return '按次标价 ' + fmt(row.model_price) + '（站点计价单位）';
    if (row.billing_expr) {
      const parsed = formulaSummary(row.billing_expr);
      return parsed ? '站点计费系数：' + esc(parsed) : '站点提供专属计费公式';
    }
    const parts = [];
    if (row.model_ratio !== null) parts.push('模型倍率 ' + fmt(row.model_ratio) + '×');
    if (row.completion_ratio !== null) parts.push('输出倍率 ' + fmt(row.completion_ratio) + '×');
    if (row.cache_ratio !== null) parts.push('缓存读 ' + fmt(row.cache_ratio) + '×');
    if (row.create_cache_ratio !== null) parts.push('缓存写 ' + fmt(row.create_cache_ratio) + '×');
    return parts.length ? '站点倍率：' + parts.join(' · ') : '计价规则未公布';
  }
  function providerById(id) { return state.providers.find(p => p.id === id) || {}; }
  function filteredRows() {
    const q = state.query.trim().toLocaleLowerCase();
    return state.models.filter(row => {
      if (q && !(String(row.model_name) + ' ' + String(row.provider) + ' ' + String(row.group) + ' ' + String(row.vendor) + ' ' + String(row.tags)).toLocaleLowerCase().includes(q)) return false;
      if (state.onlyConfigured && !row.configured) return false;
      if (state.provider !== 'all' && row.provider_id !== state.provider) return false;
      if (state.billing === 'token' && row.quota_type !== 0) return false;
      if (state.billing === 'request' && row.quota_type !== 1) return false;
      return true;
    }).sort((a,b) => a.provider.localeCompare(b.provider,'zh-CN') || a.model_name.localeCompare(b.model_name) || a.group.localeCompare(b.group,'zh-CN'));
  }
  function renderResults() {
    const rows = filteredRows();
    const grouped = new Map();
    for (const row of rows) {
      const key = row.provider_id + '\u0000' + row.model_name;
      if (!grouped.has(key)) grouped.set(key,[]);
      grouped.get(key).push(row);
    }
    const cards = Array.from(grouped.values());
    $('resultCount').textContent = rows.length + ' 个分组报价';
    $('resultCaption').textContent = state.query ? '搜索「' + state.query + '」 · ' + cards.length + ' 个模型条目' : cards.length + ' 个模型条目';
    $('marketEmpty').hidden = cards.length !== 0;
    $('marketResults').innerHTML = cards.slice(0,state.shown).map(groupRows => {
      const first = groupRows[0];
      const provider = providerById(first.provider_id);
      const status = provider.status === 'ok' ? '价格目录已更新' : provider.status === 'stale' ? '显示旧报价' : '价格暂不可读';
      const pills = [
        first.configured ? '<span class="market-pill good">已配置</span>' : '',
        first.quota_type === 1 ? '<span class="market-pill">按次</span>' : first.quota_type === 0 ? '<span class="market-pill">按量</span>' : '<span class="market-pill warn">计费类型未知</span>',
        ...first.protocols.map(p => '<span class="market-pill">' + esc(p) + '</span>')
      ].filter(Boolean).join('');
      const groups = groupRows.map(row => {
        let html = '<div class="market-group"><div class="market-group-top"><span class="market-group-name">' + esc(row.group) + (row.auto_group ? ' · 默认推荐组' : '') + '</span><span class="market-group-ratio">' + (row.group_ratio === null ? '分组倍率未公布' : '分组倍率 ' + fmt(row.group_ratio) + '×') + '</span></div>';
        html += '<div class="market-price-line">' + priceText(row) + '</div>';
        if (row.group_description) html += '<div class="market-group-desc">' + esc(row.group_description) + '</div>';
        if (row.billing_expr) html += '<details class="market-formula"><summary>查看原始计费公式</summary><code>' + esc(row.billing_expr) + '</code></details>';
        html += '</div>';
        return html;
      }).join('');
      return '<article class="market-card"><div class="market-card-head"><div><div class="market-card-provider">' + esc(first.provider) + (first.vendor ? ' · ' + esc(first.vendor) : '') + '</div><div class="market-card-model">' + esc(first.model_name) + '</div></div></div><div class="market-card-meta">' + pills + '</div><div class="market-groups">' + groups + '</div><div class="market-card-links">' + link(first.price_url,'价格页') + (first.monitor_url ? link(first.monitor_url,'监控页') : '') + '<span class="market-card-status">' + esc(status) + ' · 实时运行状态以监控页为准</span></div></article>';
    }).join('');
    $('showMore').hidden = cards.length <= state.shown;
    $('showMore').textContent = '再显示 ' + Math.min(80,cards.length-state.shown) + ' 个模型';
  }
  function providerState(provider) {
    const labels = {
      ok: '公开报价已读取 · ' + provider.model_count + ' 个模型',
      stale: '本次更新失败，显示旧报价 · ' + provider.model_count + ' 个模型',
      auth_or_private: '上次匿名接口返回 401，待确认登录或接口路径',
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
    $('providerDirectory').innerHTML = state.providers.map(provider => '<div class="provider-item"><span class="provider-indicator ' + esc(provider.status) + '"></span><div class="provider-info"><div class="provider-name">' + esc(provider.name) + (provider.configured ? ' · 已配置' : '') + '</div><div class="provider-state">' + esc(providerState(provider)) + (provider.fetched_at ? ' · ' + date(provider.fetched_at) : '') + '</div></div><div class="provider-links">' + link(provider.price_url,'价格入口') + (provider.monitor_url ? link(provider.monitor_url,'监控') : '') + '</div></div>').join('');
  }
  function renderSummary(payload) {
    const ok = state.providers.filter(p => p.status === 'ok' || p.status === 'stale').length;
    const uniqueModels = new Set(state.models.map(row => row.provider_id + '|' + row.model_name)).size;
    $('providerCount').textContent = ok + '/20';
    $('modelCount').textContent = uniqueModels.toLocaleString('zh-CN');
    const times = state.providers.map(p => p.fetched_at).filter(Boolean);
    $('updatedAt').textContent = times.length ? date(Math.max(...times)) : '未获取';
    $('providerSummary').textContent = state.providers.length + ' 家收藏';
    if (payload.refresh_limited) $('marketError').textContent = '刚刚刷新过，暂时沿用已有缓存；稍后可以再次刷新。';
    else if (state.providers.some(p => p.status !== 'ok' && p.status !== 'stale')) $('marketError').textContent = '部分站点没有公开价格接口或暂时读不到；这不代表它们的模型不可用。';
    else $('marketError').textContent = '';
    $('marketError').hidden = !$('marketError').textContent;
  }
  function render(payload) {
    const previous = $('providerFilter').value;
    $('providerFilter').innerHTML = '<option value="all">全部站点</option>' + state.providers.map(p => '<option value="' + esc(p.id) + '">' + esc(p.name) + '</option>').join('');
    $('providerFilter').value = state.providers.some(p => p.id === previous) ? previous : 'all';
    state.provider = $('providerFilter').value;
    renderSummary(payload || {});
    renderProviders();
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
      $('marketError').textContent = (error.message || '读取失败') + '。请稍后重试。';
      $('marketError').hidden = false;
      if (!state.models.length) $('marketResults').innerHTML = '<div class="market-empty"><strong>暂时没有拿到报价</strong><span>检查连接后点右上角刷新。</span></div>';
    } finally {
      state.busy = false;
      $('refreshButton').disabled = false;
      $('refreshButton').textContent = '刷新报价';
    }
  }
  $('modelSearch').addEventListener('input', e => { state.query = e.target.value; state.shown = 80; renderResults(); });
  $('providerFilter').addEventListener('change', e => { state.provider = e.target.value; state.shown = 80; renderResults(); });
  $('billingFilter').addEventListener('change', e => { state.billing = e.target.value; state.shown = 80; renderResults(); });
  $('onlyConfigured').addEventListener('change', e => { state.onlyConfigured = e.target.checked; state.shown = 80; renderResults(); });
  $('clearSearch').addEventListener('click', () => { $('modelSearch').value = ''; state.query = ''; state.shown = 80; renderResults(); $('modelSearch').focus(); });
  document.querySelectorAll('[data-query]').forEach(button => button.addEventListener('click', () => {
    state.query = button.dataset.query; $('modelSearch').value = state.query; state.shown = 80; renderResults();
  }));
  $('showMore').addEventListener('click', () => { state.shown += 80; renderResults(); });
  $('refreshButton').addEventListener('click', () => load(true));
  load(false);
})();