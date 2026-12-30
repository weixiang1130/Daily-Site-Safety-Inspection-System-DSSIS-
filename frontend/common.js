// 共用工具

// ---------------------------------------------------------------------------
// 品牌識別
// 公司名稱由後端 /api/branding 提供（來自部署環境的環境變數），
// 不寫死在前端，因此公開的程式碼中不含任何真實公司名稱。
// ---------------------------------------------------------------------------
let BRANDING = null, brandingLoad = null;

/** 取品牌設定。**失敗不快取**——快取一個空物件等於把暫時的連線問題
    變成永久的：之後每次呼叫都拿到那份空的，重試永遠不會成功。
    回 null 讓呼叫端能分辨「拿不到」與「拿到但沒設定」。 */
async function loadBranding() {
  if (BRANDING) return BRANDING;
  // 同時呼叫共用一個請求：頁面開頭 renderBrand 與 loadBranding 常一起跑
  brandingLoad ||= fetch('/api/branding', { credentials: 'same-origin' })
    .then(r => (r.ok ? r.json() : null))
    .catch(() => null)
    .then(b => { BRANDING = b; brandingLoad = null; return b; });
  return brandingLoad;
}

// ---------------------------------------------------------------------------
// 「現在看哪個工務所」（2026-12-16；12-22 切換改到版頭，首頁不再放切換鈕）
// 存在 cookie，頁面、圖片、PDF、CSV 下載都會自動帶給後端（auth.current_user 讀）；
// 值＝工務所主場站代碼，ALL＝全部（只給管理員）。地端只對管理員有效，其他人本來就只看得到自己的工務所；
// 雲端沒有依工地的權限，這只是檢視範圍。登入時選一次、登出清掉，不留給下一個用這台電腦的人。
// ---------------------------------------------------------------------------
const VIEW_PROJECT_COOKIE = 'sops_project';
// 這一頁載入時的工務所，載入後不變：別的分頁切走、或切換後按上一頁回來，本頁內容仍是這個的
const PAGE_PROJECT = viewProject();

function viewProject() {
  const m = document.cookie.match(/(?:^|;\s*)sops_project=([^;]*)/);
  return m ? decodeURIComponent(m[1]) : '';
}

function setViewProject(code) {
  document.cookie = `${VIEW_PROJECT_COOKIE}=${encodeURIComponent(code)}; path=/; max-age=31536000; SameSite=Lax`;
}

/** 登入、登出時清掉選擇：下次登入重新選，共用電腦不會沿用上一個人的工務所。 */
function clearViewProject() {
  document.cookie = `${VIEW_PROJECT_COOKIE}=; path=/; max-age=0; SameSite=Lax`;
}

/** 可以切換工務所嗎：品牌設定列出兩個以上工務所（管理員才會拿到全部）。
    工務所要帶 name：舊版後端不帶、也不認這個 cookie，前端先更新時不顯示一個按了沒作用的切換。 */
function canSwitchProject(brand) {
  const ps = (brand && brand.projects) || [];
  return ps.length > 1 && ps.every(p => p.name);
}

/** 工務所補上名稱：雲端的品牌設定不帶工地名稱（不需登入、由 CDN 公開快取），
    登入後用 /api/sites 的工地名補——名稱取各工務所主場站的工地名。 */
function nameProjects(brand, sites) {
  const names = {};
  for (const p of (brand && brand.projects) || []) {
    if (!p.name) {
      const s = (sites || []).find(x => x.code === p.primary);
      if (s) p.name = s.name;
    }
    if (p.name) names[p.primary] = p.name;
  }
  // 記在瀏覽器：其他頁的版頭標示目前看的工務所要用名稱，不必每頁再抓一次工地清單
  try { localStorage.setItem('pref:projectNames', JSON.stringify(names)); } catch (e) { /* 無痕模式 */ }
  return brand;
}

function projectNameCache() {
  try { return JSON.parse(localStorage.getItem('pref:projectNames') || '{}') || {}; } catch (e) { return {}; }
}

/** 工務所名稱補齊：雲端的品牌設定不帶名稱。首頁每次抓工地清單更新，其他頁先用瀏覽器記住的，沒有才抓。 */
async function loadProjectNames(brand) {
  const ps = (brand && brand.projects) || [];
  if (!brand || !brand.wallboard || ps.length < 2 || canSwitchProject(brand)) return;
  const names = projectNameCache();
  if (!location.pathname.endsWith('/home.html') && ps.every(p => names[p.primary])) {
    ps.forEach(p => { p.name = p.name || names[p.primary]; });
    return;
  }
  // 不用 API.get：它遇到 401 會導去登入，免登入的大螢幕只要不顯示切換就好
  try {
    const r = await fetch('/api/sites', { credentials: 'same-origin' });
    if (r.ok) nameProjects(brand, await r.json());
  } catch (e) { /* 補不到就不顯示切換 */ }
}

let meLoad = null;
/** 目前登入的人（只在要決定有沒有「全部」時才問，不必每頁多一次請求）。 */
function loadMe() {
  meLoad ||= fetch('/api/me', { credentials: 'same-origin' })
    .then(r => (r.ok ? r.json() : null)).then(r => (r && r.user) || null)
    .catch(() => { meLoad = null; return null; });
  return meLoad;
}

/** 可以選的工務所；「全部」只給管理員，放最後。 */
function projectOptions(brand, me) {
  const opts = brand.projects.map(p => ({ code: p.primary, name: p.name || p.primary }));
  if (me && me.role === 'admin') opts.push({ code: 'ALL', name: '全部工務所' });
  return opts;
}

/** 看得到兩個以上工務所、又還沒選過的人，先請他選。回傳 true＝剛選好，呼叫端要重新載入
    （頁面其他請求可能已用「沒選」的範圍送出）。 */
async function ensureProject(brand) {
  if (/\/index\.html$/.test(location.pathname)) return false;      // 登入頁
  await loadProjectNames(brand);
  if (!canSwitchProject(brand)) return false;
  const cur = viewProject();
  if (brand.projects.some(p => p.primary === cur)) return false;
  const me = await loadMe();
  if (!me) return false;                                            // 沒登入：頁面自己會導去登入
  const opts = projectOptions(brand, me);
  if (opts.some(o => o.code === cur)) return false;
  await askProject(opts);
  return true;
}

/** 工地清單只留目前工務所的（沒選或「全部」＝不篩）。後端已依選擇限縮的一側結果不變。 */
function projectSites(sites, brand) {
  const g = ((brand && brand.projects) || []).find(p => p.primary === viewProject());
  if (!g) return sites;
  const out = sites.filter(s => s.code === g.primary || Object.prototype.hasOwnProperty.call(g.sites || {}, s.code));
  return out.length ? out : sites;
}

/** 還沒選過工務所時先請使用者選（登入後的第一個畫面，2026-12-16 使用者要求登入後先選要看哪個工務所）。
    opts＝[{code, name}]；選了存進 cookie，回傳選的代碼。 */
function askProject(opts) {
  return new Promise(resolve => {
    const box = document.createElement('div');
    box.className = 'proj-ask';
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    box.setAttribute('aria-labelledby', 'projAskTitle');
    box.innerHTML = `<div class="proj-ask-card"><h2 id="projAskTitle">要看哪個工務所？</h2>
      <p class="muted">之後要換，到首頁點最上面的工務所名稱。</p>
      <div class="proj-ask-list">${opts.map(o =>
        `<button type="button" data-code="${esc(o.code)}">${esc(o.name)}</button>`).join('')}</div></div>`;
    box.addEventListener('click', e => {
      const b = e.target.closest('button[data-code]');
      if (!b) return;
      setViewProject(b.dataset.code);
      box.remove();
      resolve(b.dataset.code);
    });
    document.body.appendChild(box);
    box.querySelector('button').focus();
  });
}

/** 目前看的工務所名稱。只有一個工務所可看的人＝那一個；看不出來回空字串。 */
function viewProjectName(brand) {
  const ps = (brand && brand.projects) || [];
  if (ps.length === 1) return ps[0].name || '';
  if (!canSwitchProject(brand)) return '';
  const p = ps.find(x => x.primary === viewProject());
  return p ? p.name : '全部工務所';
}

/** 版頭的工務所：每一頁都標出來。能切換的人點開選單，選了再確認一次、回首頁；
    只看得到一個的人、以及填報頁（避免填到一半換工務所，單子開錯邊）只顯示名稱。 */
function renderProjectChip(el, brand) {
  const name = viewProjectName(brand);
  if (!name) return;
  const filling = /\/(fill|coord)\.html$/.test(location.pathname);
  if (!canSwitchProject(brand)) {
    el.insertAdjacentHTML('beforeend', `<span class="proj-chip" title="目前的工務所">${esc(name)}</span>`);
    return;
  }
  el.insertAdjacentHTML('beforeend', filling
    ? `<span class="proj-chip" title="填報中不能切換；要換請先回首頁">${esc(name)}</span>`
    : `<span class="proj-menu"><button type="button" class="proj-chip" aria-haspopup="true" aria-expanded="false"
         title="目前的工務所，點開可切換"><span class="n">${esc(name)}</span><span aria-hidden="true">▾</span></button></span>`);
  if (!filling) bindProjectMenu(el.querySelector('.proj-menu'), brand);
  // 別的分頁切走之後，這一頁的內容還是原來的工務所：說清楚，不要讓人看錯邊
  const check = e => {
    if (viewProject() === PAGE_PROJECT) return;
    // 切換後按上一頁：瀏覽器還原的是切換前的畫面，直接重新載入（提醒可能已先由 visibilitychange 換上，所以放最前面）
    if (!filling && e && e.persisted) { location.reload(); return; }
    if (document.hidden || el.querySelector('.proj-chip.stale')) return;
    const old = el.querySelector('.proj-menu') || el.querySelector('.proj-chip');
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'proj-chip stale';
    if (filling && PAGE_PROJECT) {
      // 填到一半不能重新整理（簽名會掉、暫存也依工務所分開）：切回這張表的工務所就能接著填、送出
      b.innerHTML = `<span class="n">切回「${esc(name)}」繼續填</span>`;
      b.title = `已在別的分頁切換工務所；這張表屬於「${name}」，切回後再繼續填`;
      b.onclick = () => { setViewProject(PAGE_PROJECT); b.replaceWith(old); };
      toast(`已在別的分頁切換工務所。這張表屬於「${name}」，請先按最上面的按鈕切回，再繼續填。`, 7000);
    } else {
      b.textContent = '已在別的分頁切換，按此重新整理';
      b.onclick = () => location.reload();
    }
    old.replaceWith(b);
  };
  document.addEventListener('visibilitychange', check);
  window.addEventListener('focus', check);
  window.addEventListener('pageshow', check);        // 按上一頁回來的舊畫面
}

