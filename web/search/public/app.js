const $ = (id) => document.getElementById(id);
const STRINGS = {
  zh: { title: 'crawl2rag 知识库检索', heading: '知识库检索', search: '检索', agency: '机构', category: '类别',
    since: '发布日期不早于', current: '只看当前版本', return: '返回', filterHead: 'RETRIEVE 过滤条件', chunks: '返回分块',
    took: '耗时', all: '全部', kb: 'Bedrock 托管知识库', docs: (n) => `${n} 个当前文档`, items: (n) => `${n} 条`,
    placeholder: '输入问题，例如：How often should audit trails be reviewed?', searching: '正在检索…',
    failed: '检索失败：', hint: '输入问题后按“检索”，结果来自 Bedrock 知识库的 Retrieve 接口',
    meta: (n) => `<b>${n}</b> 个分块 · 按相关度排序`, published: '发布', crawled: '采集',
    noMatch: '没有匹配的分块。试试放宽过滤条件。', noFilter: '（无过滤，检索全部当前文档）',
    langLabel: '语言', tabSearch: '检索', tabLife: '文档生命周期', history: '版本历史' },
  en: { title: 'crawl2rag knowledge base search', heading: 'Knowledge base search', search: 'Search', agency: 'Agency',
    category: 'Category', since: 'Published on or after', current: 'Current versions only', return: 'Return',
    filterHead: 'RETRIEVE FILTER', chunks: 'chunks returned', took: 'time', all: 'All', kb: 'Bedrock managed KB',
    docs: (n) => `${n} current documents`, items: (n) => `${n} results`,
    placeholder: 'Ask a question, for example: How often should audit trails be reviewed?', searching: 'Searching…',
    failed: 'Search failed: ', hint: 'Type a question and press Search. Results come from the Retrieve API of the Bedrock knowledge base',
    meta: (n) => `<b>${n}</b> chunks · by relevance`, published: 'published', crawled: 'crawled',
    noMatch: 'No matching chunks. Try wider filters.', noFilter: '(no filter: all current documents)',
    langLabel: 'Language', tabSearch: 'Search', tabLife: 'Document lifecycle', history: 'Version history' },
};
function storedLang() {
  try { return localStorage.getItem('crawl2rag-lang'); } catch { return null; }
}
function normalizeLang(value) { return value === 'zh' ? 'zh' : 'en'; }
// An explicit choice wins over the browser: window.LANG (replay), ?lang=, then the saved choice.
let LANG = normalizeLang(window.LANG || new URLSearchParams(location.search).get('lang')
  || storedLang() || ((navigator.language || '').toLowerCase().startsWith('zh') ? 'zh' : 'en'));
let T = STRINGS[LANG];
let ALL = T.all;
let S = {
  info: { kb_id: '', region: '', agency: [], category: [], documents: 0 },
  query: '', caret: false, focus: false,
  filters: { agency: '', category: '', since: '', current_only: false, n: 5 },
  open: null, hover: null, ring: null, press: false,
  loading: false, response: null, error: null, reveal: null, cursor: null,
};

