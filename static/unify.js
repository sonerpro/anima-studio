/* 全局统一层（所有页面自动注入）：
 *   1) 白天/黑夜开关（存 localStorage.anima_mode，跟首页 index.html 同一套）
 *   2) 底部「本工作流最近图片」条 —— 点击缩略图直达全屏大图，点「全部」进网格并自动刷新最新图
 *   3) 支持手势滑动 + 键盘左右翻页 + Esc 逐层关闭
 * 依赖：/static/unify.css（由 server 的 _html_page 注入）
 */
(function () {
  if (window.__unify) return;
  window.__unify = true;

  var K = new URLSearchParams(location.search).get('k') || localStorage.getItem('anima_token') || '';
  if (K) localStorage.setItem('anima_token', K);
  var QS = K ? ('&k=' + encodeURIComponent(K)) : '';

  var MAP = {
    '/': { kinds: 'anima', label: 'Anima 抽卡' },
    '/anima-clone': { kinds: 'anima', label: 'Anima 照图' },
    '/mj': { kinds: 'mj', label: 'MJ 手机同源' },
    '/moss': { kinds: 'mj', label: 'MOSS 一采' },
    '/mega': { kinds: 'mj', label: '巨构巨物' },
    '/k2': { kinds: 'mj', albums: '漫转真', label: '漫转真' },
    '/same': { kinds: 'mj', albums: '同人四组', label: '同人四组' },
    '/anime': { kinds: 'mj', albums: 'Krea2 动漫', label: 'Krea2 动漫' },
    '/h3': { kinds: 'video,mj', albums: 'H3 视频', label: 'H3 视频' },
    '/upscale': { kinds: 'upscale', label: '放大' },
    '/video': { kinds: 'video,vupscale', label: '视频' },
    '/anima-v6': { kinds: 'v6', label: 'Anima V6' }
  };
  var here = location.pathname.replace(/\/+$/, '') || '/';
  var cfg = MAP[here] || null;
  var isStudioCanvas = document.documentElement.hasAttribute('data-studio-canvas') || (document.body && document.body.hasAttribute('data-studio-canvas'));
  if (!cfg) return;

  /* ---------------- 主题 ---------------- */
  var THEME_KEY = 'anima_mode';
  var hadOwnTheme = document.documentElement.hasAttribute('data-theme');
  if (!hadOwnTheme && !isStudioCanvas) document.documentElement.classList.add('unify-theme');

  function applyTheme(mode) {
    document.documentElement.setAttribute('data-theme', mode);
    try { localStorage.setItem(THEME_KEY, mode); } catch (e) {}
    var b = document.getElementById('unifyTheme');
    if (b) {
      b.textContent = (mode === 'light') ? '🌙' : '☀️';
      b.title = (mode === 'light') ? '切到黑夜' : '切到白天';
    }
  }
  var mode = 'dark';
  try { mode = localStorage.getItem(THEME_KEY) || mode; } catch (e) {}
  var forced = new URLSearchParams(location.search).get('theme');
  if (forced === 'light' || forced === 'dark') mode = forced;
  applyTheme(mode);
  if (isStudioCanvas) return;

  /* ---------------- DOM ---------------- */
  function el(tag, cls, txt) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (txt != null) n.textContent = txt;
    return n;
  }

  var bar = el('div'); bar.id = 'unifyBar';
  var themeBtn = el('button', 'ub-theme', '☀️'); themeBtn.id = 'unifyTheme'; themeBtn.type = 'button';
  themeBtn.onclick = function () {
    applyTheme((document.documentElement.getAttribute('data-theme') === 'light') ? 'dark' : 'light');
  };
  var thumbs = el('div'); thumbs.id = 'unifyThumbs';
  var allBtn = el('button', 'ub-all', '全部'); allBtn.type = 'button';
  bar.appendChild(themeBtn); bar.appendChild(thumbs); bar.appendChild(allBtn);
  document.body.appendChild(bar);
  document.body.classList.add('unify-has-bar');
  applyTheme(mode);

  var viewer = el('div'); viewer.id = 'unifyViewer';
  viewer.innerHTML =
    '<div class="uv-head"><b>' + cfg.label + ' · 最近生成</b><span id="unifyCount"></span>' +
    '<button type="button" id="unifyRefresh">刷新</button>' +
    '<button type="button" id="unifyClose">关闭</button></div>' +
    '<div class="uv-body"><div id="unifyGrid"></div>' +
    '<button type="button" id="unifyMore">加载更多</button></div>';
  document.body.appendChild(viewer);

  var full = el('div'); full.id = 'unifyFull';
  full.innerHTML =
    '<div class="uf-img"><img alt=""></div>' +
    '<div class="uf-bar"><button type="button" id="unifyPrev" aria-label="上一张">‹</button>' +
    '<span id="unifyPos"></span>' +
    '<button type="button" id="unifyNext" aria-label="下一张">›</button>' +
    '<button type="button" id="unifySave">保存原图</button>' +
    '<button type="button" id="unifyClose2">返回</button></div>';
  document.body.appendChild(full);

  var state = { items: [], barItems: [], offset: 0, hasMore: false, cur: -1, loading: false, total: 0 };

  function url(path) {
    if (!path) return '';
    if (!K) return path;
    return path + (path.indexOf('?') >= 0 ? '&' : '?') + 'k=' + encodeURIComponent(K);
  }

  function fetchRecent(limit, offset) {
    var q = '/api/recent?kinds=' + encodeURIComponent(cfg.kinds) +
      (cfg.albums ? '&albums=' + encodeURIComponent(cfg.albums) : '') +
      '&limit=' + limit + '&offset=' + offset + QS;
    return fetch(q, { headers: K ? { 'X-Token': K } : {} }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    });
  }

  function loadBar() {
    fetchRecent(12, 0).then(function (d) {
      thumbs.innerHTML = '';
      var list = (d && d.items) || [];
      state.barItems = list;
      if (!list.length) {
        thumbs.appendChild(el('span', 'ub-empty', '这个工作流还没有出图'));
        allBtn.style.display = 'none';
        return;
      }
      allBtn.style.display = '';
      list.forEach(function (it, idx) {
        var img = el('img');
        img.loading = 'lazy';
        img.src = url(it.thumb);
        img.onerror = function () { img.remove(); };
        img.title = (it.label || '') + (it.time ? (' · ' + it.time) : '');
        img.onclick = function () {
          if (!state.items.length || state.items[0].filename !== list[0].filename) {
            state.items = list.slice();
            state.total = d.total || list.length;
            state.offset = list.length;
            state.hasMore = !!d.has_more;
          }
          openFull(idx);
        };
        thumbs.appendChild(img);
      });
    }).catch(function () {
      thumbs.innerHTML = '';
      thumbs.appendChild(el('span', 'ub-empty', '读取失败'));
    });
  }

  function renderGrid(reset) {
    var grid = document.getElementById('unifyGrid');
    if (reset) grid.innerHTML = '';
    var start = reset ? 0 : grid.children.length;
    state.items.slice(start).forEach(function (it, i) {
      var idx = start + i;
      var img = el('img');
      img.loading = 'lazy';
      img.src = url(it.thumb);
      img.onerror = function () { img.remove(); };
      img.onclick = function () { openFull(idx); };
      grid.appendChild(img);
    });
    document.getElementById('unifyCount').textContent =
      '共 ' + state.total + ' 张' + (state.hasMore ? '（已加载 ' + state.items.length + '）' : '');
    document.getElementById('unifyMore').style.display = state.hasMore ? '' : 'none';
  }

  function refreshViewer() {
    if (state.loading) return;
    state.loading = true;
    fetchRecent(40, 0).then(function (d) {
      state.items = d.items || [];
      state.total = d.total || 0;
      state.offset = state.items.length;
      state.hasMore = !!d.has_more;
      renderGrid(true);
    }).catch(function () {}).then(function () { state.loading = false; });
  }

  function openViewer() {
    viewer.classList.add('on');
    if (state.items.length) renderGrid(true);
    refreshViewer();
  }

  function openFull(idx) {
    if (idx < 0 || idx >= state.items.length) return;
    state.cur = idx;
    var it = state.items[idx];
    var img = full.querySelector('img');
    img.src = url(it.view + '?w=2000');
    document.getElementById('unifyPos').textContent = (idx + 1) + ' / ' + state.items.length;
    full.classList.add('on');
  }

  allBtn.onclick = openViewer;
  document.getElementById('unifyRefresh').onclick = refreshViewer;
  document.getElementById('unifyClose').onclick = function () { viewer.classList.remove('on'); };
  document.getElementById('unifyMore').onclick = function () {
    if (state.loading) return;
    state.loading = true;
    fetchRecent(40, state.offset).then(function (d) {
      state.items = state.items.concat(d.items || []);
      state.total = d.total || state.total;
      state.offset = state.items.length;
      state.hasMore = !!d.has_more;
      renderGrid(false);
    }).catch(function () {}).then(function () { state.loading = false; });
  };
  document.getElementById('unifyPrev').onclick = function () { openFull(state.cur - 1); };
  document.getElementById('unifyNext').onclick = function () { openFull(state.cur + 1); };
  document.getElementById('unifySave').onclick = function () {
    var it = state.items[state.cur];
    if (!it) return;
    if (window.AnimaStudio && window.AnimaStudio.saveMedia) {
      window.AnimaStudio.saveMedia(it);
      return;
    }
    var raw = it.img || it.url || '';
    if (raw.indexOf('/view/') >= 0) raw = raw.replace('/view/', '/img/');
    if (raw && raw.indexOf('dl=1') < 0) raw += (raw.indexOf('?') >= 0 ? '&' : '?') + 'dl=1';
    var a0 = document.createElement('a');
    a0.href = url(raw);
    a0.rel = 'noopener';
    document.body.appendChild(a0);
    a0.click();
    setTimeout(function () { a0.remove(); }, 2000);
  };
  document.getElementById('unifyClose2').onclick = function () { full.classList.remove('on'); };

  // 手势：大图上左右滑翻页
  var tx = 0;
  full.addEventListener('touchstart', function (e) { tx = e.touches[0].clientX; }, { passive: true });
  full.addEventListener('touchend', function (e) {
    var dx = e.changedTouches[0].clientX - tx;
    if (Math.abs(dx) > 60) openFull(state.cur + (dx < 0 ? 1 : -1));
  }, { passive: true });

  // 键盘：Esc 逐层关闭，左右键翻图
  document.addEventListener('keydown', function (e) {
    if (full.classList.contains('on')) {
      if (e.key === 'Escape') { full.classList.remove('on'); return; }
      if (e.key === 'ArrowLeft') { openFull(state.cur - 1); return; }
      if (e.key === 'ArrowRight') { openFull(state.cur + 1); return; }
    } else if (viewer.classList.contains('on') && e.key === 'Escape') {
      viewer.classList.remove('on');
    }
  });

  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) loadBar();
  });
  setInterval(function () { if (!document.hidden && !viewer.classList.contains('on')) loadBar(); }, 20000);

  loadBar();
})();