function bindProjectMenu(box, brand) {
  const btn = box.querySelector('button');
  let panel = null;
  const close = focus => {
    if (!panel) return;
    panel.remove();
    panel = null;
    btn.setAttribute('aria-expanded', 'false');
    if (focus) btn.focus({ preventScroll: true });
  };
  const list = opts => {
    const cur = viewProject();
    panel.innerHTML = `<p class="t">切換工務所</p>${opts.map(o =>
      `<button type="button" data-code="${esc(o.code)}"${o.code === cur ? ' aria-current="true" disabled' : ''}>${esc(o.name)}${
        o.code === cur ? '<small>目前</small>' : ''}</button>`).join('')}`;
    const first = panel.querySelector('button:not([disabled])');
    if (first) first.focus({ preventScroll: true });
  };
  const confirmTo = (o, opts) => {
    panel.innerHTML = `<p class="t">要切換到「${esc(o.name)}」嗎？</p>
      <p class="m">切換後回到首頁，畫面上還沒存的內容不會保留。</p>
      <div class="row"><button type="button" class="go">切換</button><button type="button" class="no">取消</button></div>`;
    panel.querySelector('.go').onclick = () => {
      setViewProject(o.code);
      if (location.pathname.endsWith('/home.html')) location.reload();
      else location.href = '/static/home.html';
    };
    panel.querySelector('.no').onclick = () => list(opts);
    panel.querySelector('.go').focus({ preventScroll: true });
  };
  btn.addEventListener('click', async () => {
    if (panel) { close(); return; }
    const mine = panel = document.createElement('div');
    panel.className = 'proj-panel';
    panel.setAttribute('role', 'group');
    panel.setAttribute('aria-label', '切換工務所');
    btn.setAttribute('aria-expanded', 'true');
    box.appendChild(panel);
    const opts = projectOptions(brand, await loadMe());
    if (panel !== mine) return;                      // 等回應時已經關掉
    list(opts);
    panel.onclick = e => {
      const b = e.target.closest('button[data-code]');
      if (b) confirmTo(opts.find(o => o.code === b.dataset.code), opts);
    };
  });
  // 用 pointerdown：選單內容點了會整塊換掉，click 冒泡到這裡時按鈕已不在選單裡，會被當成點外面
  document.addEventListener('pointerdown', e => { if (panel && !box.contains(e.target)) close(); });
  box.addEventListener('keydown', e => { if (e.key === 'Escape' && panel) { e.stopPropagation(); close(true); } });
}

// ---------------------------------------------------------------------------
// 監視器頁的工地（2026-12-16 起每個工務所各有自己的監視器）
// 網址 ?site=<工地代碼> 決定看哪個工地；沒帶＝後端取這個人看得到的第一個。
// ---------------------------------------------------------------------------
function cctvSite() { return new URLSearchParams(location.search).get('site') || ''; }

/** 監視器 API 網址帶上目前的工地。 */
function withCctvSite(url) {
  const s = cctvSite();
  return s ? url + (url.includes('?') ? '&' : '?') + 'site=' + encodeURIComponent(s) : url;
}

/** 看得到兩個以上監視器工地時，在 anchor 後面放工地切換（換工地＝帶 ?site= 重新載入），
    頁面之間的監視器連結也帶著同一個工地。只看得到一個就什麼都不加。 */
async function cctvSiteSwitch(anchor) {
  const brand = (await loadBranding()) || {};
  const list = brand.cctv_sites || [];
  const cur = cctvSite() || list[0] || '';
  if (cur) {
    for (const a of document.querySelectorAll('a[href^="/static/cctv-"]')) {
      const u = new URL(a.getAttribute('href'), location.origin);
      u.searchParams.set('site', cur);
      a.setAttribute('href', u.pathname + u.search);
    }
  }
  if (list.length < 2 || !anchor) return;
  const names = {};
  // 不用 API.get：它遇到 401 會把頁面導去登入，免登入的牆面看不到工地名稱時只顯示代碼就好
  try {
    const r = await fetch('/api/sites', { credentials: 'same-origin' });
    if (r.ok) for (const s of await r.json()) names[s.code] = s.name;
  } catch (_) { /* 只顯示代碼 */ }
  const lab = document.createElement('label');
  lab.className = 'meta';
  lab.textContent = '工地 ';
  const sel = document.createElement('select');
  sel.id = 'cctvSite';
  for (const c of list) {
    const o = document.createElement('option');
    o.value = c; o.textContent = names[c] || c; o.selected = c === cur;
    sel.appendChild(o);
  }
  sel.addEventListener('change', () => {
    const u = new URL(location.href);
    u.searchParams.set('site', sel.value);
    u.searchParams.delete('snap');
    location.href = u.toString();
  });
  lab.appendChild(sel);
  anchor.insertAdjacentElement('afterend', lab);
}

/** 在 #brand 容器渲染版頭品牌標記。 */
async function renderBrand(subtitleKey = 'system_name') {
  // 取不到就當作沒有設定：版頭少幾個字沒關係，整頁因為讀不到品牌而
  // 掛掉才是問題（loadBranding 失敗會回 null）。
  const b = (await loadBranding()) || {};
  const el = document.getElementById('brand');
  if (!el) return b;
  const org = b.org_short || b.org_name || '';
  // 公司標誌｜系統名稱。標誌圖只有地端提供（b.logo）；雲端與沒放 LOGO 檔的主機用公司名稱文字，
  // 不去要圖——雲端每個 /api 請求都算函式額度，要一個必定 404 的圖不划算
  const orgHtml = `<span class="org">${esc(org)}</span>`;
  const logo = b.logo
    ? `<span class="logo"><img class="logo-mark" src="/api/brand/mark" alt=""><img class="logo-word" src="/api/brand/wordmark" alt="${esc(org)}"></span>`
    : (org ? orgHtml : '');
  el.innerHTML = `<a class="home" href="/static/home.html" title="回首頁">${logo}
    ${logo ? '<span class="sep" aria-hidden="true"></span>' : ''}
    <span class="name">${esc(b[subtitleKey] || '')}</span></a>`;
  // 圖讀不到（檔案被移走）就退回文字，不留破圖
  el.querySelectorAll('.logo img').forEach(img => img.addEventListener('error', () => {
    const box = img.closest('.logo');
    if (box) box.outerHTML = orgHtml;
  }, { once: true }));
  if (b.system_name) {
    const t = document.querySelector('title');
    if (t && t.dataset.suffix !== 'done') {
      // 網站名稱＝公司簡稱＋系統名稱（例：首頁｜○○營造 職安填報系統）
      t.textContent = `${t.textContent}｜${[org, b.system_name].filter(Boolean).join(' ')}`;
      t.dataset.suffix = 'done';
    }
  }
  if (await ensureProject(b)) {          // 剛選好：整頁用選的工務所重新載入
    location.reload();
    return new Promise(() => {});
  }
  if (!/\/index\.html$/.test(location.pathname)) renderProjectChip(el, b);
  return b;   // 呼叫端有時需要品牌設定本身（例如戰情室的主場站代碼）
}

// 建築框景：施工架立面線稿，作為版面右下角的框景元素。
// 以 inline SVG 注入，才能繼承 currentColor 隨深淺色主題變化。
const ARCH_FRAME_SVG = `
<svg class="arch-frame" viewBox="0 0 420 300" fill="none" stroke="currentColor"
     stroke-width="1" aria-hidden="true" style="color:var(--border-strong)">
  <g opacity="0.55">
    <path d="M60 300V70M130 300V50M200 300V30M270 300V50M340 300V70"/>
    <path d="M60 110h280M60 160h280M60 210h280M60 260h280"/>
    <path d="M60 70L130 50L200 30L270 50L340 70" stroke-width="1.5"/>
  </g>
  <g opacity="0.32">
    <path d="M60 110L130 160M130 110L60 160M200 110L270 160M270 110L200 160"/>
    <path d="M130 210L200 260M200 210L130 260"/>
  </g>
  <path d="M20 300h380" stroke-width="1.5" opacity="0.7"/>
</svg>`;

function injectArchFrame() {
  if (document.querySelector('.arch-frame')) return;
  document.body.insertAdjacentHTML('beforeend', ARCH_FRAME_SVG);
}

/** 未登入時導向登入頁，並帶上原本要去的頁面，登入後可直接回來。 */
function gotoLogin() {
  const next = encodeURIComponent(location.pathname + location.search);
  location.href = `/static/index.html?next=${next}`;
}