function esc(s) { return String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }
const STOP = new Set(['the', 'and', 'for', 'are', 'what', 'how', 'with', 'does', 'from', 'that', 'this', 'should', 'can', 'which', 'when', 'who']);
const stem = (w) => (w.length > 4 ? w.replace(/(ing|ed|es|s)$/, '') : w);
function terms(q) {
  const words = (q.match(/[A-Za-z][A-Za-z-]{2,}/g) || []).map((w) => w.toLowerCase()).filter((w) => !STOP.has(w)).map(stem);
  return { words: [...new Set(words)], phrases: words.slice(1).map((w, i) => `${words[i]} ${w}`) };
}
// Show the part of a long chunk that matches the query best: windows start at sentence
// boundaries and are scored by term hits, phrase hits and a question sentence at the start.
function snippet(text, q, size = 560) {
  const { words, phrases } = terms(q);
  if (!words.length) return text.slice(0, size);
  const starts = [0];
  const re = /[.?!。？]\s+/g; let m;
  while ((m = re.exec(text))) starts.push(m.index + m[0].length);
  let best = -1, at = 0;
  for (const st of starts) {
    const seg = text.slice(st, st + size).toLowerCase(), head = seg.slice(0, 160);
    let sc = 0;
    for (const w of words) sc += (seg.match(new RegExp(`\\b${w}`, 'g')) || []).length;
    for (const ph of phrases) sc += 3 * (seg.match(new RegExp(`\\b${ph.replace(' ', '\\w*\\s+')}`, 'g')) || []).length;
    const qEnd = head.indexOf('?');
    if (qEnd > 0) sc += 2 * words.filter((w) => head.slice(0, qEnd).includes(w)).length;
    if (sc > best) { best = sc; at = st; }
  }
  return (at ? '…' : '') + text.slice(at, at + size);
}
function highlight(text, q) {
  let out = esc(text);
  for (const t of terms(q).words) out = out.replace(new RegExp(`\\b(${t.replace(/-/g, '\\-')}\\w*)`, 'gi'), '<mark>$1</mark>');
  return out;
}
function ymd(n) { if (!n) return ''; const s = String(Math.round(n)); return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`; }
function jsonHtml(obj) {
  if (!obj) return `<span style="color:#6E7A86">${T.noFilter}</span>`;
  return esc(JSON.stringify(obj, null, 2))
    .replace(/&quot;([^&]+?)&quot;(?=:)/g, '<span class="k">"$1"</span>')
    .replace(/: &quot;([^&]*?)&quot;/g, ': <span class="s">"$1"</span>')
    .replace(/: (\d+)/g, ': <span class="n">$1</span>');
}

function options(key) {
  if (key === 'n') return [3, 5, 10];
  return [ALL, ...(S.info[key] || [])];
}
function render() {
  const f = S.filters;
  $('c-kb').textContent = S.info.kb_id ? `${T.kb} ${S.info.kb_id}` : T.kb;
  $('c-region').textContent = S.info.region || '';
  $('c-docs').textContent = S.info.documents ? T.docs(S.info.documents) : '';
  const q = $('q');
  if (document.activeElement !== q || document.body.classList.contains('replay')) q.value = S.query;
  $('box').classList.toggle('focus', !!S.focus);
  const caret = $('caret');
  caret.style.display = S.caret ? 'block' : 'none';
  if (S.caret) {
    const c = document.createElement('canvas').getContext('2d');
    c.font = getComputedStyle(q).font;
    caret.style.left = (48 + c.measureText(S.query).width + 1) + 'px';
  }
  $('go').classList.toggle('press', !!S.press);
  for (const dd of document.querySelectorAll('.dd')) {
    const key = dd.dataset.key, v = f[key];
    dd.textContent = key === 'n' ? T.items(v) : (v || ALL);
    dd.classList.toggle('set', key !== 'n' && !!v);
    const menu = dd.nextElementSibling;
    menu.classList.toggle('open', S.open === key);
    menu.innerHTML = options(key).map((o) => {
      const val = o === ALL ? '' : o;
      const cls = [String(val) === String(v) ? 'on' : '', S.hover === `${key}:${o}` ? 'hover' : ''].join(' ');
      return `<div class="${cls}" data-key="${key}" data-val="${esc(val)}">${key === 'n' ? T.items(o) : esc(o)}</div>`;
    }).join('');
  }
  $('since').value = f.since || '';
  $('f-current').classList.toggle('on', !!f.current_only);
  for (const id of ['f-agency', 'f-category', 'f-since', 'f-current', 'f-n', 'side', 'results']) $(id).classList.toggle('hl-ring', S.ring === id);

  const r = S.response;
  const results = $('results');
  if (S.loading) {
    $('meta').textContent = T.searching;
    results.innerHTML = '<div class="skel"></div><div class="skel"></div>';
  } else if (S.error) {
    $('meta').innerHTML = `<span class="err">${T.failed}${esc(S.error)}</span>`;
    results.innerHTML = '';
  } else if (!r) {
    $('meta').textContent = '';
    results.innerHTML = `<div class="empty">${T.hint}</div>`;
  } else {
    $('meta').innerHTML = T.meta(r.results.length);
    const top = Math.max(...r.results.map((x) => x.score || 0), 1e-9);
    results.innerHTML = r.results.length ? r.results.map((x, i) => {
      const op = S.reveal ? S.reveal[i] ?? 1 : 1;
      const tags = [
        x.agency && `<span class="tag ag">${esc(x.agency)}</span>`,
        x.category && `<span class="tag">${esc(x.category)}</span>`,
        x.version && `<span class="tag cur">v${Math.round(x.version)} · ${esc(x.status || '')}</span>`,
        x.doc_number && `<span class="tag">${esc(x.doc_number)}</span>`,
        x.publish_date && `<span class="tag">${T.published} ${ymd(x.publish_date)}</span>`,
      ].filter(Boolean).join('');
      return `<article class="card" style="opacity:${op};transform:translateY(${(1 - op) * 14}px)">
        <div class="top"><span class="rank">${i + 1}</span><span class="title">${esc(x.title || '')}</span>
          <span class="score"><i><b style="width:${Math.round(100 * (x.score || 0) / top)}%"></b></i>${(x.score ?? 0).toFixed(3)}</span>
          ${S.info.lifecycle && x.doc_key ? `<button type="button" class="hist" data-doc="${esc(x.doc_key)}">${T.history}</button>` : ''}</div>
        <div class="tags">${tags}</div>
        <div class="snip">${highlight(snippet(x.text, S.query), S.query)}</div>
        <div class="src">${esc(x.source_url || x.uri || '')}<span>${x.crawl_date ? T.crawled + ' ' + ymd(x.crawl_date) : ''}</span></div>
      </article>`;
    }).join('') : `<div class="empty">${T.noMatch}</div>`;
  }
  $('filter').innerHTML = jsonHtml(r ? r.filter : null);
  $('s-n').textContent = r && !S.loading ? r.results.length : '–';
  $('s-ms').textContent = r && !S.loading ? `${r.took_ms} ms` : '–';

  const cur = $('cursor');
  if (S.cursor) {
    cur.style.display = 'block';
    cur.style.transform = `translate(${S.cursor.x}px, ${S.cursor.y}px)`;
    const ring = cur.querySelector('.ring');
    const k = S.cursor.click ?? 0;  // 0..1 click ripple progress
    ring.style.opacity = k > 0 && k < 1 ? 1 - k : 0;
    ring.style.transform = `scale(${0.6 + k * 1.2})`;
  } else cur.style.display = 'none';
}

// ---- live mode -----------------------------------------------------------------------------
function applyLang(lang) {
  LANG = normalizeLang(lang);
  T = STRINGS[LANG];
  ALL = T.all;
  document.documentElement.lang = LANG === 'zh' ? 'zh-CN' : 'en';
  document.title = T.title;
  document.querySelectorAll('[data-t]').forEach((el) => { el.textContent = T[el.dataset.t]; });
  $('q').placeholder = T.placeholder;
  const group = $('lang');
  group.setAttribute('aria-label', T.langLabel);
  for (const b of group.querySelectorAll('button')) {
    const on = b.dataset.lang === LANG;
    b.classList.toggle('on', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  }
  render();
  if (typeof window.onLangChange === 'function') window.onLangChange();
}
function chooseLang(lang) {
  try { localStorage.setItem('crawl2rag-lang', normalizeLang(lang)); } catch { /* private mode */ }
  const url = new URL(location.href);
  url.searchParams.set('lang', normalizeLang(lang));
  history.replaceState(null, '', url);
  applyLang(lang);
}
$('lang').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-lang]');
  if (!b || b.dataset.lang === LANG) return;
  e.stopPropagation();
  chooseLang(b.dataset.lang);
});

async function search() {
  S.query = $('q').value; S.loading = true; S.error = null; render();
  const f = S.filters;
  try {
    const resp = await fetch('/api/retrieve', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query: S.query, n: f.n, agency: f.agency, category: f.category, since: f.since, current_only: f.current_only }) });
    const body = await resp.json();
    if (!resp.ok) throw new Error(body.error || resp.status);
    S.response = body;
  } catch (e) { S.error = e.message; S.response = null; }
  S.loading = false; render();
}
function live() {
  $('form').addEventListener('submit', (e) => { e.preventDefault(); if ($('q').value.trim()) search(); });
  $('q').addEventListener('input', () => { S.query = $('q').value; });
  document.addEventListener('click', (e) => {
    const dd = e.target.closest('.dd');
    const opt = e.target.closest('.menu div');
    if (opt) {
      const key = opt.dataset.key; S.filters[key] = key === 'n' ? +opt.dataset.val : opt.dataset.val; S.open = null; render();
      if (S.response && $('q').value.trim()) search();
      return;
    }
    S.open = dd && S.open !== dd.dataset.key ? dd.dataset.key : null; render();
  });
  $('f-current').addEventListener('click', () => { S.filters.current_only = !S.filters.current_only; render(); if (S.response) search(); });
  $('since').addEventListener('change', () => { S.filters.since = $('since').value; if (S.response) search(); });
  fetch('/api/info').then((r) => r.json()).then((info) => {
    S.info = info; render();
    if (typeof window.onInfo === 'function') window.onInfo(info);
  }).catch(() => {});
  render();
}

// ---- replay mode (demo video): the player sets the whole state for each frame ---------------
window.replay = (state) => { S = { ...S, ...state, filters: { ...S.filters, ...(state.filters || {}) } }; render(); };
window.rect = (sel) => { const el = document.querySelector(sel); if (!el) return null; const r = el.getBoundingClientRect(); return { x: r.left, y: r.top, w: r.width, h: r.height }; };
const replay = new URLSearchParams(location.search).has('replay') || window.REPLAY;
if (replay) document.body.classList.add('replay');
applyLang(LANG);
if (!replay) live();
