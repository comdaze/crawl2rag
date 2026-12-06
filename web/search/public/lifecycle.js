// Document lifecycle view and version history drawer of the crawl2rag search page.
// Loaded after app.js and uses its globals: LANG, esc, $. Data comes from /api/lifecycle/*.
(() => {
  const LS = {
    zh: {
      docs: '文档', current: '当前', withdrawnDocs: '已撤回', superseded: '被替代的旧版本', recent: (d) => `最近 ${d} 天变更`,
      feed: '变更动态', sites: '各站点', range: '时间范围', days: (d) => `${d} 天`, site: '站点', event: '事件', all: '全部',
      none: '这段时间没有变更。', loading: '正在加载…', failed: '加载失败：', siteCol: '站点', docsCol: '文档',
      curCol: '当前', wdCol: '撤回', supCol: '旧版本', lastCol: '最近变更',
      more: (n, t) => `只显示最新 ${n} 条（共 ${t} 条）`,
      note: '文档状态取最新版本的状态。时间为本地时间。',
      events: { created: '新增', updated: '更新', reappeared: '重新出现', withdrawn: '撤回' },
      status: { current: '当前', draft: '草稿', superseded: '已替代', withdrawn: '已撤回' },
      reasons: {
        'first version': '首个版本', 'content changed': '内容有变化', 'reappeared after withdrawn': '撤回后重新出现',
        'reappeared after superseded': '重新出现', 'page removed': '页面已从网站删除',
        'site removed from list': '站点已从清单删除', 'not recorded': '未记录（早于变更日志）',
      },
      created: '创建于', supersededBy: (v, t) => `被 v${v} 替代于 ${t}`, withdrawnAt: (t, r) => `撤回于 ${t} · ${r}`,
      crawled: '采集', compare: '对比', comparePrev: '与上一版对比', from: '旧版本', to: '新版本',
      historyOf: '版本历史', source: '来源', identical: '两个版本的正文相同。', onlyOne: '只有一个版本，没有可对比的内容。',
      unavailable: (vs) => `v${vs.join('、v')} 的正文已不在 S3（撤回时选择了删除归档），无法对比。`,
      tooLarge: '正文超过 3 MB，不在页面里对比。', truncated: '差异过长，只显示前 4000 行。', close: '关闭',
      lines: (a, d) => `<span class="plus">+${a}</span> <span class="minus">−${d}</span> 行`,
      noTime: '时间未记录',
    },
    en: {
      docs: 'Documents', current: 'Current', withdrawnDocs: 'Withdrawn', superseded: 'Superseded versions', recent: (d) => `Changes, last ${d} days`,
      feed: 'Recent changes', sites: 'By site', range: 'Range', days: (d) => `${d} days`, site: 'Site', event: 'Event', all: 'All',
      none: 'No changes in this period.', loading: 'Loading…', failed: 'Failed to load: ', siteCol: 'Site', docsCol: 'Docs',
      curCol: 'Current', wdCol: 'Withdrawn', supCol: 'Old versions', lastCol: 'Last change',
      more: (n, t) => `Showing the newest ${n} of ${t}`,
      note: 'A document has the status of its newest version. Times are local.',
      events: { created: 'Created', updated: 'Updated', reappeared: 'Reappeared', withdrawn: 'Withdrawn' },
      status: { current: 'current', draft: 'draft', superseded: 'superseded', withdrawn: 'withdrawn' },
      reasons: {
        'first version': 'First version', 'content changed': 'Content changed', 'reappeared after withdrawn': 'Reappeared after withdrawal',
        'reappeared after superseded': 'Reappeared', 'page removed': 'Page removed from the site',
        'site removed from list': 'Site removed from the site list', 'not recorded': 'Not recorded (before the change log)',
      },
      created: 'Created', supersededBy: (v, t) => `Superseded by v${v} on ${t}`, withdrawnAt: (t, r) => `Withdrawn on ${t} · ${r}`,
      crawled: 'crawled', compare: 'Compare', comparePrev: 'Compare with previous', from: 'Older', to: 'Newer',
      historyOf: 'Version history', source: 'Source', identical: 'The two versions have the same text.', onlyOne: 'Only one version: nothing to compare.',
      unavailable: (vs) => `The text of v${vs.join(', v')} is no longer in S3 (its archive was deleted on withdrawal), so it cannot be compared.`,
      tooLarge: 'The text is larger than 3 MB and is not compared on the page.', truncated: 'Long diff: showing the first 4,000 lines.', close: 'Close',
      lines: (a, d) => `<span class="plus">+${a}</span> <span class="minus">−${d}</span> lines`,
      noTime: 'time not recorded',
    },
  };
  const L = () => LS[LANG];
  const st = { view: 'search', days: 7, site: '', event: '', summary: null, feed: null, error: null, loading: false, doc: null, diff: null, from: null, to: null };

  const pad = (n) => String(n).padStart(2, '0');
  const fmt = (iso) => {  // local time as YYYY-MM-DD HH:mm, the same in both languages
    if (!iso) return L().noTime;
    const d = new Date(iso);
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  };
  const ymd = (n) => { const s = String(n ?? ''); return s.length === 8 ? `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}` : ''; };
  const reason = (r) => esc(L().reasons[r] ?? r ?? '');
  const get = async (path) => {
    const resp = await fetch(path, { headers: { Accept: 'application/json' } });
    const body = await resp.json();
    if (!resp.ok) throw new Error(body.error || resp.status);
    return body;
  };

  // ---- views --------------------------------------------------------------------------------
  function setView(view) {
    st.view = view;
    $('v-search').hidden = view !== 'search';
    $('v-life').hidden = view !== 'life';
    for (const b of $('tabs').querySelectorAll('button')) b.classList.toggle('on', b.dataset.view === view);
    const url = new URL(location.href);
    url.hash = view === 'life' ? 'lifecycle' : '';
    history.replaceState(null, '', url);
    if (view === 'life' && !st.summary && !st.loading) load();
    renderLife();
  }

  async function load() {
    st.loading = true; st.error = null; renderLife();
    const q = new URLSearchParams({ days: st.days });
    if (st.site) q.set('site', st.site);
    if (st.event) q.set('event', st.event);
    try {
      [st.summary, st.feed] = await Promise.all([get('/api/lifecycle/summary'), get(`/api/lifecycle/changes?${q}`)]);
    } catch (e) { st.error = e.message; }
    st.loading = false; renderLife();
  }

  function renderLife() {
    const root = $('v-life');
    if (root.hidden) return;
    const t = L();
    if (st.error) { root.innerHTML = `<div class="empty err">${t.failed}${esc(st.error)}</div>`; return; }
    if (!st.summary || !st.feed) { root.innerHTML = `<div class="empty">${t.loading}</div>`; return; }
    const tot = st.summary.totals;
    const cards = [
      ['', tot.documents, t.docs], ['cur', tot.current + tot.draft, t.current], ['wd', tot.withdrawn, t.withdrawnDocs],
      ['sup', tot.superseded_versions, t.superseded], ['', st.feed.total, t.recent(st.feed.days)],
    ].map(([cls, n, label]) => `<div class="lc-card ${cls}"><b>${n}</b><span>${esc(label)}</span></div>`).join('');
    const opt = (v, label, cur) => `<option value="${esc(v)}"${String(v) === String(cur) ? ' selected' : ''}>${esc(label)}</option>`;
    const filters = `<div class="lc-filters">
      <label>${t.range} <select id="lc-days">${[7, 30, 90].map((d) => opt(d, t.days(d), st.days)).join('')}</select></label>
      <label>${t.site} <select id="lc-site">${opt('', t.all, st.site)}${st.summary.sites.map((s) => opt(s.site_id, s.site_id, st.site)).join('')}</select></label>
      <label>${t.event} <select id="lc-event">${opt('', t.all, st.event)}${Object.entries(t.events).map(([k, v]) => opt(k, v, st.event)).join('')}</select></label>
    </div>`;
    const rows = st.feed.events.map((e) => {
      const ver = e.event === 'updated' || e.event === 'reappeared' ? `v${e.previous_version} → v${e.version}` : `v${e.version}`;
      return `<div class="ev"><time datetime="${esc(e.at)}">${esc(fmt(e.at))}</time>
        <span class="badge b-${esc(e.event)}">${esc(t.events[e.event] ?? e.event)}</span>
        <div class="t"><button type="button" data-doc="${esc(e.doc_key)}">${esc(e.title || e.doc_key)}</button>
          <small>${esc(e.site_id)} · ${reason(e.reason)}</small></div>
        <span class="v">${ver}</span></div>`;
    }).join('') || `<div class="empty">${t.none}</div>`;
    const more = st.feed.truncated ? `<div class="lc-note">${esc(t.more(st.feed.events.length, st.feed.total))}</div>` : '';
    const sites = st.summary.sites.map((s) => `<tr class="pick${s.site_id === st.site ? ' on' : ''}" data-site="${esc(s.site_id)}">
      <td>${esc(s.site_id)}</td><td class="n">${s.documents}</td><td class="n">${s.current + s.draft}</td><td class="n">${s.withdrawn}</td>
      <td class="n">${s.superseded_versions}</td><td>${esc(s.last_change ? fmt(s.last_change) : '')}</td></tr>`).join('');
    root.innerHTML = `<div class="lc-cards">${cards}</div>
      <div class="lc-cols">
        <section class="lc-box"><h3>${t.feed}</h3>${filters}<div id="lc-events">${rows}</div>${more}</section>
        <aside class="lc-box"><h3>${t.sites}</h3><table class="sites"><thead><tr><th>${t.siteCol}</th><th class="n">${t.docsCol}</th>
          <th class="n">${t.curCol}</th><th class="n">${t.wdCol}</th><th class="n">${t.supCol}</th><th>${t.lastCol}</th></tr></thead>
          <tbody>${sites}</tbody></table><div class="lc-note">${t.note}</div></aside>
      </div>`;
  }

  // ---- history drawer -----------------------------------------------------------------------
  async function openHistory(docKey) {
    st.doc = { doc_key: docKey, loading: true }; st.diff = null;
    $('drawer').hidden = false; renderDrawer();
    try {
      st.doc = await get(`/api/lifecycle/history?doc_key=${encodeURIComponent(docKey)}`);
      const vs = st.doc.versions;
      st.to = vs[0]?.version ?? null; st.from = vs[1]?.version ?? null;
    } catch (e) { st.doc = { doc_key: docKey, error: e.message }; }
    renderDrawer();
    if (st.from && st.to) runDiff();
  }
  function closeDrawer() { $('drawer').hidden = true; st.doc = null; st.diff = null; }

  async function runDiff() {
    const { from, to } = st;
    if (!from || !to || from === to) return;
    const [a, b] = from < to ? [from, to] : [to, from];
    st.diff = { loading: true }; renderDrawer();
    try {
      st.diff = await get(`/api/lifecycle/diff?doc_key=${encodeURIComponent(st.doc.doc_key)}&from=${a}&to=${b}`);
    } catch (e) { st.diff = { error: e.message }; }
    renderDrawer();
  }

  function renderDiff() {
    const t = L(), d = st.diff;
    if (!d) return '';
    if (d.loading) return `<div class="diff"><div class="msg">${t.loading}</div></div>`;
    if (d.error) return `<div class="diff"><div class="msg err">${t.failed}${esc(d.error)}</div></div>`;
    if (d.unavailable) return `<div class="diff"><div class="msg">${esc(t.unavailable(d.unavailable))}</div></div>`;
    if (d.too_large) return `<div class="diff"><div class="msg">${t.tooLarge}</div></div>`;
    const head = `<div class="dh"><b>v${d.from} → v${d.to}</b><span>${t.lines(d.added, d.removed)}</span></div>`;
    if (d.identical) return `<div class="diff">${head}<div class="msg">${t.identical}</div></div>`;
    const body = d.hunks.map((h) => [`<span class="h">@@ -${h.old_start},${h.old_lines} +${h.new_start},${h.new_lines} @@</span>`,
      ...h.lines.map((l) => `<span class="${l[0] === '+' ? 'a' : l[0] === '-' ? 'd' : 'c'}">${esc(l) || ' '}</span>`)].join('')).join('');
    return `<div class="diff">${head}<pre>${body}</pre>${d.truncated ? `<div class="msg">${t.truncated}</div>` : ''}</div>`;
  }

  function renderDrawer() {
    const panel = $('drawer').querySelector('.panel');
    const t = L(), doc = st.doc;
    if (!doc) return;
    const head = (title) => `<div class="head"><h2 id="dr-title">${esc(title)}</h2>
      <button type="button" class="x" data-close="1" aria-label="${t.close}">×</button></div>`;
    if (doc.loading) { panel.innerHTML = head(t.historyOf) + `<div class="empty">${t.loading}</div>`; return; }
    if (doc.error) { panel.innerHTML = head(t.historyOf) + `<div class="empty err">${t.failed}${esc(doc.error)}</div>`; return; }
    const vs = doc.versions;
    const items = vs.map((v, i) => {
      const live = v.status === 'current' || v.status === 'draft';
      let fate = '';
      if (v.status === 'superseded') fate = `<div class="line">${esc(t.supersededBy(v.superseded_by ?? v.version + 1, fmt(v.status_changed_at)))}</div>`;
      if (v.status === 'withdrawn') fate = `<div class="line">${esc(t.withdrawnAt(fmt(v.status_changed_at), L().reasons[v.retire_reason] ?? v.retire_reason ?? ''))}</div>`;
      const prev = vs[i + 1];
      return `<li class="${live ? 'live' : esc(v.status)}">
        <div class="row1"><span class="ver">v${v.version}</span><span class="badge s-${esc(v.status)}">${esc(t.status[v.status] ?? v.status)}</span>
          ${prev ? `<button type="button" class="cmp" data-from="${prev.version}" data-to="${v.version}">${t.comparePrev}</button>` : ''}</div>
        <div class="line"><b>${t.created}</b> ${esc(fmt(v.created_at))} · ${reason(v.reason)}</div>${fate}
        <div class="meta">${t.crawled} ${esc(ymd(v.crawl_date))} · ${esc(v.collector ?? '')} · ${esc(v.content_hash)}</div></li>`;
    }).join('');
    const sel = (id, cur) => `<select id="${id}">${vs.map((v) => `<option value="${v.version}"${v.version === cur ? ' selected' : ''}>v${v.version} · ${esc(t.status[v.status] ?? v.status)}</option>`).join('')}</select>`;
    const cmp = vs.length > 1
      ? `<div class="cmpbar">${t.from} ${sel('dr-from', st.from)} ${t.to} ${sel('dr-to', st.to)} <button type="button" id="dr-go">${t.compare}</button></div>${renderDiff()}`
      : `<div class="lc-note">${t.onlyOne}</div>`;
    const src = doc.source_url && /^https?:\/\//.test(doc.source_url)
      ? `<div class="src">${t.source}: <a href="${esc(doc.source_url)}" target="_blank" rel="noopener noreferrer">${esc(doc.source_url)}</a></div>` : '';
    panel.innerHTML = `${head(doc.title || doc.doc_key)}${src}<div class="key">${esc(doc.doc_key)}</div><ol class="tl">${items}</ol>${cmp}`;
  }

  // ---- events -------------------------------------------------------------------------------
  document.addEventListener('click', (e) => {
    const tab = e.target.closest('#tabs button[data-view]');
    if (tab) { setView(tab.dataset.view); return; }
    const doc = e.target.closest('[data-doc]');
    if (doc) { openHistory(doc.dataset.doc); return; }
    const site = e.target.closest('tr[data-site]');
    if (site) { st.site = st.site === site.dataset.site ? '' : site.dataset.site; load(); return; }
    if (e.target.closest('#drawer [data-close]')) { closeDrawer(); return; }
    const cmp = e.target.closest('#drawer .cmp');
    if (cmp) { st.from = +cmp.dataset.from; st.to = +cmp.dataset.to; runDiff(); return; }
    if (e.target.closest('#dr-go')) { st.from = +$('dr-from').value; st.to = +$('dr-to').value; runDiff(); }
  });
  document.addEventListener('change', (e) => {
    if (e.target.id === 'lc-days') { st.days = +e.target.value; load(); }
    if (e.target.id === 'lc-site') { st.site = e.target.value; load(); }
    if (e.target.id === 'lc-event') { st.event = e.target.value; load(); }
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('drawer').hidden) closeDrawer(); });

  window.onInfo = (info) => {
    if (!info.lifecycle) return;
    $('tabs').hidden = false;
    setView(location.hash === '#lifecycle' ? 'life' : 'search');
  };
  window.onLangChange = () => { renderLife(); renderDrawer(); };
  // app.js may have received /api/info while this file was still loading.
  if (S.info && S.info.kb_id) window.onInfo(S.info);
})();