const API = {
  async get(url) {
    const r = await fetch(url, { credentials: 'same-origin' });
    if (r.status === 401) { gotoLogin(); throw new Error('未登入'); }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.json();
  },
  async post(url, body) {
    const r = await fetch(url, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    if (r.status === 401) { gotoLogin(); throw new Error('未登入'); }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.json();
  },
  async form(url, formData) {
    const r = await fetch(url, { method: 'POST', credentials: 'same-origin', body: formData });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.json();
  }
};

/** 畫面下方的提示。一次只留一則；點擊會穿過去，不會擋住底下的送出鈕（樣式在 style.css 的 .toast）。 */
function toast(msg, ms = 2600) {
  document.querySelectorAll('.toast').forEach(x => x.remove());
  const d = document.createElement('div');
  d.className = 'toast';
  d.setAttribute('role', 'status');
  d.textContent = msg;
  document.body.appendChild(d);
  // 開著的對話框（showModal，例如簽名視窗）在最上層，一般元件會被壓在它後面，看起來像按了沒反應
  if (d.showPopover) {
    d.popover = 'manual';
    d.showPopover();
  } else {                               // 舊版瀏覽器：掛進對話框裡；對話框關掉時搬回頁面，訊息才不會跟著不見
    const dlg = document.querySelector('dialog[open]');
    if (dlg) {
      dlg.appendChild(d);
      dlg.addEventListener('close', () => { if (d.isConnected) document.body.appendChild(d); }, { once: true });
    }
  }
  setTimeout(() => d.remove(), ms);
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function today() {
  return localDate(new Date());
}

// ---------------------------------------------------------------------------
// 動態小工具（樣式在 brand.css「動態元件」）。原則：只在資料變化時動，「減少動態效果」開啟時直接換。
// 名稱刻意不叫 reduceMotion：site-board.js 自己有一個同名常數，這支先載入會撞名
// ---------------------------------------------------------------------------
const motionOff = () => !!(window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches);

/** 數字逐位滾動：第一次直接顯示，之後值變了，變動的那幾位往上／下捲到新數字。
 *  非數字字元（千分位逗號、「—」）照原樣；完整數字放畫面上看不到的 .sr-only 給報讀軟體
 *  （一般 div 上的 aria-label 報讀軟體不唸，每一格又都 aria-hidden，會整個讀不到）。 */
function rollNumber(el, value) {
  if (!el) return;
  const s = String(value == null ? '—' : value);
  const prev = el.dataset.roll;
  if (prev === s) return;
  el.dataset.roll = s;
  el.classList.add('roll-num');
  const shape = t => t.replace(/\d/g, '0');
  const animate = prev !== undefined && !motionOff();
  const digits = s.replace(/\D/g, '');
  const rebuilt = prev === undefined || shape(prev) !== shape(s) || !el.querySelector('.roll-strip');
  if (rebuilt) {
    const strip = '<span class="roll" aria-hidden="true"><span class="roll-strip">'
      + '0123456789'.split('').map(d => `<span>${d}</span>`).join('') + '</span></span>';
    el.innerHTML = `<span class="sr-only">${esc(s)}</span>`
      + [...s].map(c => /\d/.test(c) ? strip : `<span aria-hidden="true">${esc(c)}</span>`).join('');
    // 位數變了（9→10）也要有動畫：先全部停在 0，下一格再捲到目標
    el.querySelectorAll('.roll-strip').forEach((st, i) => {
      st.style.transition = 'none';
      st.style.transform = `translateY(${animate ? 0 : -digits[i]}em)`;
    });
    if (!animate) return;
    void el.offsetWidth;
  }
  el.querySelector('.sr-only').textContent = s;
  el.querySelectorAll('.roll-strip').forEach((st, i) => {
    st.style.transition = animate ? '' : 'none';
    st.style.transform = `translateY(${-digits[i]}em)`;
  });
}

/** 「● 更新 10:32」：每次呼叫圓點亮一下，看得出資料剛更新過（不常駐閃爍） */
function liveStamp(el, when, label = '更新') {
  if (!el) return;
  const t = when ? new Date(when) : new Date();
  const hm = `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}`;
  el.classList.add('live-stamp');
  el.innerHTML = `<span class="pulse-dot${motionOff() ? '' : ' beat'}" aria-hidden="true"></span>${esc(label)} ${hm}`;
}

/** 輪播進度：n 則、目前第 idx 則（0 起），這一格在 ms 內填滿。超過 8 則改成一條進度＋「3／12」 */
function progressTicks(el, n, idx, ms) {
  if (!el) return;
  if (!n || n <= 1) { el.innerHTML = ''; el.hidden = true; return; }
  el.hidden = false;
  el.classList.add('ticks');
  el.classList.toggle('one', n > 8);
  el.style.setProperty('--tick-ms', `${ms}ms`);
  const cells = n > 8 ? '<i aria-hidden="true" class="now"></i>'
    : Array.from({ length: n }, (_, i) => `<i aria-hidden="true" class="${i < idx ? 'done' : i === idx ? 'now' : ''}"></i>`).join('');
  el.innerHTML = cells + `<span class="ticks-n">${idx + 1}／${n}<span class="sr-only"> 則</span></span>`;
}

/** 篩選列捲動時固定在上方；黏住後下緣加一條線 */
function stickyBar(el, minWidth = 900) {
  if (!el || !window.IntersectionObserver || !window.matchMedia) return;
  // 只在寬螢幕固定：手機上篩選欄位直排、加上版頭會占掉大半畫面，清單反而看不到（工地手機也用這頁）
  const wide = matchMedia(`(min-width: ${minWidth}px)`);
  const tb = document.querySelector('.topbar');
  const probe = document.createElement('div');
  probe.style.cssText = 'height:1px;margin-bottom:-1px';
  el.before(probe);
  let io = null;
  const apply = () => {
    if (io) { io.disconnect(); io = null; }
    el.classList.remove('stuck');
    if (!wide.matches) { el.classList.remove('sticky-bar'); el.style.top = ''; return; }
    // 版頭（.topbar）本身也固定在上方：篩選列停在它下面。版頭高度會隨寬度換行改變，所以每次重量
    const top = tb && getComputedStyle(tb).position === 'sticky' ? tb.offsetHeight : 0;
    el.classList.add('sticky-bar');
    el.style.top = `${top}px`;
    io = new IntersectionObserver(([e]) => el.classList.toggle('stuck', !e.isIntersecting && e.boundingClientRect.top < top + 1),
                                  { rootMargin: `-${top}px 0px 0px 0px` });
    io.observe(probe);
  };
  apply();
  let t = 0;
  window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(apply, 150); });
  if (wide.addEventListener) wide.addEventListener('change', apply);
}

