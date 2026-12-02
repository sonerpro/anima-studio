/* 侧边栏导航：按高频使用重构（6 大主力创作 + 画廊，其余工具折叠进「更多工具」）。 */
(function () {
  if (window.__animaNav) return;
  window.__animaNav = true;

  var K = new URLSearchParams(location.search).get('k') || localStorage.getItem('anima_token') || '';
  if (K) localStorage.setItem('anima_token', K);
  var QS = K ? ('?k=' + encodeURIComponent(K)) : '';

  var PRIMARY = [
    { href: '/anime',    label: 'Krea2 动漫',  icon: 'brush', match: function (p) { return p === '/anime'; } },
    { href: '/',         label: 'Anima 抽卡',  icon: 'home',  match: function (p) { return p === '/'; } },
    { href: '/mj',       label: 'MJ 4.5',      icon: 'spark', match: function (p) { return p === '/mj'; } },
    { href: '/anima-v6', label: 'Anima V6',    icon: 'wand',  match: function (p) { return p === '/anima-v6'; } },
    { href: '/k2',       label: '漫转真',      icon: 'wand',  match: function (p) { return p === '/k2'; } },
    { href: '/h3',       label: 'H3 视频',     icon: 'video', match: function (p) { return p === '/h3'; } },
    { href: '/charsheet', label: '角色设定图', icon: 'users', match: function (p) { return p === '/charsheet'; } },
    { href: '/moss-final', label: 'MOSS 收官流', icon: 'moss', match: function (p) { return p === '/moss-final'; } },
    { href: '/qwen21',     label: 'Qwen2.1 9步', icon: 'wand', match: function (p) { return p === '/qwen21'; } },
    { href: '/variants', label: '创意词库',    icon: 'spark', match: function (p) { return p === '/variants'; } },
    { href: '/gallery',  label: '全站画廊',    icon: 'grid',  match: function (p) { return p === '/gallery'; } }
  ];

  var MORE = [
    { href: '/anima-clone', label: 'Anima 照图', icon: 'wand',  match: function (p) { return p === '/anima-clone'; } },
    { href: '/same',        label: '同人四组',   icon: 'users', match: function (p) { return p === '/same'; } },
    { href: '/moss',        label: 'MOSS 一采',  icon: 'moss',  match: function (p) { return p === '/moss'; } },
    { href: '/mega',        label: '巨构巨物',   icon: 'tower', match: function (p) { return p === '/mega'; } },
    { href: '/upscale',     label: '图片放大',   icon: 'up',    match: function (p) { return p === '/upscale'; } },
    { href: '/video',       label: '视频放大',   icon: 'video', match: function (p) { return p === '/video'; } },
    { href: '/static/danyin/index.html', label: '丹引试片', icon: 'video',
      match: function (p) { return p.indexOf('/static/danyin') === 0; } }
  ];

  var ICONS = {
    home: '<path d="M12 3.5l2.1 5.4L19.5 11l-5.4 2.1L12 18.5l-2.1-5.4L4.5 11l5.4-2.1z"/>',
    spark: '<path d="M12 3.5a8.5 8.5 0 1 0 0 17c1.4 0 2.2-.9 2.2-2 0-1.1-.9-1.8-1.8-1.8h-.9c-.6 0-1-.4-1-1s.4-1 1-1h2.6c2.4 0 4.4-2 4.4-4.4C18.5 6 15.5 3.5 12 3.5z"/>',
    moss: '<path d="M4.5 17.5c2.6 0 4.2-1.9 4.2-4.4 0-2.7-2.1-5-4.2-5"/><path d="M9.6 15.6c2.6 0 4.2-1.9 4.2-4.4 0-2.7-2.1-5-4.2-5"/><path d="M14.7 13.7c2.6 0 4.2-1.9 4.2-4.4 0-2.7-2.1-5-4.2-5"/><path d="M3.5 19h17"/>',
    tower: '<path d="M8 20V9h8v11"/><path d="M5 20h14"/><path d="M12 5.5V3"/><path d="M9.5 9 12 6.5 14.5 9"/><path d="M11 20v-4h2v4"/>',
    up: '<circle cx="10.5" cy="10.5" r="6"/><path d="M15.2 15.2 20 20M10.5 8.2v4.6M8.2 10.5h4.6"/>',
    video: '<rect x="3" y="6" width="12" height="12" rx="2.5"/><path d="M16 11l5-3v8l-5-3z"/>',
    wand: '<path d="M4 20l9-9"/><path d="M13.5 4.5l1.2 2.4 2.4 1.2-2.4 1.2-1.2 2.4-1.2-2.4-2.4-1.2 2.4-1.2z"/><path d="M18.5 13.5l.9 1.8 1.8.9-1.8.9-.9 1.8-.9-1.8-1.8-.9 1.8-.9z"/>',
    brush: '<path d="M4 20c3 0 5-2 5-5 0-1.5 1-2.5 2.5-2.5S14 13.5 14 15"/><path d="M15 4.5l4.5 4.5-7 7-4.5-4.5z"/>',
    users: '<circle cx="9" cy="8" r="3"/><path d="M3.5 19c0-3 2.5-5 5.5-5s5.5 2 5.5 5"/><circle cx="17" cy="9" r="2.2"/><path d="M15.5 19c0-2.2 1.6-3.6 3.5-3.6"/>',
    grid: '<rect x="3.5" y="5.5" width="13" height="13" rx="2.5"/><path d="M7.5 18.5h10a3 3 0 0 0 3-3v-10"/>'
  };

  var css = ''
    + 'header,.g-top,.bar{padding-left:62px}'
    + '.an-ham{position:fixed;left:12px;top:calc(6px + env(safe-area-inset-top));z-index:90;'
    + 'width:44px;height:44px;border-radius:var(--r-pill,999px);border:1px solid rgba(255,255,255,.18);'
    + 'background:rgba(24,27,42,.72);'
    + 'display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;cursor:pointer;'
    + 'box-shadow:0 4px 14px rgba(0,0,0,.22),inset 0 1px 0 rgba(255,255,255,.20);transition:background .16s,border-color .16s,transform .16s}'
    + '.an-ham:hover{background:rgba(255,92,138,.18);border-color:rgba(255,92,138,.55)}'
    + '.an-ham:active{transform:scale(.95)}'
    + '.an-ham i{display:block;width:16px;height:2px;border-radius:2px;background:#eef0f6;font-style:normal}'
    + '.an-mask{position:fixed;inset:0;background:rgba(4,6,12,.48);'
    + 'z-index:91;opacity:0;pointer-events:none;transition:opacity .2s ease}'
    + '.an-mask.on{opacity:1;pointer-events:auto}'
    + '.an-draw{position:fixed;left:10px;top:calc(10px + env(safe-area-inset-top));'
    + 'bottom:calc(10px + env(safe-area-inset-bottom));width:min(74vw,248px);z-index:92;'
    + 'border-radius:24px;border:1px solid rgba(255,255,255,.18);'
    + 'background:rgba(16,19,32,.78);background-image:linear-gradient(180deg,rgba(255,255,255,.09),rgba(255,255,255,.02) 40%,transparent);'
    + '-webkit-backdrop-filter:blur(14px) saturate(155%);backdrop-filter:blur(14px) saturate(155%);'
    + 'box-shadow:0 18px 44px rgba(0,0,0,.48), inset 0 1px 0 rgba(255,255,255,.20);'
    + 'transform:translateX(-118%);transition:transform .24s cubic-bezier(.32,.72,.24,1);'
    + 'display:flex;flex-direction:column;padding:12px 10px 12px;overflow-y:auto;overflow-x:hidden;'
    + 'overscroll-behavior:contain;-webkit-overflow-scrolling:touch}'
    + '.an-draw.on{transform:none}'
    + '.an-draw-head{display:flex;align-items:center;justify-content:space-between;padding:4px 8px 10px;'
    + 'margin-bottom:6px;border-bottom:1px solid rgba(255,255,255,.08)}'
    + '.an-brand{font-size:15px;font-weight:750;letter-spacing:.3px;'
    + 'background:linear-gradient(100deg,#ff6b98,#ff9d5c);-webkit-background-clip:text;background-clip:text;color:transparent}'
    + '.an-close{width:32px;height:32px;min-height:32px!important;border-radius:999px!important;border:1px solid rgba(255,255,255,.12);'
    + 'background:rgba(255,255,255,.06);color:#c5ccd8;font-size:14px;display:inline-flex;align-items:center;justify-content:center;cursor:pointer}'
    + '.an-draw h3{margin:8px 8px 4px;font-size:11px;letter-spacing:.8px;text-transform:uppercase;color:#8c95a6;font-weight:700}'
    + '.an-draw a{position:relative;display:flex;align-items:center;gap:10px;min-height:42px;padding:9px 11px;border-radius:12px;'
    + 'color:#e4e9f2;text-decoration:none;font-size:14px;font-weight:550;line-height:1.2;transition:background .16s,color .16s}'
    + '.an-draw a.on{background:rgba(255,92,138,.16);color:#ffd9e4;font-weight:650}'
    + '.an-draw a.on::before{content:"";position:absolute;left:0;top:10px;bottom:10px;width:3px;border-radius:3px;'
    + 'background:linear-gradient(180deg,#ff5c8a,#ff9d5c)}'
    + '.an-draw a:hover{background:rgba(255,255,255,.08)}'
    + '.an-draw a svg{width:17px;height:17px;flex:none;fill:none;stroke:currentColor;stroke-width:1.75;'
    + 'stroke-linecap:round;stroke-linejoin:round;opacity:.9}'
    + '.an-more-btn{width:100%;display:flex;align-items:center;justify-content:space-between;min-height:38px!important;'
    + 'padding:6px 10px;margin-top:6px;border:0;border-radius:10px!important;background:transparent;color:#8c95a6;'
    + 'font-size:12px;font-weight:650;cursor:pointer;text-align:left}'
    + '.an-more-btn:hover{background:rgba(255,255,255,.06);color:#cdd4e0}'
    + '.an-more-box{display:none;flex-direction:column;padding-top:2px}'
    + '.an-more-box.open{display:flex}'
    + '.an-draw .an-sep{height:1px;background:rgba(255,255,255,.08);margin:10px 6px}'
    + '.an-draw .an-foot{margin-top:auto;font-size:11px;line-height:1.45;color:#828c9c;padding:6px 8px 2px}'
    + '.an-task-bar{position:fixed;top:env(safe-area-inset-top);left:0;right:0;height:14px;z-index:94;'
    + 'display:none;cursor:pointer;background:transparent;-webkit-tap-highlight-color:transparent}'
    + '.an-task-bar.active{display:block}'
    + '.an-task-track{position:absolute;top:0;left:0;right:0;height:3px;background:rgba(255,255,255,.10);overflow:hidden}'
    + 'html[data-theme="light"] .an-task-track{background:rgba(15,23,42,.08)}'
    + '.an-task-fill{height:100%;width:38%;border-radius:0 3px 3px 0;'
    + 'background:linear-gradient(90deg,#ff4b84,#ff9966,#ff5c8a);'
    + 'box-shadow:0 0 8px rgba(255,88,136,.65);transition:width .28s ease}'
    + '.an-task-bar.indet .an-task-fill{width:38%;animation:anBarSlide 1.5s cubic-bezier(.4,0,.2,1) infinite}'
    + '.an-task-bar.done .an-task-fill{width:100%!important;animation:none;background:#4ade80;box-shadow:0 0 8px rgba(74,222,128,.55)}'
    + '@keyframes anBarSlide{0%{transform:translateX(-110%)}100%{transform:translateX(310%)}}'
    + '.an-task-pop{position:fixed;top:calc(16px + env(safe-area-inset-top));left:50%;transform:translateX(-50%);z-index:95;'
    + 'width:min(92vw,330px);max-height:70dvh;overflow-y:auto;border-radius:18px;'
    + 'border:1px solid rgba(255,255,255,.14);background:rgba(17,19,28,.94);color:#eef0f6;'
    + '-webkit-backdrop-filter:blur(24px) saturate(160%);backdrop-filter:blur(24px) saturate(160%);'
    + 'box-shadow:0 18px 48px rgba(0,0,0,.52);padding:12px;display:none}'
    + 'html[data-theme="light"] .an-task-pop{background:rgba(255,255,255,.97);color:#141824;border-color:#dce2ec;box-shadow:0 16px 40px rgba(18,24,42,.16)}'
    + '.an-task-pop.on{display:block}'
    + '.an-tp-hd{display:flex;align-items:center;justify-content:space-between;font-size:12px;font-weight:700;color:#98a0b3;margin:2px 2px 8px}'
    + '.an-tp-item{display:flex;align-items:center;gap:10px;padding:8px 9px;border-radius:12px;text-decoration:none;color:inherit;'
    + 'background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.07);margin-bottom:7px;transition:background .15s}'
    + 'html[data-theme="light"] .an-tp-item{background:#f3f5fa;border-color:#e2e6f0}'
    + '.an-tp-item:hover{background:rgba(255,92,138,.12)}'
    + '.an-tp-thumb{width:38px;height:48px;border-radius:8px;object-fit:cover;flex:none;background:#0e1017}'
    + '.an-tp-spin{width:38px;height:48px;border-radius:8px;flex:none;display:flex;align-items:center;justify-content:center;background:rgba(255,92,138,.12);color:#ff5c8a;font-size:15px}'
    + '.an-tp-meta{min-width:0;flex:1}'
    + '.an-tp-title{font-size:13px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}'
    + '.an-tp-sub{font-size:11px;color:#959db0;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}';

  var st = document.createElement('style');
  st.textContent = css;
  document.head.appendChild(st);

  var tab = document.querySelector('.tabbar');
  if (tab) tab.style.display = 'none';

  var ham = document.createElement('div');
  ham.className = 'an-ham';
  ham.setAttribute('role', 'button');
  ham.setAttribute('aria-label', '菜单');
  ham.setAttribute('aria-expanded', 'false');
  ham.tabIndex = 0;
  ham.innerHTML = '<i></i><i></i><i></i>';

  var mask = document.createElement('div');
  mask.className = 'an-mask';

  function renderLink(it) {
    var on = it.match(location.pathname) ? ' class="on"' : '';
    if (it.href === '#gallery') {
      return '<a href="#" data-gallery="1"' + on + '><svg viewBox="0 0 24 24">' + ICONS[it.icon] + '</svg>' + it.label + '</a>';
    }
    return '<a href="' + it.href + QS + '"' + on + '><svg viewBox="0 0 24 24">' + ICONS[it.icon] + '</svg>' + it.label + '</a>';
  }

  var inMore = MORE.some(function (it) { return it.match(location.pathname); });
  var draw = document.createElement('nav');
  draw.className = 'an-draw';
  draw.innerHTML =
    '<div class="an-draw-head"><span class="an-brand">Anima Studio</span>'
    + '<button type="button" class="an-close" aria-label="关闭菜单">✕</button></div>'
    + '<h3>主力创作</h3>'
    + PRIMARY.map(renderLink).join('')
    + '<div class="an-sep"></div>'
    + '<button type="button" class="an-more-btn" id="anMoreBtn"><span>更多工具（' + MORE.length + '）</span><span>' + (inMore ? '▴' : '▾') + '</span></button>'
    + '<div class="an-more-box' + (inMore ? ' open' : '') + '" id="anMoreBox">' + MORE.map(renderLink).join('') + '</div>'
    + '<div class="an-sep"></div>'
    + '<div class="an-foot" id="anSysFoot">Anima Studio · 本地 ComfyUI 驱动</div>';

  function refreshSysFoot() {
    var el = draw.querySelector('#anSysFoot');
    if (!el) return;
    fetch('/api/system/overview' + QS, { headers: K ? { 'X-Token': K } : {} })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (s) {
        if (!s) return;
        if (s.comfy_online) {
          el.innerHTML = '🟢 ' + (s.gpu_name || 'GPU') + ' · 显存 ' + s.vram_used_gb + '/' + s.vram_total_gb + 'GB (' + s.vram_pct + '%)'
            + (s.ai_model ? ('<br>✨ AI：' + s.ai_model) : '');
        } else {
          el.innerHTML = '🔴 ComfyUI 未连接（8188）';
        }
      }).catch(function () {});
  }

  function open() { draw.classList.add('on'); mask.classList.add('on'); ham.setAttribute('aria-expanded', 'true'); refreshSysFoot(); }
  function close() { draw.classList.remove('on'); mask.classList.remove('on'); ham.setAttribute('aria-expanded', 'false'); }
  ham.onclick = open;
  var closeBtn = draw.querySelector('.an-close');
  if (closeBtn) closeBtn.onclick = close;
  var moreBtn = draw.querySelector('#anMoreBtn'), moreBox = draw.querySelector('#anMoreBox');
  if (moreBtn && moreBox) {
    moreBtn.onclick = function () {
      var isOpen = moreBox.classList.toggle('open');
      moreBtn.lastElementChild.textContent = isOpen ? '▴' : '▾';
    };
  }
  ham.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
      e.preventDefault();
      if (draw.classList.contains('on')) close(); else open();
    }
  });
  mask.onclick = close;
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });

  function openGalleryDirect() {
    if (!(window.AnimaGallery && typeof window.AnimaGallery.open === 'function')) return;
    window.AnimaGallery.open({
      fetch: function () {
        return fetch('/api/jobs?limit=600', { headers: K ? { 'X-Token': K } : {} }).then(function (r) { return r.json(); });
      },
      withToken: function (u) {
        if (!K || !u) return u;
        return u + (u.indexOf('?') >= 0 ? '&' : '?') + 'k=' + encodeURIComponent(K);
      },
      api: function (path, opts) {
        opts = opts || {};
        opts.headers = Object.assign({ 'Content-Type': 'application/json', 'X-Token': K }, opts.headers || {});
        return fetch(path, opts).then(function (r) {
          return r.json().then(function (j) {
            if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status));
            return j;
          });
        });
      },
      goMj: function () { location.href = '/mj' + QS; },
      token: K
    });
  }

  document.addEventListener('click', function (e) {
    var a = e.target && e.target.closest && e.target.closest('[data-gallery]');
    if (!a) return;
    e.preventDefault();
    close();
    var g = document.getElementById('openGallery') || document.getElementById('tabGal');
    if (g) {
      try { g.click(); } catch (err) {}
      setTimeout(function () {
        var ov = document.getElementById('animaGal');
        if (ov && ov.hidden && window.AnimaGallery && typeof window.AnimaGallery.open === 'function') openGalleryDirect();
      }, 260);
      return;
    }
    if (window.AnimaGallery && typeof window.AnimaGallery.open === 'function') { openGalleryDirect(); return; }
    location.href = '/?gallery=1' + (K ? '&k=' + encodeURIComponent(K) : '');
  });

  function mount() {
    ensureHeader();
    document.body.appendChild(ham);
    document.body.appendChild(mask);
    document.body.appendChild(draw);
    mountGlobalTasks();
    if (!document.documentElement.hasAttribute('data-studio-canvas')) {
      padForBottomBars();
      window.addEventListener('load', padForBottomBars);
      setTimeout(padForBottomBars, 1200);
    }
  }

  function mountGlobalTasks() {
    var bar = document.createElement('div');
    bar.className = 'an-task-bar';
    bar.setAttribute('role', 'button');
    bar.setAttribute('aria-label', '后台任务进度');
    bar.innerHTML = '<div class="an-task-track"><div class="an-task-fill" id="anTaskFill"></div></div>';

    var pop = document.createElement('div');
    pop.className = 'an-task-pop';
    document.body.appendChild(bar);
    document.body.appendChild(pop);

    bar.onclick = function (e) {
      e.stopPropagation();
      pop.classList.toggle('on');
    };
    document.addEventListener('click', function (e) {
      if (pop.classList.contains('on') && !pop.contains(e.target) && !bar.contains(e.target)) {
        pop.classList.remove('on');
      }
    });

    function fmtAgo(sec) {
      if (sec < 60) return sec + '秒前';
      return Math.floor(sec / 60) + '分钟前';
    }
    function tokUrl(u) {
      if (!u || !K) return u || '';
      return u + (u.indexOf('?') >= 0 ? '&' : '?') + 'k=' + encodeURIComponent(K);
    }

    var pollTimer = null;
    var hasLiveStep = false;
    function pollTasks() {
      if (document.hidden) { schedule(6000); return; }
      fetch('/api/active-tasks' + QS, { headers: K ? { 'X-Token': K } : {} })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          if (!d) { schedule(8000); return; }
          var run = d.running || [];
          var done = d.recent_done || [];
          var comfyCnt = (d.comfy_running || 0) + (d.comfy_pending || 0);
          var activeTotal = Math.max(run.length, comfyCnt);

          if (activeTotal > 0) {
            bar.classList.add('active');
            bar.classList.remove('done');
            if (!hasLiveStep) bar.classList.add('indet');
            bar.title = '生成中 ' + activeTotal + ' 个任务（点击查看）';
          } else if (done.length > 0 && done[0].ago <= 120) {
            hasLiveStep = false;
            bar.classList.add('active', 'done');
            bar.classList.remove('indet');
            bar.title = '刚完成 ' + done.length + ' 个任务（点击查看）';
          } else {
            hasLiveStep = false;
            bar.classList.remove('active', 'done', 'indet');
            pop.classList.remove('on');
          }

          var html = '';
          if (run.length || comfyCnt) {
            html += '<div class="an-tp-hd"><span>正在进行（ComfyUI 队列 ' + comfyCnt + '）</span></div>';
            run.forEach(function (it) {
              html += '<a class="an-tp-item" href="' + it.href + QS + '">'
                + '<div class="an-tp-spin">⚡</div>'
                + '<div class="an-tp-meta"><div class="an-tp-title">' + it.label + ' · ' + it.stage + '</div>'
                + '<div class="an-tp-sub">已耗时 ' + it.elapsed + 's' + (it.prompt ? (' · ' + it.prompt) : '') + '</div></div></a>';
            });
            if (!run.length && comfyCnt) {
              html += '<div class="an-tp-item"><div class="an-tp-spin">⚡</div><div class="an-tp-meta">'
                + '<div class="an-tp-title">ComfyUI 后台渲染中</div><div class="an-tp-sub">运行 ' + d.comfy_running + ' / 排队 ' + d.comfy_pending + '</div></div></div>';
            }
          }
          if (done.length) {
            html += '<div class="an-tp-hd" style="margin-top:8px"><span>近 10 分钟完成</span></div>';
            done.forEach(function (it) {
              var icon = it.thumb
                ? '<img class="an-tp-thumb" src="' + tokUrl(it.thumb) + '" loading="lazy">'
                : '<div class="an-tp-spin" style="background:rgba(74,222,128,.14);color:#4ade80">' + (it.status === 'done' ? '✓' : '!') + '</div>';
              html += '<a class="an-tp-item" href="' + it.href + QS + '">' + icon
                + '<div class="an-tp-meta"><div class="an-tp-title">' + (it.status === 'done' ? '✅ ' : '❌ ') + it.label + '（' + fmtAgo(it.ago) + '）</div>'
                + '<div class="an-tp-sub">' + (it.error || it.prompt || ('共 ' + it.count + ' 张')) + '</div></div></a>';
            });
          }
          if (!html) html = '<div class="an-tp-hd"><span>当前没有进行中的任务</span></div>';
          pop.innerHTML = html;

          schedule(activeTotal > 0 ? 2500 : 8000);
        })
        .catch(function () { schedule(10000); });
    }
    function schedule(ms) {
      if (pollTimer) clearTimeout(pollTimer);
      pollTimer = setTimeout(pollTasks, ms);
    }
    document.addEventListener('visibilitychange', function () { if (!document.hidden) pollTasks(); });
    pollTasks();

    // SSE 实时步数推送：有采样步数变化时即时刷新顶部细进度条
    if (typeof EventSource === 'function') {
      try {
        var es = new EventSource('/api/live/stream' + QS);
        es.onmessage = function (ev) {
          try {
            var s = JSON.parse(ev.data || '{}');
            var fillEl = document.getElementById('anTaskFill');
            if (s && s.max_steps > 0 && s.step > 0 && s.step <= s.max_steps) {
              hasLiveStep = true;
              bar.classList.add('active');
              bar.classList.remove('done', 'indet');
              var pct = Math.max(6, Math.min(100, Math.round((s.step / s.max_steps) * 100)));
              if (fillEl) fillEl.style.width = pct + '%';
              bar.title = '采样 ' + s.step + '/' + s.max_steps + ' 步（点击查看）';
            }
          } catch (e) {}
        };
      } catch (e) {}
    }
  }

  function ensureHeader() {
    if (document.querySelector('header, .bar, .g-top')) return;
    var h1 = document.body.querySelector(':scope > h1');
    if (!h1) return;
    var sub = h1.nextElementSibling;
    var box = document.createElement('div');
    box.appendChild(h1);
    if (sub && (sub.classList.contains('sub') || sub.tagName === 'P')) box.appendChild(sub);
    var h = document.createElement('header');
    h.appendChild(box);
    document.body.insertBefore(h, document.body.firstChild);
  }

  function padForBottomBars() {
    var need = 0;
    var list = document.body.querySelectorAll('body *');
    for (var i = 0; i < list.length; i++) {
      var el = list[i];
      if (el.classList.contains('an-draw') || el.classList.contains('an-mask') || el.classList.contains('an-ham')) continue;
      var cs = getComputedStyle(el);
      if (cs.position !== 'fixed') continue;
      var r = el.getBoundingClientRect();
      if (r.height < 20 || r.height > window.innerHeight * 0.6) continue;
      if (r.top < window.innerHeight * 0.5) continue;
      need = Math.max(need, window.innerHeight - r.top + 16);
    }
    document.body.style.paddingBottom = (need ? need : 24) + 'px';
  }
  if (document.body) mount(); else document.addEventListener('DOMContentLoaded', mount);
})();