/** 本機日期 YYYY-MM-DD。toISOString 是 UTC：台灣早上八點前會差一天。 */
function localDate(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

// 手寫簽名板
function initSignaturePad(canvas) {
  const ctx = canvas.getContext('2d');
  const dpr = window.devicePixelRatio || 1;
  function resize() {
    const r = canvas.getBoundingClientRect();
    canvas.width = r.width * dpr;
    canvas.height = r.height * dpr;
    ctx.scale(dpr, dpr);
    ctx.lineWidth = 2.2;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.strokeStyle = '#0b1f38';
  }
  resize();
  let drawing = false, dirty = false, points = 0;
  const pos = e => {
    const r = canvas.getBoundingClientRect();
    const p = e.touches ? e.touches[0] : e;
    return { x: p.clientX - r.left, y: p.clientY - r.top };
  };
  const start = e => { e.preventDefault(); drawing = true; dirty = true; const p = pos(e); ctx.beginPath(); ctx.moveTo(p.x, p.y); };
  const move = e => { if (!drawing) return; e.preventDefault(); const p = pos(e); ctx.lineTo(p.x, p.y); ctx.stroke(); points++; };
  const end = () => { drawing = false; };
  canvas.addEventListener('mousedown', start);
  canvas.addEventListener('mousemove', move);
  window.addEventListener('mouseup', end);
  canvas.addEventListener('touchstart', start, { passive: false });
  canvas.addEventListener('touchmove', move, { passive: false });
  canvas.addEventListener('touchend', end);
  return {
    clear() { ctx.clearRect(0, 0, canvas.width, canvas.height); dirty = false; points = 0; },
    isEmpty() { return !dirty; },
    points() { return points; },
    toDataURL() { return canvas.toDataURL('image/png'); }
  };
}

/**
 * 產生工地下拉選單的內容，依事業處分組。
 * 公司有四十多個工地，不分組的話現場很難在選單裡找到自己的工地。
 * @param {Array} sites  /api/sites 回傳的工地陣列
 * @param {number|null} selectedId  預選的工地 id
 * @param {string|null} allLabel  若提供，最前面加一個「全部」選項
 */
function siteOptions(sites, selectedId = null, allLabel = null) {
  const groups = new Map();
  for (const s of sites) {
    const d = s.department || '其他';
    if (!groups.has(d)) groups.set(d, []);
    groups.get(d).push(s);
  }
  const opt = s =>
    `<option value="${s.id}"${s.id === selectedId ? ' selected' : ''}>${esc(s.name)}</option>`;

  let html = allLabel ? `<option value="">${esc(allLabel)}</option>` : '';
  // 只有一個分組時不必顯示群組標題
  if (groups.size <= 1) {
    html += sites.map(opt).join('');
  } else {
    for (const [dept, rows] of groups) {
      html += `<optgroup label="${esc(dept)}">${rows.map(opt).join('')}</optgroup>`;
    }
  }
  return html;
}

/* ---------------------------------------------------------------------------
   填報工地與棟別
   主場站領有兩張建照，但實際上是同一塊工地、同一批人在管，因此填報
   不拆成兩個工地，改以棟別區分。儀表板的缺失統計不分棟、不分工地，
   一律以填報資料整體計算；棟別只用來回答「這筆缺失在哪一棟」。
   名稱是通用詞（建物用途），不涉及任何公司識別。
   --------------------------------------------------------------------------- */

/**
 * 填報頁用的工地清單：看得到主場站時只列主場站（主場站與同工務所的
 * 帳號填報一律記在主場站名下，刻意如此）。
 * /api/sites 已依登入者過濾（地端依工地隔離：管理員全部、其他人只有
 * 自己綁的工地與同工務所的工地），所以綁在工務所以外工地的帳號拿不到
 * 主場站，這裡退回它拿到的清單——也就是記在自己的工地。
 * 只有「填報選單」走這條；缺失清單／儀表板的瀏覽篩選與匯入工具
 * 仍用 /api/sites 的清單。
 * 代碼對不上時退回整份清單——寧可多列，不能讓現場選不到工地而無法填報。
 */
function fillableSites(sites, brand) {
  let list = projectPrimaries(brand);
  // 選了工務所：只列那個工務所的主場站（選「全部」或沒選＝每個工務所都列）
  const cur = viewProject();
  if (cur && list.includes(cur)) list = [cur];
  const codes = new Set(list);
  const primary = sites.filter(s => codes.has(s.code));
  return primary.length ? primary : sites;
}

/** 各工務所的主場站代碼（branding.projects；舊版後端只有 primary_site_code）。
    2026-12-16 起可有多個工務所，填報選單每個工務所列它的主場站。 */
function projectPrimaries(brand) {
  const out = ((brand && brand.projects) || []).map(p => p.primary);
  const c = String((brand && brand.primary_site_code) || '').trim();
  if (c && !out.includes(c)) out.unshift(c);
  return out;
}

// 棟別的預設選項。正式的清單由部署設定 BUILDING_LABELS 經
// /api/branding 的 buildings 下發（見 buildingList），這裡只是
// 沒有設定時的退路，讓開發與示範環境不用配置也能填。
const BUILDINGS = ['辦公棟', '住宅棟'];

/** 棟別選項清單：branding 有給就用它（單一來源），否則退回預設。
    siteCode＝選的工地：有設工務所時用它那個工務所的棟別；不分棟的工務所回空清單。 */
function buildingList(brand, siteCode) {
  const ps = (brand && brand.projects) || [];
  if (siteCode && ps.length) {
    const g = ps.find(p => Object.prototype.hasOwnProperty.call(p.sites || {}, siteCode));
    // 第一個工務所（舊的三個設定鍵）照舊：沒設 BUILDING_LABELS 時退回預設清單
    if (g && g !== ps[0]) return [...new Set(Object.values(g.sites).filter(Boolean))];
  }
  const fromBrand = (brand && Array.isArray(brand.buildings))
    ? brand.buildings.filter(Boolean) : [];
  return fromBrand.length ? fromBrand : BUILDINGS;
}

/**
 * 棟別下拉的選項。沒有記住的棟別時放一個不可選的佔位選項——
 * 瀏覽器對 select 預設選第一項，直接放實際棟別會讓沒注意到這一欄的
 * 首次填報者整張表（連同每筆缺失與存查 PDF）靜默記在錯的棟名下。
 */
function buildingOptions(list, selected = null) {
  const head = selected ? ''
    : '<option value="" disabled selected>請選擇棟別</option>';
  return head + list.map(b =>
    `<option value="${esc(b)}"${b === selected ? ' selected' : ''}>${esc(b)}</option>`).join('');
}

/** 同一個人通常連續多天填同一棟，記住上次選的棟別省去每天重選。 */
function recallBuilding(list) {
  try {
    const v = localStorage.getItem('lastBuilding');
    return list.includes(v) ? v : null;   // 選項改名後，舊值直接作廢
  } catch (e) { return null; }            // 無痕模式沒有 localStorage
}

function rememberBuilding(value) {
  if (!value) return;                     // 不分棟的工地不要蓋掉分棟工地記住的棟別
  try { localStorage.setItem('lastBuilding', value); } catch (e) { /* 同上 */ }
}

/**
 * 依選的工地重建棟別選單（填報、協調會共用）。不分棟的工務所把棟別欄整格藏起來、值為空；
 * 分棟的保留目前選的（還在清單裡的話），否則用上次記住的。回傳棟別清單（空＝不分棟）。
 */
function syncBuildingField(brand, sites, siteSel, bSel) {
  const s = sites.find(x => String(x.id) === String(siteSel.value));
  const list = buildingList(brand, s && s.code);
  const wrap = bSel.closest('div');
  if (!list.length) {
    bSel.innerHTML = '<option value="" selected>不分棟</option>';
    if (wrap) wrap.classList.add('hidden');
    return list;
  }
  if (wrap) wrap.classList.remove('hidden');
  const cur = bSel.value;
  bSel.innerHTML = buildingOptions(list, list.includes(cur) ? cur : recallBuilding(list));
  return list;
}

/** 這張表要不要選棟別（棟別欄沒被藏起來＝這個工地分棟）。 */
function buildingRequired(bSel) {
  const wrap = bSel.closest('div');
  return !(wrap && wrap.classList.contains('hidden'));
}

/* ---------------------------------------------------------------------------
   廠商輸入
   協力商在各工地差異很大、且會隨工程階段更換，無法由管理員預先建好完整清單。
   因此填報時用可輸入的 datalist（既能從既有廠商挑選，也能直接打新名稱），
   送出前再把名稱換成廠商 id —— 沒有的會自動建檔，
   這樣儀表板的「廠商缺失排行」才不會漏掉現場臨時新增的廠商。
   --------------------------------------------------------------------------- */
let VENDOR_CACHE = [];

/** 廠商名稱 → id。找不到就請後端建檔，並更新本地快取。 */
async function resolveVendorId(name) {
  const n = String(name || '').trim();
  if (!n) return null;
  const hit = VENDOR_CACHE.find(v => v.name.trim().toLowerCase() === n.toLowerCase());
  if (hit) return hit.id;

  const v = await API.post('/api/vendors/resolve', { name: n });
  VENDOR_CACHE.push({ id: v.id, code: v.code, name: v.name });
  return v.id;
}

const HAZARDS = [
  ['FALL', '墜落'], ['ELEC', '感電'], ['COLLAPSE', '倒塌崩塌'],
  ['FALLING_OBJ', '物體飛落'], ['COLLISION', '衝撞'], ['CAUGHT', '被夾被捲'],
  ['PUNCTURE', '穿刺'], ['FIRE', '火災'], ['CONFINED', '局限空間'],
  ['MACHINE', '危險機械吊掛'], ['PPE', '門禁與防護具'], ['ENV', '環境整潔'],
  ['GENERAL', '一般管理'], ['OTHER', '其他']
];

/**
 * 必填姓名欄位的共用檢查與記憶。
 *
 * 現場共用同一組帳號，這個名字是唯一能回答「這張表是誰填的」的東西，
 * 兩張表單的規則必須一致——先前各寫一份，很快就在 trim、提示方式與是否
 * 記憶上分岔了。
 *
 * 記憶用的鍵帶角色：檢查人員與紀錄人員常常不是同一個人，共用一個鍵會把
 * 別人的名字預先填進去，而那個名字會一路進到簽核存查的 PDF 裡。
 */
function requireName(el, message) {
  const v = (el.value || '').trim();
  if (!v) { toast(message); el.focus(); return null; }
  el.value = v;                       // 一併正規化，送出的就是修過的值
  return v;
}

function recallName(role) {
  try { return localStorage.getItem('lastName:' + role) || ''; }
  catch (e) { return ''; }            // 無痕模式沒有 localStorage
}

function rememberName(role, value) {
  try { localStorage.setItem('lastName:' + role, value); } catch (e) { /* 同上 */ }
}

/** 姓名欄的預設值：公司 AD 個人帳號登入（branding.name_from_login 且 me.personal）直接帶登入者
 *  姓名；共用帳號、AD 模式下的本機帳號（admin 等）帶的會是帳號名稱，所以維持記住這台裝置
 *  上次填的。欄位仍可改（代填的情況）。me 是各頁自己宣告的登入者，要在 /api/me 之後呼叫。 */
function defaultName(role) {
  const u = typeof me !== 'undefined' ? me : null;
  return (BRANDING && BRANDING.name_from_login && u && u.personal && u.name) || recallName(role);
}

const STATUS_LABEL = { open: '改善中', fixed: '待複驗', verified: '已複驗', closed: '已結案' };

// 狀態對應的標籤樣式。先前各頁自己寫三元判斷，結果都漏掉 verified，
// 「已複驗」會落到 .tag.open 的紅底而顯示成需要處理——訊號剛好相反。
// 標籤文字已經集中在上面，顏色也集中在這裡，兩者才不會再各自漂移。
const STATUS_CLASS = { open: 'open', fixed: 'fixed', verified: 'verified', closed: 'closed' };

/** 作廢單據：問原因後送出，回 true＝已作廢。作廢不是真的刪除：單據要留存，內容留在修改紀錄。 */
async function voidDoc(kind, id, revision) {
  const reason = (prompt('作廢這張單？未結案的缺失會一起移除，需要重新填寫；原內容留在修改紀錄。\n\n請填寫作廢原因：') || '').trim();
  if (!reason) return false;
  try {
    await API.post(`/api/sign/${encodeURIComponent(kind)}/${id}/void`, { revision, reason });
    toast('已作廢');
    return true;
  } catch (err) { toast('作廢失敗：' + err.message); return false; }
}

/** 產出狀態標籤。status 未知時退回原字串，不硬套成「需處理」的紅色。 */
function statusTag(status) {
  const cls = STATUS_CLASS[status] || '';
  return `<span class="tag ${cls}">${esc(STATUS_LABEL[status] || status)}</span>`;
}

/* ---------------------------------------------------------------------------
   缺失處置（可複選）
   一筆缺失常同時有好幾種處置（立即改善＋扣款、限期改善＋代工＋扣款），
   而且二、三十筆缺失各自不同，不能整張表套一種。巡檢表與協議巡視表共用。
   --------------------------------------------------------------------------- */
const DISPOSITION_OPTS = [['onsite', '立即改善'], ['scheduled', '限期改善'],
                          ['proxy', '代工'], ['deduct', '扣款']];

/** 處置勾選區＋期限＋扣款金額。key 是這筆缺失在頁面上的識別字。 */
/* preset＝預先勾選的處置（預設立即改善；傳 null 不預勾，讓填寫的人自己選） */
function dispositionHtml(key, preset = 'onsite') {
  return `<label>處置方式（可複選）</label>
    <div class="disp">${DISPOSITION_OPTS.map(([v, l]) => `<label class="chk">
      <input type="checkbox" id="dp-${v}-${key}" value="${v}"${v === preset ? ' checked' : ''}
             onchange="syncDisposition('${key}', this)"> ${l}</label>`).join('')}</div>
    <div class="row">
      <div id="duewrap-${key}" class="hidden"><label>改善期限</label><input type="date" id="due-${key}"></div>
      <div id="penwrap-${key}" class="hidden"><label>扣款金額（元，可之後補）</label>
        <input type="number" min="0" step="100" id="pen-${key}" inputmode="numeric"></div>
    </div>`;
}

/** 勾了限期改善或代工才要期限（預設三天後）；勾了扣款才顯示金額。
    立即改善和限期改善、代工互斥（一個已改好、一個還沒）；扣款可以和任何一種並存。
    changed 是使用者剛勾的那格，還原暫存時不傳。 */
function syncDisposition(key, changed) {
  const on = v => document.getElementById(`dp-${v}-${key}`).checked;
  if (changed && changed.checked) {
    const clash = changed.value === 'onsite' ? ['scheduled', 'proxy']
      : ['scheduled', 'proxy'].includes(changed.value) ? ['onsite'] : [];
    clash.forEach(v => { document.getElementById(`dp-${v}-${key}`).checked = false; });
  }
  const later = on('scheduled') || on('proxy');
  document.getElementById('duewrap-' + key).classList.toggle('hidden', !later);
  document.getElementById('penwrap-' + key).classList.toggle('hidden', !on('deduct'));
  const due = document.getElementById('due-' + key);
  if (later && !due.value) {
    const d = new Date(); d.setDate(d.getDate() + 3);
    due.value = localDate(d);
  }
}

/** 讀出處置；沒勾任何一種回 null（呼叫端要擋下）。 */
function readDisposition(key) {
  const list = DISPOSITION_OPTS.map(o => o[0])
    .filter(v => document.getElementById(`dp-${v}-${key}`).checked);
  if (!list.length) return null;
  const later = list.includes('scheduled') || list.includes('proxy');
  const pen = parseFloat(document.getElementById('pen-' + key).value);
  return {
    dispositions: list,
    // 舊版後端只認 action_type；新版以 dispositions 為準
    action_type: later ? 'scheduled' : 'onsite',
    due_date: later ? (document.getElementById('due-' + key).value || null) : null,
    penalty: list.includes('deduct') && pen > 0 ? pen : null,
  };
}

/** 清單／PDF 用的處置文字。 */
function dispositionText(f) {
  const d = f.dispositions && f.dispositions.length ? f.dispositions
    : [f.action_type === 'scheduled' ? 'scheduled' : 'onsite'];
  return DISPOSITION_OPTS.filter(o => d.includes(o[0])).map(([v, l]) =>
    v === 'deduct' && f.penalty ? `${l} ${Number(f.penalty).toLocaleString()} 元` : l).join('、');
}

/* ---------------------------------------------------------------------------
   現場照片：可多張、上傳前壓縮、縮圖預覽、點開放大、刪除
   一筆缺失的改善前／後各可多張。資料庫沿用 photo_before／photo_after 這兩個文字欄，
   多張以換行分隔：舊資料的單一路徑就是只有一張的清單，不必搬資料。
   --------------------------------------------------------------------------- */
const PHOTO_MAX = 10;        // 每欄上限：缺失佐證不需要更多，也避免一次灌爆檔案庫
const PHOTO_EDGE = 1600;     // 長邊像素：看得清現場即可。手機原圖 5～8MB 會超過函式的請求上限
let PHOTO_UPLOADING = 0;     // 上傳中的張數：送出表單前要等，否則照片會漏掉

/** 欄位值 → 路徑清單。字串（換行分隔）或陣列都接受；只收站內路徑，不把任意字串放進 src。 */
function photoList(v) {
  const raw = Array.isArray(v) ? v : String(v || '').split('\n');
  return raw.map(s => String(s).trim()).filter(s => s.startsWith('/api/file/') || s.startsWith('/uploads/'));
}
const photoJoin = v => photoList(v).join('\n') || null;

/** 壓成 JPEG。解不開的格式（部分 HEIC）退回原檔，由後端判斷能不能收。 */
async function shrinkPhoto(file) {
  try {
    const bmp = await createImageBitmap(file);
    const k = Math.min(1, PHOTO_EDGE / Math.max(bmp.width, bmp.height));
    const c = document.createElement('canvas');
    c.width = Math.round(bmp.width * k);
    c.height = Math.round(bmp.height * k);
    c.getContext('2d').drawImage(bmp, 0, 0, c.width, c.height);
    bmp.close();
    const blob = await new Promise(r => c.toBlob(r, 'image/jpeg', 0.82));
    if (blob) return new File([blob], 'photo.jpg', { type: 'image/jpeg' });
  } catch (e) { /* 退回原檔 */ }
  return file;
}

/** 放大檢視，左右鍵切換。 */
function photoView(list, at = 0) {
  const paths = photoList(list);
  if (!paths.length) return;
  let i = at;
  const d = document.createElement('dialog');
  d.className = 'photo-view';
  d.innerHTML = `<img alt="現場照片"><div class="pv-bar"><button type="button" class="ghost" data-go="-1">上一張</button>
    <span class="pv-count"></span><button type="button" class="ghost" data-go="1">下一張</button>
    <button type="button" data-close>關閉</button></div>`;
  const show = () => {
    d.querySelector('img').src = paths[i];
    d.querySelector('.pv-count').textContent = `${i + 1} / ${paths.length}`;
    d.querySelectorAll('[data-go]').forEach(b => { b.hidden = paths.length < 2; });
  };
  d.addEventListener('click', e => {
    if (e.target === d || e.target.dataset.close !== undefined) { d.close(); d.remove(); return; }
    if (e.target.dataset.go) { i = (i + Number(e.target.dataset.go) + paths.length) % paths.length; show(); }
  });
  d.addEventListener('keydown', e => {
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      i = (i + (e.key === 'ArrowLeft' ? -1 : 1) + paths.length) % paths.length; show();
    }
  });
  d.addEventListener('close', () => d.remove());
  document.body.appendChild(d);
  show();
  d.showModal();
}

/** 照片欄。容器 id、既有路徑、清單變動時的回呼（存暫存用）。
    同一格重建時：還在上傳、內容也相同（再點一次不合格）就沿用；其他情況取消舊的，
    否則舊閉包傳完後會把照片寫到新的那一筆。關掉視窗不再要這格時呼叫 .abort()。 */
function photoBox(id, initial, onChange) {
  const el = document.getElementById(id);
  const old = el._photoBox;
  if (old) {
    if (old.busy && old.list.join('\n') === photoList(initial).join('\n')) {
      old.onChange = onChange;
      return old;
    }
    old.abort();
  }
  let list = photoList(initial);
  let pending = [];                     // 上傳中：{ url: 本機預覽 }
  let dead = false;

  function render() {
    el.innerHTML = list.map((p, i) => `<div class="pb-thumb">
        <button type="button" class="pb-open" data-open="${i}" title="點開放大"><img src="${esc(p)}" alt="照片 ${i + 1}" loading="lazy"></button>
        <button type="button" class="pb-del" data-del="${i}" title="刪除這張" aria-label="刪除照片 ${i + 1}">✕</button>
      </div>`).join('')
      + pending.map(p => `<div class="pb-thumb pb-busy"><img src="${p.url}" alt=""><span>上傳中</span></div>`).join('')
      + (list.length + pending.length < PHOTO_MAX
        ? `<label class="pb-add">＋ 加入照片<input type="file" accept="image/*" multiple></label>` : '')
      + (list.length ? `<span class="pb-count">${list.length} 張</span>` : '');
    const input = el.querySelector('input[type=file]');
    if (input) input.onchange = () => add([...input.files]);
  }

  el.onclick = e => {
    const open = e.target.closest('[data-open]');
    const del = e.target.closest('[data-del]');
    if (open) photoView(list, Number(open.dataset.open));
    if (del && confirm('刪除這張照片？')) {
      list.splice(Number(del.dataset.del), 1);
      render();
      box.onChange(list.slice());
    }
  };

  async function add(files) {
    const room = PHOTO_MAX - list.length - pending.length;
    if (files.length > room) toast(`每欄最多 ${PHOTO_MAX} 張，這次只收前 ${room} 張`);
    const jobs = files.slice(0, room).map(f => ({ file: f, url: URL.createObjectURL(f) }));
    pending.push(...jobs);
    PHOTO_UPLOADING += jobs.length;
    render();
    const failed = [];
    // 依序傳：工地網路不穩，同時傳一堆容易全部逾時；一張失敗不影響其他張
    for (const job of jobs) {
      if (dead) return;
      let path = null;
      try {
        const fd = new FormData();
        fd.append('file', await shrinkPhoto(job.file));
        path = (await API.form('/api/upload/photo', fd)).path;
      } catch (e) {
        failed.push(job.file.name);
      }
      if (dead) return;
      if (path) list.push(path);
      URL.revokeObjectURL(job.url);
      pending = pending.filter(p => p !== job);
      PHOTO_UPLOADING--;
      render();
      box.onChange(list.slice());
    }
    if (failed.length) toast(`${jobs.length - failed.length} 張成功，${failed.length} 張失敗：${failed.join('、')}`, 5000);
    else if (jobs.length > 1) toast(`已上傳 ${jobs.length} 張`);
  }

  const box = el._photoBox = {
    onChange,
    get list() { return list.slice(); },
    get busy() { return pending.length > 0; },
    set(v) { list = photoList(v); render(); },
    abort() {                           // 上傳中的張數不再算：送出不必等被丟掉的照片
      dead = true;
      PHOTO_UPLOADING -= pending.length;
      pending.forEach(p => URL.revokeObjectURL(p.url));
      pending = [];
    },
  };
  render();
  return box;
}

/* ---------------------------------------------------------------------------
   暫存：填到一半自動存在這台裝置
   現場常被叫走、網路斷、手機鎖屏重整，回來整張表就沒了。表單欄位（有 id 的
   input/select/textarea，不含檔案與簽名）連同頁面自己的狀態每次變動就存；
   重開頁面時問要不要接著填。只存在這台裝置的瀏覽器，送出成功就清掉。
   --------------------------------------------------------------------------- */
const DRAFT_DAYS = 7;

const Draft = {
  // 看得到兩個以上工務所的人，暫存依工務所分開：在甲填到一半切到乙，不會把甲的內容接到乙的表上
  _key: name => 'draft:' + name + (PAGE_PROJECT && PAGE_PROJECT !== 'ALL' ? ':' + PAGE_PROJECT : ''),
  _asking: new Set(),                  // 提示卡還沒回答：這段時間存檔會蓋掉要問的那份暫存

  /** 存目前所有欄位＋extra（頁面自己的狀態，如逐項結果、已上傳照片路徑）。 */
  save(name, extra) {
    const fields = {};
    document.querySelectorAll('input[id], select[id], textarea[id]').forEach(el => {
      if (el.type === 'file' || el.closest('[data-nodraft]')) return;
      fields[el.id] = (el.type === 'checkbox' || el.type === 'radio') ? el.checked : el.value;
    });
    try {
      localStorage.setItem(this._key(name), JSON.stringify({ at: Date.now(), fields, extra }));
      return true;
    } catch (e) { return false; }      // 無痕模式或容量滿：不擋填寫
  },

  load(name) {
    try {
      // 改成依工務所分開之前存的：工地在這一頁的選單裡就搬過來
      const key = this._key(name), old = 'draft:' + name;
      if (key !== old && !localStorage.getItem(key)) {
        const raw = localStorage.getItem(old), site = document.getElementById('site');
        const id = raw && ((JSON.parse(raw) || {}).fields || {}).site;
        if (id && site && [...site.options].some(o => o.value === String(id))) {
          localStorage.setItem(key, raw);
          localStorage.removeItem(old);
        }
      }
      const d = JSON.parse(localStorage.getItem(this._key(name)) || 'null');
      if (!d || Date.now() - d.at > DRAFT_DAYS * 864e5) return null;
      return d;
    } catch (e) { return null; }
  },

  clear(name) {
    try { localStorage.removeItem(this._key(name)); } catch (e) { /* 同上 */ }
  },

  /** 把存下的欄位值寫回（找不到的 id 略過）。 */
  apply(fields) {
    Object.entries(fields || {}).forEach(([id, v]) => {
      const el = document.getElementById(id);
      if (!el || el.type === 'file') return;
      // 棟別選項依工地而定：寫回棟別前先照（已寫回的）工地重建選單，否則選項裡沒有這個值
      if (id === 'building' && typeof window.BUILDING_SYNC === 'function') window.BUILDING_SYNC();
      if (el.type === 'checkbox' || el.type === 'radio') el.checked = !!v;
      else el.value = v;
    });
  },

  /** 有暫存就在 anchor 前面插一張卡問「接著填／捨棄」。 */
  offer(name, anchor, onResume, onDrop) {
    const d = this.load(name);
    if (!d) return;
    this._asking.add(name);
    const t = new Date(d.at);
    const when = `${t.getMonth() + 1}/${t.getDate()} ${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}`;
    const card = document.createElement('div');
    card.className = 'card draft-offer';
    card.innerHTML = `<p>這台裝置有一份 <b>${when}</b> 未送出的暫存（簽名不會暫存，需重簽）。</p>
      <button type="button" data-a="resume">接著填</button>
      <button type="button" class="ghost" data-a="drop">捨棄</button>`;
    card.onclick = async e => {
      const a = e.target.dataset && e.target.dataset.a;
      if (!a) return;
      card.remove();
      this._asking.delete(name);
      if (a === 'drop') {
        this.clear(name);
        if (onDrop) onDrop();
        document.dispatchEvent(new Event('change'));   // 回答之前改的內容現在才存
      } else await onResume(d);
    };
    anchor.parentNode.insertBefore(card, anchor);
  },

  /** 監聽輸入，0.6 秒沒動作就存一次；回傳立即存的函式給頁面在狀態變動時呼叫。
   *  送出成功要先呼叫回傳值的 .stop()：否則送出前一刻排定的那次存檔會在清掉
   *  暫存之後才執行，把已送出的表又存回來。 */
  watch(name, getExtra, statusEl) {
    let timer = null, stopped = false;
    const now = () => {
      clearTimeout(timer);
      if (stopped || Draft._asking.has(name)) return;
      if (Draft.save(name, getExtra()) && statusEl) {
        statusEl.textContent = `已暫存 ${new Date().toTimeString().slice(0, 5)}`;
      }
    };
    const later = () => { clearTimeout(timer); timer = setTimeout(now, 600); };
    document.addEventListener('input', later);
    document.addEventListener('change', later);
    now.stop = () => {
      stopped = true;
      clearTimeout(timer);
      document.removeEventListener('input', later);
      document.removeEventListener('change', later);
    };
    return now;
  },
};

/* ---------------------------------------------------------------------------
   廠商預帶：LINE 出工回報裡這家廠商最近一次的工種與作業主管
   選了廠商就帶出工種、責任人，欄位已有內容時不覆蓋（現場改過的優先）。
   --------------------------------------------------------------------------- */
let VENDOR_HINTS = [];

const _vkey = s => String(s || '').replace(/[\s()（）]/g, '').toLowerCase();

/** 載入工地的預帶資料。 */
async function loadVendorHints(siteId) {
  try { VENDOR_HINTS = await API.get('/api/vendors/hints?site_id=' + encodeURIComponent(siteId)); }
  catch (e) { VENDOR_HINTS = []; }     // 舊版後端沒有這個端點：只是不預帶
}

/** 廠商名稱 → 預帶資料。完全相同優先，其次互相包含（「甲工程 鋼筋綁紮」對「甲工程」）。 */
function vendorHint(name) {
  const k = _vkey(name);
  if (k.length < 2) return null;
  return VENDOR_HINTS.find(h => _vkey(h.vendor) === k)
    || VENDOR_HINTS.find(h => { const hk = _vkey(h.vendor); return hk.length >= 2 && (hk.includes(k) || k.includes(hk)); })
    || null;
}

/** 廠商欄位離開時預帶：targets = { trade: 欄位, person: 欄位 }，空的才填。 */
function bindVendorPrefill(vendorEl, targets) {
  vendorEl.addEventListener('change', () => {
    const h = vendorHint(vendorEl.value);
    const put = (el, v, why) => {
      if (el && v && !el.value.trim()) {
        el.value = v;
        el.title = why;
        el.dispatchEvent(new Event('input', { bubbles: true }));   // 觸發暫存
      }
    };
    const said = h && h.supervisor && optionCanon('person', h.supervisor);
    const person = said || vendorPerson(vendorEl.value);
    // 系統帶入的值送出時要放行，不能自己擋自己
    if (person) COMBO_EXTRA.person.add(person.trim().toLowerCase());
    const by = h ? `依 ${h.report_date} 出工回報預帶，可修改` : '依過去紀錄預帶，請確認';
    if (h) put(targets.trade, h.trade, by);
    put(targets.person, person, said ? by : '依過去紀錄預帶，請確認');
  });
}

/* ---------------------------------------------------------------------------
   可搜尋下拉（預設清單）
   輸入框標 data-combo="欄位"，點進去就列出這個工地的選項，打字即時篩選；找不到
   就按最下方「＋ 新增選項」，存進清單，同工地的人都看得到。每列有 ✎ 改正、✕ 刪除，
   現場就能維護（比照點工系統的名單池）。有選廠商時，同一列的職種／人員會把這家
   廠商用過的排在最前面（data-combo-vendor="廠商欄的 id"）。

   名單是候選清單，單據存的是字串：刪除、改正都不動已送出的單（送出即已簽核存查）。

   全頁共用一個選單、事件掛在 document：表單的列是動態長的，暫存還原也會重建，
   逐欄綁定很容易漏；也不用為了定位多包一層，版面不受影響。
   --------------------------------------------------------------------------- */
let FORM_OPTIONS = {}, FORM_OPTIONS_SITE = null, FORM_OPTIONS_OK = false;
const COMBO_MAX = 60;
const COMBO_FIELD_LABEL = { vendor: '廠商', trade: '職種', person: '人員', work_item: '作業項目', content: '作業內容' };
const PERSON_SEPARATOR = /[\/／、,，;；\s]/;       // 與後端相同：一格一個人
/** 不在清單但合法的值（今日 LINE 回報帶入的），送出檢查時放行。 */
const COMBO_EXTRA = { vendor: new Set(), person: new Set() };

/** 載入工地的預設清單。 */
async function loadFormOptions(siteId) {
  FORM_OPTIONS_SITE = siteId;
  try {
    FORM_OPTIONS = await API.get('/api/form-options?site_id=' + encodeURIComponent(siteId));
    FORM_OPTIONS_OK = true;
  } catch (e) {                        // 地端或舊版後端沒有這個端點：退回廠商主檔、不檢查名單
    FORM_OPTIONS = {};
    FORM_OPTIONS_OK = false;
  }
}

/** 被改正過的值換成新值（LINE 回報裡的舊寫法）。 */
function optionCanon(field, value) {
  const map = (FORM_OPTIONS.renames || {})[field] || {};
  return map[value] || value;
}

/* 以下規則與後端 form-options.ts 相同（cleanVendor、reportVendor），改一邊要同步改另一邊。 */
const WORK_SUFFIX = /鋼承板|續接器|輕隔間|連續壁|電梯井|綁紮|模板|模扳|鷹架|放樣|粉光|防火|壓送|植釘|地改|水電|帷幕|配管|吊裝|泥作|油漆|防水|機電|鋼筋|鋼構|監控|移工|點工|泰工/;
const WORK_TERM = /^(鋼承板|續接器鎖接|續接器|輕隔間|連續壁|鋼筋綁紮|模板|鷹架|放樣|粉光|防火批覆|壓送|植釘|地改|未標示廠商)$/;
const WORK_PREFIX = /^(放樣|測量|泥作|油漆|防水)(?=\S{2})/;
const COMPANY_TAIL = /(公司|工程行|企業社?|實業|工業)$/;
const AREA_PREFIX = /^(住宅|商辦|辦公|[A-Za-z][棟動])(區|棟)?/;

/** 回報廠商欄 → {廠商, 順帶寫在後面的工項}：「某某連續壁」→ 某某＋連續壁。
    後段要是工項才拆：「某某鋼鐵」是另一家。不像廠商名回 vendor=null。 */
function cleanVendor(raw) {
  const s = String(raw ?? '')
    .replace(/[（(][^）)]*[）)]/g, ' ')
    .replace(/\s*\d+\s*[人名工].*$/, '')
    .replace(/^[\s.。．、,，+＋\-]+/, '')
    .replace(AREA_PREFIX, '')
    .trim();
  const m = /^(\S+)\s+(.+)$/.exec(s);
  let vendor = m ? m[1] : s;
  let work = m ? m[2].trim() : null;
  if (WORK_TERM.test(vendor)) {
    if (!work) return { vendor: null, work: vendor };
    [vendor, work] = [work, vendor];
  }
  const pre = WORK_PREFIX.exec(vendor);
  if (pre && !work) { work = pre[1]; vendor = vendor.slice(pre[1].length); }
  const cut = COMPANY_TAIL.test(vendor) ? -1 : vendor.slice(2).search(WORK_SUFFIX);
  if (cut >= 0) {
    work = [vendor.slice(cut + 2).replace('模扳', '模板'), work].filter(Boolean).join(' ');
    vendor = vendor.slice(0, cut + 2);
  }
  if (vendor.length < 2 || vendor.length > 8 || /\d|[A-Za-z]區|區$/.test(vendor)
      || AREA_PREFIX.test(vendor) || /作業主管|勞工|劳工|工人|更正|修正/.test(s)) {
    return { vendor: null, work: null };
  }
  return { vendor, work };
}

/** 回報一列 → 廠商、工項、工種。廠商欄填工項時，廠商常寫在工種欄（兩欄填反）：
    工種欄只有一個沒寫人數、也不像工種的名稱才敢認定。 */
function reportVendor(raw, tradeSummary) {
  const { vendor, work } = cleanVendor(raw);
  const parts = String(tradeSummary ?? '').split(/[、，,；;+＋\n]/).map(p => p.trim())
    .map(p => ({ name: p.replace(/[\s*＊xX×]*\d+\s*[人名工]?$/, '').trim(), p }))
    .filter(x => x.name.length >= 2 && x.name.length <= 10 && !/\d|\*/.test(x.name));
  const swapped = !vendor && work && parts.length === 1 && parts[0].name === parts[0].p
    && !WORK_SUFFIX.test(parts[0].name) && !/[工班]$/.test(parts[0].name);
  return swapped
    ? { vendor: parts[0].name, work, trade: null }
    : { vendor, work, trade: tradeSummary == null ? null : String(tradeSummary) };
}

/** LINE 回報的廠商對到清單，帶進表單才不會多一種寫法。清單上有這個寫法就照清單（現場親手加的）。 */
function listVendor(raw) {
  const v = optionCanon('vendor', String(raw || '').trim());
  if ((FORM_OPTIONS.vendor || []).some(o => o.value === v)) return { vendor: v, work: '' };
  const c = cleanVendor(v);
  return c.vendor ? { vendor: optionCanon('vendor', c.vendor), work: c.work || '' } : { vendor: v, work: '' };
}

/** 工種摘要 → 只留名稱：「電班8、水班1」→「電班、水班」。與後端 splitTrades 同規則，
    「B1F2」這種名稱裡的數字不能刪。 */
function tradeNames(raw) {
  return String(raw || '').split(/[、，,；;+＋\n]/)
    .map(p => p.trim().replace(/[\s*＊xX×]*\d+\s*[人名工]?$/, '').trim())
    .filter(n => n.length >= 2 && n.length <= 10 && !/\d|\*/.test(n)).join('、');
}

/* ---- 工種判斷（tradeClass）------------------------------------------------
   LINE 回報的「工種」欄寫什麼都有：人員組成（工務2、電班11）、工項（模板、壓送）、
   甚至空白只把工項寫在廠商名後面（某某模板）或施作項目裡（牆筋綁紮）。看板要的是
   「今天這家做哪個工種」，所以由三種線索判斷，依可信度：
     1. 工種欄的人員職稱（電班→水電、鋼筋工→鋼筋、起重班→鋼構）：照人數多寡排
     2. 廠商名後面或工種欄寫的工項（某某模板、壓送）
     3. 施作項目的關鍵字（逐段比對，取出現最多的一兩類）
   都判斷不出來回空陣列，畫面退回原文。規則表由上往下比，先比到的算數：
   「輕隔間配管」是水電、「預留筋放樣」是鋼筋，所以水電、鋼筋要排在輕隔間、測量前面。 */
const TRADE_RULES = [
  ['消防', /消防|撒水|灑水/],
  ['水電', /水電|機電|配管|拉線|穿線|管線|電管|風管|給排水|排水|臨時電|臨時水|顧管|BOX|弱電|照明|電纜|配線/],
  ['安全設施', /安全平台|井平台|安全欄杆|欄杆|安全網|護欄|防墜|安衛|安全措施/],
  ['鋼筋', /鋼筋|綁紮|[^鋼]筋|續接|鎖接|植筋|鋼線網/],
  // 「3FL柱牆」「4F版」這種只寫位置的：水電（配管）、鋼筋（牆筋）已先比過，剩下的多是模板
  ['模板', /模板|模扳|鋁模|拆模|封版|封板|底模|[樑梁柱牆版]模|組模|模組立|封模|單面模|吊模|顧模|側模|緊結|支撐鎖固|[樑梁]版|柱牆$|\dF?L?版$/],
  ['混凝土', /澆置|澆築|灌漿|壓送|混凝土|無收縮|灌注|打設/],
  ['鋼構', /鋼構|吊裝|電焊|電銲|剪力釘|植釘|鋼承|塔吊|螺栓|校正|鋪板|舖板|鋪版|舖版|大鋪|大舖|擋板|[樑梁]安裝|爬升/],
  ['鷹架', /鷹架|施工架|外架|搭架|改架|架設|升架|昇架|排架|斜籬|壁拉桿|上下設備/],
  ['輕隔間', /輕隔間|槽鐵/],
  ['泥作', /泥作|粉光|崁縫|嵌縫|砌|打底|磁磚|貼磚|抹灰/],
  ['防水', /防水|止水/],
  ['防火披覆', /防火|鋼網/],
  ['油漆', /油漆|批土|研磨|塗裝/],
  ['門窗', /鋁窗|門窗|站窗/],
  ['帷幕', /帷幕|預埋件/],
  ['電梯', /電梯/],
  ['連續壁', /連續壁|劣質打除/],
  ['地盤改良', /地改|地盤改良/],
  ['土方', /出土|開挖|篩土|整地|挖掘|內運|土方|破碎/],
  ['防颱整備', /防颱/],
  ['測量放樣', /放樣|測量|觀測|標高|畫粉/],
  ['環境整理', /整理|清潔|整頓|打掃/],
];
// 工種欄的人員職稱 → 工種。不在表上、也不在 TRADE_GENERIC 的職稱交給 TRADE_RULES 比
const TRADE_ROLES = [
  ['消防', /^消防/],
  ['水電', /^(電班|電工班|電工|水班|水工班|水電|風管|弱電)/],
  ['鋼筋', /鋼筋|鎖接工|綁紮/],
  ['鋼構', /起重|塔吊|電焊|電銲|剪力釘|磨角|植釘|輪型起重機/],
  ['土方', /^(司機|洗車|PC\d*|篩斗|水車|內運|十輪車|挖土)/],
  ['模板', /^(模板|木工)/],
  ['泥作', /^(泥作|泥水)/],
];
// 不代表工種的職稱（管理、安全、通用人力）：不拿來判斷，也不擋其他線索
const TRADE_GENERIC = /^(工務|工程師|本籍工程師|製圖員|工安|監火員|監火工|本籍工|西工|點工|泰工|工人|勞工|小工)$|移工$/;
// 只有這兩類時才顯示：放樣、整理常是別的工種順帶做的（放樣配管、預留筋放樣）
const TRADE_WEAK = new Set(['測量放樣', '環境整理']);
// 廠商名後面只寫班別（某某移工、某某點工）：沒有其他線索時算通用人力
const TRADE_LABOR = /移工|點工|泰工/;

function _tradeRule(text) {
  for (const [name, re] of TRADE_RULES) if (re.test(text)) return name;
  return null;
}

/** 一列出工回報 → {cats: ['水電', '消防'], by: 'role'|'work'|'tasks'|'labor'|null}。 */
function tradeClass(vendor, tradeSummary, tasks) {
  const c = reportVendor(vendor, tradeSummary);
  // 1. 人員職稱（照人數加總）
  const roleN = new Map();
  const loose = [];                    // 不是職稱的寫法（模板、壓送、7LF梁版施作）
  for (const part of String(c.trade ?? '').split(/[、，,；;+＋\n]/)) {
    const p = part.trim();
    if (!p) continue;
    const m = /^(.*?)[\s*＊xX×]*(\d+)\s*[人名工]?$/.exec(p);
    const name = (m ? m[1] : p).trim();
    const n = m ? Number(m[2]) : 0;
    if (!name || TRADE_GENERIC.test(name)) continue;
    const hit = TRADE_ROLES.find(([, re]) => re.test(name));
    if (hit) roleN.set(hit[0], (roleN.get(hit[0]) || 0) + Math.max(n, 1));
    else loose.push(name);
  }
  if (roleN.size) {
    return { cats: [...roleN].sort((a, b) => b[1] - a[1]).map(x => x[0]), by: 'role' };
  }
  // 2. 廠商名後面或工種欄寫的工項
  const work = [c.work && c.work !== '未標示廠商' ? c.work : '', ...loose].filter(Boolean).join(' ');
  const w = work && _tradeRule(work.replace(/移工|點工|泰工/g, '').trim());
  if (w) return { cats: [w], by: 'work' };
  // 3. 施作項目逐段比對，取出現最多的兩類（同次數照出現順序）
  const count = new Map();
  for (const seg of String(tasks ?? '').split(/[、，,；;\n]/)) {
    const k = seg.trim() && _tradeRule(seg.trim());   // 規則有 $ 結尾：片段前後的空白要先去掉
    if (k) count.set(k, (count.get(k) || 0) + 1);
  }
  if ([...count.keys()].some(k => !TRADE_WEAK.has(k))) for (const k of TRADE_WEAK) count.delete(k);
  if (count.size) {
    return { cats: [...count].sort((a, b) => b[1] - a[1]).slice(0, 2).map(x => x[0]), by: 'tasks' };
  }
  if (TRADE_LABOR.test(work) || TRADE_LABOR.test(String(vendor ?? ''))) return { cats: ['通用人力'], by: 'labor' };
  return { cats: [], by: null };
}
/* ---- 工種判斷 end ---- */

/** 這家廠商平常的人員（LINE 當天沒寫主管時預帶）。沒有回空字串。 */
function vendorPerson(vendor) {
  const map = FORM_OPTIONS.vendor_person || {};
  const k = _vkey(optionCanon('vendor', vendor));
  const hit = Object.keys(map).find(v => _vkey(v) === k);
  return hit ? map[hit] : '';
}

/** 送出檢查：這些欄位的值要來自名單，否則同一家廠商會有五種寫法、報表分組全錯。
    回第一個不合格的 {el, msg}。清單沒載入時不檢查（不能因此送不出去）。 */
function comboCheck(fields) {
  if (!FORM_OPTIONS_OK) return null;
  for (const field of fields) {
    if (!(FORM_OPTIONS[field] || []).length) continue;   // 清單還是空的：無從選起，第一筆可以直接打
    const known = new Set([...(FORM_OPTIONS[field] || []).map(o => o.value.trim().toLowerCase()),
                           ...(COMBO_EXTRA[field] || [])]);
    for (const el of document.querySelectorAll(`input[data-combo="${field}"]`)) {
      const v = el.value.trim();
      // 隱藏的欄位不會送出（改回合格的項目），擋下來使用者也找不到
      if (!v || known.has(v.toLowerCase()) || el.closest('.hidden')) continue;
      return { el, msg: `「${v}」不在${COMBO_FIELD_LABEL[field]}清單中，請從搜尋結果選取或點「＋ 新增選項」加入` };
    }
  }
  return null;
}

const Combo = {
  menu: null, input: null, items: [], active: -1, picking: false,

  /** 這個欄位的選項：這家廠商用過的在前。 */
  source(input) {
    const field = input.dataset.combo;
    let list = (FORM_OPTIONS[field] || []).map(o => Object.assign({ removable: true }, o));
    if (field === 'work_item') {     // 作業項目寫得少的工地，用作業內容補
      const have = new Set(list.map(o => o.value));
      list = list.concat((FORM_OPTIONS.content || []).filter(o => !have.has(o.value))
        .map(o => Object.assign({ removable: false }, o)));
    }
    if (field === 'vendor' && !FORM_OPTIONS_OK) {   // 清單不可用時才退回廠商主檔；平常名單各工地獨立
      const have = new Set(list.map(o => _vkey(o.value)));
      list = list.concat(VENDOR_CACHE.filter(v => !have.has(_vkey(v.name)))
        .map(v => ({ value: v.name, n: 0, vendors: [], removable: false })));
    }
    const vEl = input.dataset.comboVendor && document.getElementById(input.dataset.comboVendor);
    const vendor = vEl ? _vkey(vEl.value) : '';
    const mine = o => vendor && (o.vendors || []).some(x => _vkey(x) === vendor);
    if (vendor) {
      list = list.filter(mine).map(o => Object.assign({ mine: true }, o))
        .concat(list.filter(o => !mine(o)));
    }
    return list;
  },

  /** 空白分詞，每個詞都要出現。 */
  filter(list, text) {
    const words = text.trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return list;
    const hits = list.filter(o => {
      const v = o.value.toLowerCase();
      return words.every(w => v.includes(w));
    });
    // 開頭符合的排前面；sort 穩定，同組仍維持這家廠商優先、次數多的在前
    const head = o => (o.value.toLowerCase().startsWith(words[0]) ? 0 : 1);
    return hits.sort((a, b) => head(a) - head(b));
  },

  open(input) {
    if (!this.menu) {
      this.menu = document.createElement('div');
      this.menu.className = 'combo-menu hidden';
      // 按選單不能讓輸入框失焦，否則 focusout 先把選單關掉，點擊就落空
      this.menu.addEventListener('mousedown', e => e.preventDefault());
      this.menu.addEventListener('click', e => this.onClick(e));
    }
    // 輸入框在開著的對話框（showModal）裡時，選單要掛進那個對話框：對話框在最上層，
    // 掛在 body 的選單會被壓在底下，看不到也點不到
    const host = input.closest('dialog[open]') || document.body;
    if (this.menu.parentNode !== host) host.appendChild(this.menu);
    this.input = input;
    this.render();
  },

  close() {
    if (this.menu) this.menu.classList.add('hidden');
    this.input = null;
    this.active = -1;
  },

  render() {
    const input = this.input;
    const text = input.value;
    const all = this.source(input);
    // 欄位已有內容且正好等於某個選項（剛選好、或帶入的）：列全部方便改選，
    // 這個選項排第一，方向鍵＋Enter 才不會換成別家
    const exact = all.find(o => o.value === text.trim());
    const hits = exact ? [exact, ...all.filter(o => o !== exact)] : this.filter(all, text);
    const shown = hits.slice(0, COMBO_MAX);
    this.items = shown;
    this.active = -1;
    const t = text.trim();
    let html = '', mineHead = false, restHead = false;
    shown.forEach((o, i) => {
      if (o.mine && !mineHead) { html += '<div class="combo-head">這家廠商用過</div>'; mineHead = true; }
      if (!o.mine && mineHead && !restHead) { html += '<div class="combo-head">其他</div>'; restHead = true; }
      const x = o.removable ? `<span class="combo-acts">
        <button type="button" class="combo-x" data-ren="${i}" title="改正：修錯字。名單換成新名字，之後的 LINE 回報也跟著換；已送出的單不動">✎</button>
        <button type="button" class="combo-x" data-hide="${i}" title="刪除：不再出現在清單。已送出的單不動">✕</button></span>` : '';
      html += `<div class="combo-item" data-i="${i}"><span>${esc(o.value)}</span>${x}</div>`;
    });
    if (hits.length > shown.length) html += `<div class="combo-head">還有 ${hits.length - shown.length} 項，請打字縮小範圍</div>`;
    if (!shown.length && !t) html += '<div class="combo-head">清單還是空的，直接輸入即可</div>';
    if (t && !all.some(o => o.value.toLowerCase() === t.toLowerCase())) {
      html += `<div class="combo-item combo-add" data-add="1">＋ 新增選項：「${esc(t)}」</div>`;
    }
    this.menu.innerHTML = html;
    this.menu.classList.toggle('hidden', !html);
    this.place();
  },

  place() {
    const r = this.input.getBoundingClientRect();
    const host = this.menu.parentNode;
    if (host && host.tagName === 'DIALOG') {
      // 對話框是 fixed 定位，選單以它（含捲動）為基準
      const d = host.getBoundingClientRect();
      this.menu.style.left = (r.left - d.left - host.clientLeft + host.scrollLeft) + 'px';
      this.menu.style.top = (r.bottom - d.top - host.clientTop + host.scrollTop + 2) + 'px';
    } else {
      this.menu.style.left = (r.left + window.scrollX) + 'px';
      this.menu.style.top = (r.bottom + window.scrollY + 2) + 'px';
    }
    this.menu.style.minWidth = r.width + 'px';
  },

  pick(value) {
    const input = this.input;
    input.value = value;
    this.close();
    // 廠商欄的預帶、暫存都靠這兩個事件。協議表選完會重排列並把焦點放回來，不能因此又打開
    this.picking = true;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
    this.picking = false;
  },

  onClick(e) {
    if (!this.input) return;
    const hide = e.target.closest('[data-hide]');
    if (hide) { this.hide(this.items[+hide.dataset.hide]); return; }
    const ren = e.target.closest('[data-ren]');
    if (ren) { this.rename(this.items[+ren.dataset.ren]); return; }
    const add = e.target.closest('[data-add]');
    if (add) { this.add(this.input.value.trim()); return; }
    const row = e.target.closest('[data-i]');
    if (row) this.pick(this.items[+row.dataset.i].value);
  },

  async add(value) {
    const input = this.input;
    const field = input.dataset.combo;
    if (field === 'person' && PERSON_SEPARATOR.test(value)) {
      toast('一格只能填一個人名，請分開新增');
      return;
    }
    const vEl = input.dataset.comboVendor && document.getElementById(input.dataset.comboVendor);
    const vendor = vEl ? vEl.value.trim() : '';
    // 先加進本地並選取，不打斷填表；伺服器回來用完整清單覆蓋
    const local = { value, n: 1, vendors: vendor ? [vendor] : [] };
    (FORM_OPTIONS[field] = FORM_OPTIONS[field] || []).unshift(local);
    this.pick(value);
    try {
      const r = await API.post('/api/form-options', { site_id: FORM_OPTIONS_SITE, field, value, vendor });
      FORM_OPTIONS = r.options;
      if (r.value && r.value !== value) input.value = r.value;   // 只差大小寫：用清單既有的寫法
      toast('已新增至本工地共用清單');
    } catch (e) {
      // 本地不能留著：表單會通過檢查，下次重新整理清單裡卻沒有這個值
      FORM_OPTIONS[field] = (FORM_OPTIONS[field] || []).filter(o => o !== local);
      toast('新增失敗，請再試一次：' + e.message);
    }
  },

  async rename(o) {
    const input = this.input;
    const field = input.dataset.combo;
    const label = COMBO_FIELD_LABEL[field];
    const to = (prompt(`把${label}「${o.value}」改成：\n（修錯字用。與清單既有項目相同時會合併。）`, o.value) || '').trim();
    if (!to || to === o.value) return;
    if (field === 'person' && PERSON_SEPARATOR.test(to)) { toast('一格只能填一個人名'); return; }
    if (!confirm(`「${o.value}」→「${to}」\n\n・本工地清單換成新名字，之後的 LINE 回報出現舊寫法也會換成新的\n`
                 + '・已送出的單據維持原樣（已簽核存查）\n・這個動作無法自動復原')) return;
    try {
      const r = await API.post('/api/form-options/rename',
                               { site_id: FORM_OPTIONS_SITE, field, from: o.value, to });
      FORM_OPTIONS = r.options;
      // 表單上正選著舊值的欄位直接換成新值
      document.querySelectorAll(`input[data-combo="${field}"]`).forEach(el => {
        if (el.value.trim() === o.value) {
          el.value = to;
          el.dispatchEvent(new Event('input', { bubbles: true }));
        }
      });
      toast('已改正');
      if (this.input) this.render();
    } catch (e) { toast('改正失敗：' + e.message); }
  },

  async hide(o) {
    const field = this.input.dataset.combo;
    if (!confirm(`刪除「${o.value}」？\n\n若不是錯字，之後新單就選不到了（需要時可再新增）。\n已送出的單據不受影響。`)) return;
    try {
      const r = await API.post('/api/form-options/hide', { site_id: FORM_OPTIONS_SITE, field, value: o.value });
      FORM_OPTIONS = r.options;
      if (this.input) this.render();
    } catch (e) { toast('刪除失敗：' + e.message); }
  },

  keydown(e) {
    if (e.key === 'Escape') { this.close(); return; }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (!this.items.length) return;
      e.preventDefault();
      const n = this.items.length;
      this.active = (this.active + (e.key === 'ArrowDown' ? 1 : n - 1 + (this.active < 0 ? 1 : 0))) % n;
      this.menu.querySelectorAll('[data-i]').forEach((el, i) => {
        el.classList.toggle('on', i === this.active);
        if (i === this.active) el.scrollIntoView({ block: 'nearest' });
      });
    } else if (e.key === 'Enter') {     // 沒用方向鍵選過就是維持原值，不能換成第一筆
      e.preventDefault();
      if (this.active >= 0) this.pick(this.items[this.active].value);
      else this.close();
    }
  },
};

document.addEventListener('focusin', e => {
  if (!Combo.picking && e.target.matches && e.target.matches('input[data-combo]')) Combo.open(e.target);
});
document.addEventListener('click', e => {           // Esc 收起後再點同一格要能打開
  if (!Combo.input && e.target.matches && e.target.matches('input[data-combo]')) Combo.open(e.target);
});
document.addEventListener('input', e => {
  if (Combo.input && e.target === Combo.input) Combo.render();
  // Esc 收起或選完之後繼續打字要能打開；程式帶值（別的欄位）不算
  else if (!Combo.input && !Combo.picking && e.target === document.activeElement
           && e.target.matches('input[data-combo]')) Combo.open(e.target);
});
document.addEventListener('keydown', e => {
  if (Combo.input && e.target === Combo.input) Combo.keydown(e);
});
document.addEventListener('focusout', e => {
  if (Combo.input && e.target === Combo.input) Combo.close();
});
window.addEventListener('resize', () => {          // 手機鍵盤彈出也算 resize，不能關掉
  if (Combo.input) Combo.place();
});

/** 登出並回登入頁。回到登入頁時不要又被 Windows 自動登入（不然按了登出馬上又登進來）；
    要再進來就輸入帳號密碼，或另開分頁。 */
async function signOut() {
  clearViewProject();
  try { await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' }); } catch (e) { /* 照樣回登入頁 */ }
  sessionStorage.setItem('winAuthTried', '1');
  location.href = '/static/index.html';
}

/* 閒置自動登出（地端：branding.idle_minutes；雲端不送就不啟用）。
   伺服器在逾時後清掉登入狀態；這裡負責「時間到就把畫面帶回登入頁」，免得資料一直
   留在沒人顧的螢幕上，並把滑鼠、鍵盤回報給伺服器（每 30 秒最多一次）。
   - 同一個瀏覽器的分頁共用「最後操作時間」（localStorage）：在 A 分頁做事，B 分頁不算閒置。
   - 時間到不自己呼叫登出，而是問伺服器：伺服器也判定閒置才回登入頁。登入狀態是整個瀏覽器
     共用的，一個分頁擅自登出會把正在別的分頁填表的人一起登出。
   - 不收 scroll 事件：看板自動捲動也會觸發；人的捲動已由滾輪、觸控、鍵盤涵蓋。
   看板、即時六格的定時輪詢本身不算活動；但這兩頁是掛在牆上看的，分頁在前景開著時每 2 分鐘回報一次
   活動，所以任何帳號開著都不會閒置登出（使用者 2026-11-19 定）。代價：開著這兩頁時，同一個瀏覽器的
   其他分頁也不會閒置登出。分頁縮到背景就不回報。登入 12 小時上限照舊：看板專用帳號（設定檔
   BOARD_ACCOUNTS）到時會自動重新登入，一般帳號要重新登入（管理員要打密碼）。 */
(async function idleWatch() {
  if (/\/index\.html$/.test(location.pathname)) return;
  const b = await loadBranding();
  const mins = b && b.idle_minutes;
  if (!mins) return;
  const who = async () => (await fetch('/api/me', { credentials: 'same-origin' }).then(r => r.json())).user;
  try {
    const me = await fetch('/api/me', { credentials: 'same-origin' }).then(r => r.json());
    if (!me.user || me.board) return;                   // 看板專用帳號（BOARD_ACCOUNTS）不閒置登出
  } catch (e) { return; }
  if (/\/(dashboard|cctv-grid)\.html$/.test(location.pathname)) {   // 看板、即時六格：開著就算在用
    const beat = () => {
      if (document.visibilityState !== 'visible') return;
      fetch('/api/activity', { method: 'POST', credentials: 'same-origin' }).catch(() => {});
    };
    beat();
    setInterval(beat, Math.min(2 * 60, mins * 30) * 1000);  // 間隔不超過閒置時間的一半
    document.addEventListener('visibilitychange', beat);
    return;
  }
  const LIMIT = mins * 60 * 1000, KEY = 'idleLast';
  const shared = () => { try { return Number(localStorage.getItem(KEY)) || 0; } catch (e) { return 0; } };
  let last = Date.now(), wrote = 0, pinged = Date.now();
  const mark = () => {
    last = Date.now();
    if (last - wrote > 5 * 1000) {
      wrote = last;
      try { localStorage.setItem(KEY, String(last)); } catch (e) { /* 無痕模式等存不了：只看本分頁 */ }
    }
    if (last - pinged > 30 * 1000) {
      pinged = last;
      fetch('/api/activity', { method: 'POST', credentials: 'same-origin' }).catch(() => {});
    }
  };
  ['mousemove', 'mousedown', 'keydown', 'touchstart', 'wheel']
    .forEach(e => addEventListener(e, mark, { passive: true, capture: true }));
  const timer = setInterval(async () => {
    if (Date.now() - Math.max(last, shared()) < LIMIT) return;
    let still;
    try { still = await who(); } catch (e) { return; }  // 伺服器沒回應：下一輪再問
    if (still) return;                                  // 別的分頁還有人在用
    clearInterval(timer);
    sessionStorage.setItem('winAuthTried', '1');        // 回登入頁時不要又被 Windows 自動登入
    sessionStorage.setItem('idleOut', String(mins));
    location.reload();
  }, 15 * 1000);
})();
