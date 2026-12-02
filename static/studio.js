/* Anima Studio 共享工具库 · studio.js
 * 提供：统一 api/withToken、深浅色同步、结果接力 URL 构造、通用全屏 Lightbox。 */
(function () {
  if (window.AnimaStudio) return;

  var TOKEN = new URLSearchParams(location.search).get('k') || localStorage.getItem('anima_token') || '';
  if (TOKEN) try { localStorage.setItem('anima_token', TOKEN); } catch (e) {}

  function withToken(u) {
    if (!u || !TOKEN) return u || '';
    return u + (u.indexOf('?') >= 0 ? '&' : '?') + 'k=' + encodeURIComponent(TOKEN);
  }

  function api(path, opts) {
    opts = opts || {};
    opts.headers = Object.assign({ 'Content-Type': 'application/json' }, TOKEN ? { 'X-Token': TOKEN } : {}, opts.headers || {});
    return fetch(path, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status));
        return j;
      });
    });
  }

  var _toastEl = null, _toastTimer = null;
  function toast(msg) {
    if (!msg) return;
    if (!_toastEl) {
      _toastEl = document.createElement('div');
      _toastEl.className = 'st-toast';
      document.body.appendChild(_toastEl);
    }
    _toastEl.textContent = msg;
    _toastEl.classList.add('on');
    clearTimeout(_toastTimer);
    _toastTimer = setTimeout(function () { _toastEl.classList.remove('on'); }, 2200);
  }

  // 自动在 Studio 顶栏注入「画布密度切换（标准 / 大图 / 紧凑）」按钮
  (function initDensityToggle() {
    var DENS = ['normal', 'large', 'compact'];
    var ICON = { normal: '⊞', large: '▭', compact: '▦' };
    var NAME = { normal: '标准视图', large: '大图沉浸', compact: '紧凑刷图' };
    var cur = 'normal';
    try { cur = localStorage.getItem('anima_grid_density') || 'normal'; } catch (e) {}
    if (DENS.indexOf(cur) < 0) cur = 'normal';
    document.documentElement.setAttribute('data-density', cur);

    function mountBtn() {
      var head = document.querySelector('.st-head');
      if (!head || document.getElementById('btnDensity')) return;
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.id = 'btnDensity';
      btn.className = 'st-icon-btn';
      btn.textContent = ICON[cur];
      btn.title = '切换画布密度（当前：' + NAME[cur] + '）';
      btn.onclick = function () {
        cur = DENS[(DENS.indexOf(cur) + 1) % DENS.length];
        document.documentElement.setAttribute('data-density', cur);
        try { localStorage.setItem('anima_grid_density', cur); } catch (e) {}
        btn.textContent = ICON[cur];
        btn.title = '切换画布密度（当前：' + NAME[cur] + '）';
        toast('已切换：' + NAME[cur]);
      };
      var ref = head.querySelector('#btnRefresh') || head.querySelector('#btnTheme');
      if (ref) head.insertBefore(btn, ref); else head.appendChild(btn);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mountBtn);
    else mountBtn();
  })();

  function initThemeBtn(btn) {
    if (!btn) return;
    function sync() {
      var isLight = document.documentElement.getAttribute('data-theme') === 'light';
      btn.textContent = isLight ? '🌙' : '☀️';
    }
    btn.onclick = function () {
      var next = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
      document.documentElement.setAttribute('data-theme', next);
      try { localStorage.setItem('anima_mode', next); } catch (e) {}
      sync();
    };
    sync();
  }

  // 大图相邻预加载（左右切图零等待）
  var _preloaded = {};
  function preloadAround(items, idx) {
    if (!items || !items.length) return;
    [idx - 1, idx + 1].forEach(function (k) {
      if (k < 0 || k >= items.length) return;
      var it = items[k];
      if (!it) return;
      var src = withToken(it.view ? (it.view + '?w=2000') : (it.url || it.img));
      if (!src || _preloaded[src]) return;
      _preloaded[src] = 1;
      var im = new Image();
      im.decoding = 'async';
      im.src = src;
    });
  }

  // 自动无限滚动加载（距离底部 420px 时无感触发下一页）
  function bindAutoLoad(sentinelEl, onLoadMore) {
    if (!sentinelEl || typeof onLoadMore !== 'function' || typeof IntersectionObserver !== 'function') return;
    var busy = false;
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (ent) {
        if (!ent.isIntersecting || busy) return;
        if (sentinelEl.style.display === 'none') return;
        busy = true;
        Promise.resolve(onLoadMore()).finally(function () {
          setTimeout(function () { busy = false; }, 320);
        });
      });
    }, { rootMargin: '420px 0px' });
    io.observe(sentinelEl);
    return io;
  }

  // 1/3 屏操作台增强：顶部把手、提示词字数/复制/展开阅读、下滑自动收起与一键弹回
  (function initAutoHideDock() {
    function setup() {
      var wrap = document.querySelector('.st-dock-wrap');
      var dock = wrap && wrap.querySelector('.st-dock');
      if (!wrap || !dock || document.querySelector('.st-dock-fab')) return;
      var fab = document.createElement('div');
      fab.className = 'st-dock-fab';
      fab.setAttribute('role', 'button');
      fab.setAttribute('aria-label', '展开创作栏');
      fab.innerHTML = '<i></i><span>创作</span>';
      document.body.appendChild(fab);

      var collapsed = false;
      var anchorY = window.scrollY || 0;
      var lastY = anchorY;
      var ticking = false;

      var btnExpRef = null;
      function setCollapsed(v) {
        if (collapsed === v) return;
        collapsed = v;
        if (v) {
          dock.classList.remove('expanded');
          wrap.classList.remove('is-expanded');
          if (btnExpRef) btnExpRef.textContent = '⤢ 展开';
        }
        wrap.classList.toggle('collapsed', v);
        fab.classList.toggle('on', v);
      }
      fab.onclick = function () {
        setCollapsed(false);
        anchorY = window.scrollY || 0;
      };

      // 注入顶部工具栏：左侧收起按钮 + 右侧字数/复制/展开大框（左右对齐不偏心）
      if (!dock.querySelector('.st-dock-toprow')) {
        var ta = dock.querySelector('textarea.st-input');
        var topRow = document.createElement('div');
        topRow.className = 'st-dock-toprow';

        var btnFold = document.createElement('button');
        btnFold.type = 'button';
        btnFold.className = 'st-dock-tbtn';
        btnFold.textContent = '▾ 收起';
        btnFold.onclick = function () { setCollapsed(true); };

        var tools = document.createElement('div');
        tools.className = 'st-dock-tools';

        if (ta) {
          var charEl = document.createElement('span');
          charEl.className = 'st-dock-char';
          function syncChars() {
            var n = (ta.value || '').trim().length;
            charEl.textContent = n ? (n + ' 字') : '';
          }
          ta.addEventListener('input', syncChars);
          setInterval(function () { if (!document.hidden && !collapsed) syncChars(); }, 900);
          syncChars();

          var btnCopy = document.createElement('button');
          btnCopy.type = 'button';
          btnCopy.className = 'st-dock-tbtn';
          btnCopy.textContent = '复制';
          btnCopy.onclick = function () {
            var v = (ta.value || '').trim();
            if (!v) { toast('提示词为空'); return; }
            if (navigator.clipboard) {
              navigator.clipboard.writeText(v).then(function () { toast('已复制提示词 ✓'); }).catch(function () {});
            }
          };

          var btnExp = document.createElement('button');
          btnExpRef = btnExp;
          btnExp.type = 'button';
          btnExp.className = 'st-dock-tbtn';
          btnExp.textContent = '⤢ 展开';
          btnExp.onclick = function () {
            var on = dock.classList.toggle('expanded');
            wrap.classList.toggle('is-expanded', on);
            btnExp.textContent = on ? '⤡ 还原' : '⤢ 展开';
            if (on) ta.style.height = '';
          };

          tools.appendChild(charEl);
          tools.appendChild(btnCopy);
          tools.appendChild(btnExp);
        }

        topRow.appendChild(btnFold);
        topRow.appendChild(tools);
        dock.insertBefore(topRow, dock.firstChild);
      }

      window.addEventListener('scroll', function () {
        if (ticking) return;
        ticking = true;
        requestAnimationFrame(function () {
          ticking = false;
          var y = window.scrollY || 0;
          var ae = document.activeElement;
          var typing = ae && (ae.tagName === 'TEXTAREA' || ae.tagName === 'INPUT') && wrap.contains(ae);
          if (typing || dock.classList.contains('expanded') || y < 50) {
            setCollapsed(false);
            anchorY = y;
            lastY = y;
            return;
          }
          var goingDown = y > lastY;
          if ((goingDown && anchorY > y) || (!goingDown && anchorY < y)) {
            anchorY = lastY;
          }
          if (goingDown && (y - anchorY) > 85) {
            setCollapsed(true);
            anchorY = y;
          } else if (!goingDown && (anchorY - y) > 48) {
            setCollapsed(false);
            anchorY = y;
          }
          lastY = y;
        });
      }, { passive: true });
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', setup);
    else setup();
  })();

  function buildRelayUrl(targetPath, item) {
    if (!item || !item.job_id) return '';
    var qs = '?job=' + encodeURIComponent(item.job_id)
      + '&idx=' + encodeURIComponent(item.index != null ? item.index : 1);
    if (item.filename) qs += '&fn=' + encodeURIComponent(item.filename);
    if (item.subfolder) qs += '&sub=' + encodeURIComponent(item.subfolder);
    qs += '&type=output';
    if (TOKEN) qs += '&k=' + encodeURIComponent(TOKEN);
    return targetPath + qs;
  }

  // 原生相册级图片手势引擎：两指捏合缩放(1x~4.5x)、双击快放、放大拖拽、左右滑翻页、下拉关闭
  function attachPinchZoom(wrap, img, hooks) {
    hooks = hooks || {};
    var scale = 1, tx = 0, ty = 0;
    var mode = 'none'; // 'pan' | 'pinch' | 'swipe'
    var startX = 0, startY = 0, startTx = 0, startTy = 0;
    var startDist = 1, startScale = 1, startMidX = 0, startMidY = 0;
    var lastTap = 0, moved = false;

    function clamp() {
      if (scale <= 1.01) { scale = 1; tx = 0; ty = 0; return; }
      var r = wrap.getBoundingClientRect();
      var maxX = Math.max(40, (r.width * (scale - 1)) * 0.55);
      var maxY = Math.max(40, (r.height * (scale - 1)) * 0.55);
      tx = Math.max(-maxX, Math.min(maxX, tx));
      ty = Math.max(-maxY, Math.min(maxY, ty));
    }
    function apply(animate) {
      img.style.transition = animate ? 'transform .22s cubic-bezier(.22,1,.36,1)' : 'none';
      img.style.transform = 'translate3d(' + tx.toFixed(1) + 'px,' + ty.toFixed(1) + 'px,0) scale(' + scale.toFixed(3) + ')';
    }
    function reset(animate) { scale = 1; tx = 0; ty = 0; apply(!!animate); }
    function dist(t1, t2) {
      var dx = t1.clientX - t2.clientX, dy = t1.clientY - t2.clientY;
      return Math.sqrt(dx * dx + dy * dy);
    }
    function beginPinch(t1, t2) {
      mode = 'pinch';
      moved = true;
      startDist = Math.max(10, dist(t1, t2));
      startScale = scale;
      startMidX = (t1.clientX + t2.clientX) * 0.5;
      startMidY = (t1.clientY + t2.clientY) * 0.5;
      startTx = tx;
      startTy = ty;
    }

    wrap.style.touchAction = 'none';
    img.style.touchAction = 'none';
    wrap.addEventListener('touchstart', function (e) {
      if (e.target && e.target.tagName === 'VIDEO') return;
      if (e.touches.length === 2) {
        e.preventDefault();
        beginPinch(e.touches[0], e.touches[1]);
      } else if (e.touches.length === 1) {
        moved = false;
        startX = e.touches[0].clientX;
        startY = e.touches[0].clientY;
        startTx = tx; startTy = ty;
        mode = scale > 1.05 ? 'pan' : 'swipe';
      }
    }, { passive: false });

    wrap.addEventListener('touchmove', function (e) {
      if (e.target && e.target.tagName === 'VIDEO') return;
      if (e.touches.length === 2) {
        e.preventDefault();
        if (mode !== 'pinch') { beginPinch(e.touches[0], e.touches[1]); return; }
        moved = true;
        var d = dist(e.touches[0], e.touches[1]);
        var nextScale = Math.max(1, Math.min(4.5, startScale * (d / startDist)));
        var midX = (e.touches[0].clientX + e.touches[1].clientX) * 0.5;
        var midY = (e.touches[0].clientY + e.touches[1].clientY) * 0.5;
        var r = wrap.getBoundingClientRect();
        var cx = r.left + r.width * 0.5;
        var cy = r.top + r.height * 0.5;
        var ratio = nextScale / startScale;
        tx = (midX - cx) - ((startMidX - cx) - startTx) * ratio;
        ty = (midY - cy) - ((startMidY - cy) - startTy) * ratio;
        scale = nextScale;
        clamp(); apply(false);
      } else if (mode === 'pan' && e.touches.length === 1) {
        e.preventDefault();
        moved = true;
        tx = startTx + (e.touches[0].clientX - startX);
        ty = startTy + (e.touches[0].clientY - startY);
        clamp(); apply(false);
      } else if (mode === 'swipe' && e.touches.length === 1) {
        var dx = e.touches[0].clientX - startX;
        var dy = e.touches[0].clientY - startY;
        if (Math.abs(dx) > 10 || Math.abs(dy) > 10) moved = true;
        if (dy > 14 && Math.abs(dy) > Math.abs(dx) * 1.2) {
          e.preventDefault();
          img.style.transition = 'none';
          img.style.transform = 'translate3d(0,' + (dy * 0.65).toFixed(1) + 'px,0) scale(' + Math.max(0.82, 1 - dy / 900).toFixed(3) + ')';
        }
      }
    }, { passive: false });

    wrap.addEventListener('touchend', function (e) {
      if (e.target && e.target.tagName === 'VIDEO') return;
      if (mode === 'pinch') {
        if (e.touches && e.touches.length === 1 && scale > 1.08) {
          mode = 'pan';
          startX = e.touches[0].clientX;
          startY = e.touches[0].clientY;
          startTx = tx; startTy = ty;
          return;
        }
        if (scale < 1.08) reset(true);
        mode = 'none';
        return;
      }
      if (e.changedTouches && e.changedTouches.length === 1 && (!e.touches || e.touches.length === 0)) {
        var t = e.changedTouches[0];
        var dx = t.clientX - startX;
        var dy = t.clientY - startY;
        if (!moved) {
          var now = Date.now();
          if (now - lastTap < 280) {
            lastTap = 0;
            if (scale > 1.2) { reset(true); }
            else {
              var r = wrap.getBoundingClientRect();
              var ox = t.clientX - (r.left + r.width * 0.5);
              var oy = t.clientY - (r.top + r.height * 0.5);
              scale = 2.5;
              tx = -ox * 1.1;
              ty = -oy * 1.1;
              clamp(); apply(true);
            }
            return;
          }
          lastTap = now;
          setTimeout(function () {
            if (lastTap === now && hooks.onTap) hooks.onTap();
          }, 290);
          return;
        }
        if (mode === 'swipe') {
          if (dy > 95 && Math.abs(dy) > Math.abs(dx) * 1.2) {
            reset(false);
            if (hooks.onDismiss) hooks.onDismiss();
          } else if (Math.abs(dx) > 55 && Math.abs(dx) > Math.abs(dy)) {
            reset(false);
            if (hooks.onSwipe) hooks.onSwipe(dx < 0 ? 1 : -1);
          } else {
            reset(true);
          }
        }
      }
      mode = 'none';
    }, { passive: true });

    // 桌面端滚轮缩放支持
    wrap.addEventListener('wheel', function (e) {
      e.preventDefault();
      var delta = e.deltaY < 0 ? 1.18 : 0.85;
      scale = Math.max(1, Math.min(4.5, scale * delta));
      clamp(); apply(false);
    }, { passive: false });

    return { reset: reset };
  }

  function copyText(txt) {
    var s = String(txt || '');
    if (!s) return Promise.resolve(false);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(s).then(function () { return true; }).catch(function () {
        return fallbackCopy(s);
      });
    }
    return Promise.resolve(fallbackCopy(s));
  }
  function fallbackCopy(s) {
    try {
      var ta = document.createElement('textarea');
      ta.value = s;
      ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
      document.body.appendChild(ta);
      ta.focus(); ta.select();
      var ok = document.execCommand('copy');
      ta.remove();
      return !!ok;
    } catch (e) { return false; }
  }

  function escHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  var AI_MODES = [
    { key: 'v6',     label: 'Anima V6',   path: '/anima-v6' },
    { key: 'anime',  label: 'Krea2 动漫', path: '/anime' },
    { key: 'anima',  label: 'Anima 抽卡', path: '/' },
    { key: 'mj',     label: 'MJ 4.5',     path: '/mj' },
    { key: 'k2real', label: '漫转真',     path: '/k2' }
  ];
  var AI_FOCUSES = [
    { key: 'all',      label: '默认三方向' },
    { key: 'pose',     label: '机位与姿势' },
    { key: 'lighting', label: '光影与时间' },
    { key: 'scene',    label: '场景环境' },
    { key: 'outfit',   label: '穿搭造型' },
    { key: 'mood',     label: '情绪氛围' }
  ];
  var MODE_LABEL = {};
  var MODE_PATH = {};
  AI_MODES.forEach(function (m) { MODE_LABEL[m.key] = m.label; MODE_PATH[m.key] = m.path; });

  function inferMode(item, fallbackMode) {
    if (item) {
      var k = String(item.kind || '').toLowerCase();
      var alb = String(item.album || '');
      var lab = String(item.label || '');
      if (k === 'v6' || alb === 'V6' || /miaomiao|29B|V6/i.test(lab)) return 'v6';
      if (alb === 'Krea2 动漫' || lab.indexOf('Krea2 动漫') >= 0) return 'anime';
      if (alb === '漫转真' || alb === '二采' || lab.indexOf('漫转') >= 0) return 'k2real';
      if (k === 'anima' || alb === 'Anima') return 'anima';
      if (k === 'mj' || alb === 'MJ 4.5') return 'mj';
    }
    if (fallbackMode && MODE_PATH[fallbackMode]) return fallbackMode;
    var p = location.pathname;
    if (p === '/anima-v6') return 'v6';
    if (p === '/anime') return 'anime';
    if (p === '/') return 'anima';
    if (p === '/mj') return 'mj';
    if (p === '/k2') return 'k2real';
    return 'anime';
  }

  var RELAY_KEY = 'anima_variant_relay_v1';
  function relayVariantToPage(mode, data) {
    var m = MODE_PATH[mode] ? mode : 'anime';
    var payload = Object.assign({ mode: m, ts: Date.now() }, data || {});
    try {
      sessionStorage.setItem(RELAY_KEY, JSON.stringify(payload));
      if (m === 'anime' && payload.prompt) sessionStorage.setItem('k2_relay_prompt', payload.prompt);
    } catch (e) {}
    var base = MODE_PATH[m] || '/anime';
    var qs = '?relay=1';
    if (m === 'k2real' && payload.source && payload.source.job_id) {
      qs += '&job=' + encodeURIComponent(payload.source.job_id)
        + '&idx=' + encodeURIComponent(payload.source.index != null ? payload.source.index : 1);
      if (payload.source.filename) qs += '&fn=' + encodeURIComponent(payload.source.filename);
      if (payload.source.subfolder) qs += '&sub=' + encodeURIComponent(payload.source.subfolder);
      qs += '&type=output';
    }
    if (TOKEN) qs += '&k=' + encodeURIComponent(TOKEN);
    location.href = base + qs;
  }

  function consumeRelay(expectedMode) {
    if (new URLSearchParams(location.search).get('relay') !== '1') return null;
    try {
      var raw = sessionStorage.getItem(RELAY_KEY);
      if (!raw) return null;
      var obj = JSON.parse(raw);
      if (!obj || (expectedMode && obj.mode && obj.mode !== expectedMode)) return null;
      sessionStorage.removeItem(RELAY_KEY);
      return obj;
    } catch (e) { return null; }
  }

  function generateFromVariant(rec, item) {
    var mode = (rec && rec.mode) || 'anime';
    var src = (rec && rec.source) || {};
    var vid = (rec && rec.id) || '';
    var viid = (item && item.id) || '';
    var ptxt = String((item && item.prompt) || '').trim();
    if (!ptxt) return Promise.reject(new Error('提示词为空'));

    if (mode === 'v6') {
      var proj = src.project || 'miao';
      return api('/api/v6/generate', {
        method: 'POST',
        body: JSON.stringify({
          project: proj,
          level: src.level || 'sfw',
          ratio: src.ratio || (proj === 'art' ? '16:9' : '9:16'),
          count: 1,
          role: src.role || '',
          scene: '',
          extra: ptxt,
          second_pass: proj === 'art',
          variant_id: vid,
          variant_item_id: viid
        })
      });
    }
    if (mode === 'anima') {
      return api('/api/generate', {
        method: 'POST',
        body: JSON.stringify({
          theme: ptxt,
          count: 1,
          rounds: 1,
          rewrite: 'quick',
          random_clothing: false,
          random_scene: false,
          variant_id: vid,
          variant_item_id: viid
        })
      });
    }
    if (mode === 'mj') {
      return api('/api/mj/generate', {
        method: 'POST',
        body: JSON.stringify({
          prompt: ptxt,
          count: 1,
          ratio: '9:16',
          variant_id: vid,
          variant_item_id: viid
        })
      });
    }
    if (mode === 'k2real') {
      var prepReq;
      if (src.image_name) {
        prepReq = Promise.resolve({ image: src.image_name });
      } else if (src.job_id) {
        prepReq = api('/api/k2/prepare', {
          method: 'POST',
          body: JSON.stringify({
            job_id: src.job_id,
            index: src.index != null ? src.index : 1,
            filename: src.filename || '',
            subfolder: src.subfolder || '',
            type: 'output'
          })
        });
      } else {
        return Promise.reject(new Error('漫转真需要原图，请点「去页面调参」上传原图'));
      }
      return prepReq.then(function (j) {
        if (!j || !j.image) throw new Error('准备原图失败');
        return api('/api/k2/real', {
          method: 'POST',
          body: JSON.stringify({
            image: j.image,
            prompt: ptxt,
            mp: 1.5,
            variant_id: vid,
            variant_item_id: viid
          })
        });
      });
    }
    // 默认 anime (Krea2 动漫)
    return api('/api/krea2/anime/start', {
      method: 'POST',
      body: JSON.stringify({
        prompt: ptxt,
        theme: '',
        preset: 'lihua5',
        count: 1,
        quality: 'hd',
        width: 1440,
        height: 1984,
        strength: 1.0,
        style_prefix: false,
        variant_id: vid,
        variant_item_id: viid
      })
    });
  }

  // 简易二级图片预览器（用于在原图 Lightbox 或创意词弹窗里直接点开衍生创意图对比查看）
  var _quickLb = null, _quickItems = [];
  function openQuickPreview(items, startIdx) {
    if (!items || !items.length) return;
    _quickItems = items;
    if (!_quickLb) {
      _quickLb = createLightbox({
        zIndex: 156,
        isSub: true,
        getItems: function () { return _quickItems; }
      });
    }
    _quickLb.open(Math.max(0, Math.min(items.length - 1, startIdx || 0)));
  }

  // 共享 AI 创意变体弹窗（支持原图历史记录即刻查看、切模式、选方向、一键直接生图、查看每条提示词生成的图片）
  var _aiSheetMask = null;
  var _aiPollTimer = null;
  function openAiVariantsSheet(sourceItem, opts) {
    opts = opts || {};
    if (!sourceItem || (!sourceItem.job_id && !sourceItem.image_name)) {
      toast('未找到来源图信息');
      return;
    }
    if (!_aiSheetMask) {
      _aiSheetMask = document.createElement('div');
      _aiSheetMask.className = 'st-sheet-mask';
      _aiSheetMask.style.zIndex = '146';
      _aiSheetMask.innerHTML =
        '<div class="st-sheet">'
        + '<div class="st-sheet-head">'
        + '<b style="font-size:15px;flex:1">✨ AI 看图反推 & 创意变体</b>'
        + '<a class="chip" data-ai-all href="/variants' + (TOKEN ? ('?k=' + encodeURIComponent(TOKEN)) : '') + '" style="text-decoration:none;min-height:32px!important;padding:0 10px!important;font-size:12px!important">词库 ↗</a>'
        + '<button type="button" class="st-icon-btn" data-ai-close>✕</button>'
        + '</div>'
        + '<div class="st-sheet-body" data-ai-body></div>'
        + '</div>';
      document.body.appendChild(_aiSheetMask);
      _aiSheetMask.querySelector('[data-ai-close]').onclick = closeAiSheet;
      _aiSheetMask.addEventListener('click', function (e) { if (e.target === _aiSheetMask) closeAiSheet(); });
    }
    function closeAiSheet() {
      _aiSheetMask.classList.remove('on');
      if (_aiPollTimer) { clearTimeout(_aiPollTimer); _aiPollTimer = null; }
    }

    var curMode = inferMode(sourceItem, opts.aiMode);
    var curFocus = 'all';
    var curInst = '';
    var busy = false;
    var cachedRecords = [];
    var body = _aiSheetMask.querySelector('[data-ai-body]');
    _aiSheetMask.classList.add('on');

    function fetchSaved(autoGenerateIfEmpty) {
      var q = '/api/variants/by-source?'
        + (sourceItem.job_id
            ? ('job_id=' + encodeURIComponent(sourceItem.job_id) + '&index=' + encodeURIComponent(sourceItem.index != null ? sourceItem.index : 1))
            : ('image_name=' + encodeURIComponent(sourceItem.image_name || '')));
      return api(q).then(function (d) {
        cachedRecords = (d && d.records) || [];
        if (typeof opts.onUpdated === 'function') opts.onUpdated(d);
        render();
        schedulePollIfPending();
        if (autoGenerateIfEmpty && cachedRecords.length === 0) {
          runGenerate();
        }
      }).catch(function (e) {
        body.innerHTML = '<p class="hint" style="color:var(--bad)">读取创意词失败：' + escHtml(e.message) + '</p>';
      });
    }

    function schedulePollIfPending() {
      if (_aiPollTimer) { clearTimeout(_aiPollTimer); _aiPollTimer = null; }
      if (!_aiSheetMask.classList.contains('on')) return;
      var hasPend = cachedRecords.some(function (r) { return (r.pending_count || 0) > 0; });
      if (hasPend) {
        _aiPollTimer = setTimeout(function () { fetchSaved(false); }, 3500);
      }
    }

    function runGenerate() {
      if (busy) return;
      busy = true;
      render();
      api('/api/ai/vision-prompt', {
        method: 'POST',
        body: JSON.stringify({
          job_id: sourceItem.job_id || '',
          index: sourceItem.index != null ? sourceItem.index : 1,
          image_name: sourceItem.image_name || '',
          mode: curMode,
          focus: curFocus,
          instruction: curInst
        })
      }).then(function (r) {
        busy = false;
        if (r && r.refused) {
          toast(r.message || '内容超出 SFW 边界');
          render(r.message || '内容超出 SFW 边界');
          return;
        }
        toast('已生成并保存创意提示词 ✓');
        fetchSaved(false);
      }).catch(function (e) {
        busy = false;
        render('反推失败：' + e.message);
      });
    }

    function render(errMsg) {
      var modeChips = AI_MODES.map(function (m) {
        return '<button type="button" class="chip' + (m.key === curMode ? ' on' : '') + '" data-am="' + m.key + '">' + m.label + '</button>';
      }).join('');
      var focusChips = AI_FOCUSES.map(function (f) {
        return '<button type="button" class="chip' + (f.key === curFocus ? ' on' : '') + '" data-af="' + f.key + '">' + f.label + '</button>';
      }).join('');

      var html = '<div class="st-ai-ctrl">'
        + '<div class="st-ai-ctrl-row">' + modeChips + '</div>'
        + '<div class="st-ai-ctrl-row">' + focusChips + '</div>'
        + '<div class="st-ai-input-row">'
        + '<input type="text" data-ai-inst placeholder="可选补充要求（如：换成下雨夜景、更近的半身）…" value="' + escHtml(curInst) + '">'
        + '<button type="button" class="st-ai-gen-btn" data-ai-go ' + (busy ? 'disabled' : '') + '>'
        + (busy ? '生成中…' : (cachedRecords.length ? '✨ 新抽一组' : '✨ 生成变体'))
        + '</button></div></div>';

      if (errMsg) {
        html += '<p class="hint" style="color:var(--bad);margin:6px 2px">' + escHtml(errMsg) + '</p>';
      }
      if (busy) {
        html += '<p class="hint" style="margin:8px 2px">✨ 多模态 AI 正在按「' + escHtml(MODE_LABEL[curMode] || curMode) + '」规则看图写词并生成 3 条定向变体（约 6–12 秒）…</p>';
      }

      var shown = cachedRecords.filter(function (r) { return r.mode === curMode; });
      var otherCnt = cachedRecords.length - shown.length;
      if (!shown.length && cachedRecords.length && !busy) {
        html += '<p class="hint" style="margin:8px 2px">当前模式（' + escHtml(MODE_LABEL[curMode]) + '）暂无保存记录，点上方「✨ 新抽一组」生成；下方先展示其他模式已保存的 ' + otherCnt + ' 组：</p>';
        shown = cachedRecords;
      } else if (!shown.length && !busy) {
        html += '<p class="hint" style="margin:12px 2px">暂无创意提示词，点上方按钮即可生成并自动保存。</p>';
      }

      shown.forEach(function (rec, rIdx) {
        var mLabel = MODE_LABEL[rec.mode] || rec.mode;
        html += '<div class="st-var-rec-hd">'
          + '<span><b>' + escHtml(mLabel) + '</b> · ' + escHtml(rec.time || '') + (rec.model ? (' · ' + escHtml(rec.model)) : '')
          + (rec.instruction ? (' · 要求：' + escHtml(rec.instruction)) : '') + '</span>'
          + '<button type="button" class="chip" data-del-rec="' + escHtml(rec.id) + '" style="min-height:26px!important;padding:0 9px!important;font-size:11px!important">删此组</button>'
          + '</div>';
        (rec.items || []).forEach(function (it, iIdx) {
          var isSamePage = (MODE_PATH[rec.mode] === location.pathname) && typeof opts.onFillVariant === 'function';
          var relayBtnTxt = isSamePage ? '📝 填入当前页' : ('📝 去 ' + mLabel);
          var imgs = it.images || [];
          var pend = Number(it.pending_count || 0);
          var imgStrip = '';
          if (imgs.length || pend > 0) {
            imgStrip = '<div class="st-var-imgs">';
            for (var p = 0; p < pend; p++) {
              imgStrip += '<div class="st-var-img-pending"><div class="st-spin" style="width:18px;height:18px;border-width:2px"></div><span>生成中</span></div>';
            }
            imgs.forEach(function (im, imIdx) {
              imgStrip += '<div class="st-var-img-item" data-pv-r="' + rIdx + '" data-pv-i="' + iIdx + '" data-pv-k="' + imIdx + '">'
                + '<img src="' + withToken(im.thumb) + '" loading="lazy" alt=""></div>';
            });
            imgStrip += '</div>';
          }
          html += '<div class="st-var-card">'
            + '<div class="st-var-head"><span class="st-var-tag">'
            + (it.kind === 'reverse' ? '🎯 ' : '🎨 ') + escHtml(it.direction || '创意变体')
            + '</span>'
            + (imgs.length ? ('<span style="font-size:11px;color:var(--muted)">已出 ' + imgs.length + ' 张</span>') : '')
            + '</div>'
            + (it.summary ? ('<div class="st-var-sum">' + escHtml(it.summary) + '</div>') : '')
            + '<div class="st-var-prompt">' + escHtml(it.prompt || '') + '</div>'
            + '<div class="st-row">'
            + '<button type="button" class="chip on" data-run-r="' + rIdx + '" data-run-i="' + iIdx + '">⚡ 立即生图</button>'
            + '<button type="button" class="chip" data-fill-r="' + rIdx + '" data-fill-i="' + iIdx + '">' + escHtml(relayBtnTxt) + '</button>'
            + '<button type="button" class="chip" data-cp-r="' + rIdx + '" data-cp-i="' + iIdx + '">复制</button>'
            + '</div>'
            + imgStrip
            + '</div>';
        });
      });

      body.innerHTML = html;

      body.querySelectorAll('[data-am]').forEach(function (b) {
        b.onclick = function () { curMode = b.dataset.am; render(); };
      });
      body.querySelectorAll('[data-af]').forEach(function (b) {
        b.onclick = function () { curFocus = b.dataset.af; render(); };
      });
      var inp = body.querySelector('[data-ai-inst]');
      if (inp) inp.oninput = function () { curInst = inp.value; };
      var goBtn = body.querySelector('[data-ai-go]');
      if (goBtn) goBtn.onclick = runGenerate;

      body.querySelectorAll('[data-del-rec]').forEach(function (b) {
        b.onclick = function () {
          var rid = b.dataset.delRec;
          if (!confirm('删除这组创意提示词？（已生成的图片保留在画廊中）')) return;
          api('/api/variants/' + encodeURIComponent(rid), { method: 'DELETE' })
            .then(function () { toast('已删除'); fetchSaved(false); })
            .catch(function (e) { toast('删除失败：' + e.message); });
        };
      });

      body.querySelectorAll('[data-run-r]').forEach(function (b) {
        b.onclick = function () {
          var rec = shown[Number(b.dataset.runR)];
          var it = rec && rec.items && rec.items[Number(b.dataset.runI)];
          if (!rec || !it) return;
          b.disabled = true;
          b.textContent = '提交中…';
          generateFromVariant(rec, it).then(function () {
            toast('已提交 ' + (MODE_LABEL[rec.mode] || rec.mode) + ' 生图，完成后自动显示在此词下方 ✓');
            fetchSaved(false);
          }).catch(function (e) {
            b.disabled = false;
            b.textContent = '⚡ 立即生图';
            toast('提交失败：' + e.message);
          });
        };
      });

      body.querySelectorAll('[data-fill-r]').forEach(function (b) {
        b.onclick = function () {
          var rec = shown[Number(b.dataset.fillR)];
          var it = rec && rec.items && rec.items[Number(b.dataset.fillI)];
          if (!rec || !it) return;
          var info = {
            mode: rec.mode,
            prompt: it.prompt || '',
            direction: it.direction || '',
            variant_id: rec.id,
            item_id: it.id,
            source: rec.source || sourceItem
          };
          if (MODE_PATH[rec.mode] === location.pathname && typeof opts.onFillVariant === 'function') {
            closeAiSheet();
            if (typeof opts.onCloseLightbox === 'function') opts.onCloseLightbox();
            opts.onFillVariant(info);
            toast('已填入创意词，点「生成」即可关联原图 ✓');
          } else {
            relayVariantToPage(rec.mode, info);
          }
        };
      });

      body.querySelectorAll('[data-cp-r]').forEach(function (b) {
        b.onclick = function () {
          var rec = shown[Number(b.dataset.cpR)];
          var it = rec && rec.items && rec.items[Number(b.dataset.cpI)];
          if (!it) return;
          copyText(it.prompt || '').then(function (ok) {
            if (ok) { b.textContent = '已复制 ✓'; toast('已复制提示词 ✓'); }
          });
        };
      });

      body.querySelectorAll('[data-pv-r]').forEach(function (elImg) {
        elImg.onclick = function () {
          var rec = shown[Number(elImg.dataset.pvR)];
          var it = rec && rec.items && rec.items[Number(elImg.dataset.pvI)];
          var kIdx = Number(elImg.dataset.pvK) || 0;
          if (it && it.images && it.images.length) {
            openQuickPreview(it.images, kIdx);
          }
        };
      });
    }

    body.innerHTML = '<p class="hint">正在检查这张图的创意提示词记录…</p>';
    fetchSaved(true);
    return { close: closeAiSheet };
  }

  function isVideoItem(it) {
    if (!it) return false;
    if (it.is_video || it.kind === 'video') return true;
    var fn = String(it.filename || '');
    var vu = String(it.view || it.url || it.img || '');
    return /\.(mp4|webm|mov|mkv|m4v)(\?|$)/i.test(fn) || /\.(mp4|webm|mov|mkv|m4v)(\?|$)/i.test(vu) || /\/video\/\d+/i.test(vu);
  }

  function createLightbox(opts) {
    opts = opts || {};
    var el = document.createElement('div');
    el.className = 'st-lb';
    if (opts.zIndex) el.style.zIndex = String(opts.zIndex);
    el.innerHTML =
      '<div class="st-lb-top"><span data-lb-pos>1 / 1</span><span data-lb-time style="color:#959db0"></span>' +
      '<button type="button" class="st-icon-btn" data-lb-close style="background:rgba(255,255,255,.12);color:#fff;border-color:rgba(255,255,255,.18)">✕</button></div>' +
      '<div class="st-lb-img-wrap"><img data-lb-img alt=""><video data-lb-video controls playsinline webkit-playsinline preload="auto" style="display:none"></video></div>' +
      '<div class="st-lb-prompt" data-lb-prompt></div>' +
      '<div class="st-lb-derived" data-lb-derived></div>' +
      '<div class="st-lb-bar">' +
      '<button type="button" data-lb-prev>‹</button>' +
      (opts.onReuse ? '<button type="button" data-lb-reuse>填入复用</button>' : '') +
      '<button type="button" data-lb-copy>复制词</button>' +
      '<button type="button" class="lb-relay" data-lb-ai>✨ AI 反推变体</button>' +
      '<button type="button" class="lb-relay" data-lb-k2>K2 漫转真</button>' +
      '<button type="button" class="lb-relay" data-lb-moss>MOSS 漫转真</button>' +
      '<button type="button" class="lb-relay" data-lb-q21>Qwen2.1 编辑</button>' +
      '<button type="button" class="lb-relay" data-lb-cs>送去角色图</button>' +
      '<button type="button" class="lb-relay" data-lb-h3>送去做视频</button>' +
      '<button type="button" class="lb-relay" data-lb-up>送去放大</button>' +
      '<button type="button" class="lb-primary" data-lb-save>保存原图</button>' +
      '<button type="button" data-lb-next>›</button>' +
      '</div>';
    document.body.appendChild(el);

    var cur = -1;
    var derivedReqSeq = 0;
    var pushedHistory = false;
    var imgEl = el.querySelector('[data-lb-img]');
    var vidEl = el.querySelector('[data-lb-video]');
    var imgWrap = el.querySelector('.st-lb-img-wrap');
    var derivedBar = el.querySelector('[data-lb-derived]');
    var aiBtn = el.querySelector('[data-lb-ai]');
    var saveBtn = el.querySelector('[data-lb-save]');
    var upBtn = el.querySelector('[data-lb-up]');
    var zoomer = attachPinchZoom(imgWrap, imgEl, {
      onSwipe: function (dir) { open(cur + dir); },
      onDismiss: function () { close(false); },
      onTap: function () {
        var it = getItems()[cur];
        if (!isVideoItem(it)) el.classList.toggle('pure');
      }
    });
    function stopVideo() {
      if (!vidEl) return;
      try { vidEl.pause(); } catch (e) {}
      vidEl.removeAttribute('src');
      vidEl.removeAttribute('poster');
      try { vidEl.load(); } catch (e) {}
      vidEl.style.display = 'none';
    }
    function getItems() { return (typeof opts.getItems === 'function' ? opts.getItems() : []) || []; }

    function renderDerivedStrip(d) {
      var imgs = (d && d.derived_images) || [];
      var pCnt = Number((d && d.prompt_count) || 0);
      var pend = Number((d && d.pending_count) || 0);
      if (pCnt > 0 || imgs.length > 0) {
        aiBtn.textContent = imgs.length ? ('✨ 创意(' + pCnt + '词·' + imgs.length + '图)') : ('✨ 创意词(' + pCnt + ')');
      } else {
        aiBtn.textContent = '✨ AI 反推变体';
      }
      if (!imgs.length && !pend) {
        derivedBar.classList.remove('on');
        derivedBar.innerHTML = '';
        return;
      }
      var html = '<button type="button" class="st-lb-derived-hd" data-open-ai>'
        + '✨ 衍生创意图 ' + imgs.length + (pend ? (' (+' + pend + '生成中)') : '') + '</button>';
      imgs.slice(0, 12).forEach(function (im, i) {
        html += '<div class="st-lb-derived-thumb" data-d-idx="' + i + '" title="点开查看创意图">'
          + '<img src="' + withToken(im.thumb) + '" loading="lazy" alt=""></div>';
      });
      derivedBar.innerHTML = html;
      derivedBar.classList.add('on');
      var hdBtn = derivedBar.querySelector('[data-open-ai]');
      if (hdBtn) hdBtn.onclick = function () { aiBtn.click(); };
      derivedBar.querySelectorAll('[data-d-idx]').forEach(function (th) {
        th.onclick = function () {
          openQuickPreview(imgs, Number(th.dataset.dIdx) || 0);
        };
      });
    }

    function loadDerivedFor(it) {
      derivedBar.classList.remove('on');
      derivedBar.innerHTML = '';
      aiBtn.textContent = '✨ AI 反推变体';
      if (!it || !it.job_id) return;
      var seq = ++derivedReqSeq;
      var q = '/api/variants/by-source?job_id=' + encodeURIComponent(it.job_id)
        + '&index=' + encodeURIComponent(it.index != null ? it.index : 1);
      api(q).then(function (d) {
        if (seq !== derivedReqSeq || !el.classList.contains('on')) return;
        renderDerivedStrip(d);
      }).catch(function () {});
    }

    function open(idx) {
      var items = getItems();
      if (idx < 0 || idx >= items.length) return;
      var wasOpen = el.classList.contains('on');
      cur = idx;
      var it = items[idx];
      var isVid = isVideoItem(it);
      zoomer.reset(false);
      stopVideo();
      if (isVid) {
        imgEl.style.display = 'none';
        imgEl.removeAttribute('src');
        imgWrap.style.touchAction = 'auto';
        vidEl.style.display = 'block';
        if (it.thumb) vidEl.poster = withToken(it.thumb);
        vidEl.src = withToken(it.view || it.url || it.img);
        vidEl.muted = false;
        vidEl.volume = 1;
        var pp = vidEl.play();
        if (pp && pp.catch) pp.catch(function () {});
      } else {
        imgWrap.style.touchAction = 'none';
        imgEl.style.display = 'block';
        imgEl.src = withToken(it.view ? (it.view + (it.view.indexOf('?') >= 0 ? '&' : '?') + 'w=2000') : (it.url || it.img));
        preloadAround(items, idx);
      }
      el.querySelector('[data-lb-pos]').textContent = (idx + 1) + ' / ' + items.length;
      el.querySelector('[data-lb-time]').textContent = (it.label ? (it.label + ' · ') : '') + (it.time || '');
      el.querySelector('[data-lb-prompt]').textContent = it.prompt || '';
      var canRelay = !!it.job_id;
      aiBtn.style.display = (!isVid && canRelay) ? '' : 'none';
      el.querySelector('[data-lb-k2]').style.display = (!isVid && canRelay) ? '' : 'none';
      el.querySelector('[data-lb-moss]').style.display = (!isVid && canRelay) ? '' : 'none';
      el.querySelector('[data-lb-q21]').style.display = (!isVid && canRelay) ? '' : 'none';
      el.querySelector('[data-lb-cs]').style.display = (!isVid && canRelay) ? '' : 'none';
      el.querySelector('[data-lb-h3]').style.display = (!isVid && canRelay) ? '' : 'none';
      upBtn.style.display = (isVid ? !!it.filename : canRelay) ? '' : 'none';
      upBtn.textContent = isVid ? '送去视频放大' : '送去放大';
      saveBtn.textContent = isVid ? '保存视频' : '保存原图';
      el.classList.remove('pure');
      var prEl = el.querySelector('[data-lb-prompt]');
      if (prEl) prEl.classList.remove('expanded');
      el.classList.add('on');
      if (!opts.isSub && !isVid) loadDerivedFor(it);
      else { derivedBar.classList.remove('on'); derivedBar.innerHTML = ''; }
      if (!wasOpen && !opts.isSub) {
        try {
          history.pushState({ __stLb: 1 }, '');
          pushedHistory = true;
        } catch (e) {}
      }
    }
    function close(fromPop) {
      if (!el.classList.contains('on')) return;
      stopVideo();
      zoomer.reset(false);
      el.classList.remove('on');
      el.classList.remove('pure');
      if (!fromPop && pushedHistory) {
        pushedHistory = false;
        try { history.back(); } catch (e) {}
      } else {
        pushedHistory = false;
      }
    }
    window.addEventListener('popstate', function () {
      if (_aiSheetMask && _aiSheetMask.classList.contains('on')) { _aiSheetMask.classList.remove('on'); return; }
      if (el.classList.contains('on')) { close(true); }
    });

    el.querySelector('[data-lb-prompt]').onclick = function () { this.classList.toggle('expanded'); };
    el.querySelector('[data-lb-close]').onclick = function () { close(false); };
    el.querySelector('[data-lb-prev]').onclick = function () { open(cur - 1); };
    el.querySelector('[data-lb-next]').onclick = function () { open(cur + 1); };
    el.querySelector('[data-lb-save]').onclick = function () {
      var it = getItems()[cur];
      saveMedia(it);
    };
    el.querySelector('[data-lb-copy]').onclick = function () {
      var it = getItems()[cur];
      var txt = (it && (it.prompt || it.label)) || '';
      if (txt) {
        copyText(txt).then(function (ok) {
          if (ok) {
            toast('已复制提示词 ✓');
            if (opts.onNotify) opts.onNotify('已复制提示词');
          }
        });
      }
    };
    var reuseBtn = el.querySelector('[data-lb-reuse]');
    if (reuseBtn && opts.onReuse) {
      reuseBtn.onclick = function () {
        var it = getItems()[cur];
        if (it) opts.onReuse(it.prompt || it.label || '', it);
        close();
      };
    }
    aiBtn.onclick = function () {
      var it = getItems()[cur];
      if (!it || !it.job_id) return;
      openAiVariantsSheet(it, {
        aiMode: opts.aiMode,
        onFillVariant: opts.onFillVariant,
        onCloseLightbox: function () { close(false); },
        onUpdated: function (d) { if (!opts.isSub) renderDerivedStrip(d); }
      });
    };
    el.querySelector('[data-lb-k2]').onclick = function () {
      var it = getItems()[cur];
      var u = buildRelayUrl('/k2', it);
      if (u) location.href = u;
    };
    el.querySelector('[data-lb-moss]').onclick = function () {
      var it = getItems()[cur];
      var u = buildRelayUrl('/moss-final', it);
      if (u) location.href = u + '&mode=anime2real';
    };
    el.querySelector('[data-lb-q21]').onclick = function () {
      var it = getItems()[cur];
      var u = buildRelayUrl('/qwen21', it);
      if (u) location.href = u;
    };
    el.querySelector('[data-lb-cs]').onclick = function () {
      var it = getItems()[cur];
      var u = buildRelayUrl('/charsheet', it);
      if (u) location.href = u;
    };
    el.querySelector('[data-lb-h3]').onclick = function () {
      var it = getItems()[cur];
      var u = buildRelayUrl('/h3', it);
      if (u) location.href = u;
    };
    el.querySelector('[data-lb-up]').onclick = function () {
      var it = getItems()[cur];
      if (!it) return;
      if (isVideoItem(it)) {
        if (it.filename) {
          location.href = '/video?pick=' + encodeURIComponent(it.filename) + (TOKEN ? ('&k=' + encodeURIComponent(TOKEN)) : '');
        }
        return;
      }
      var u = buildRelayUrl('/upscale', it);
      if (u) location.href = u;
    };

    document.addEventListener('keydown', function (e) {
      if (!el.classList.contains('on')) return;
      if (e.key === 'Escape') close(false);
      else if (e.key === 'ArrowLeft') open(cur - 1);
      else if (e.key === 'ArrowRight') open(cur + 1);
    });
    return { open: open, close: close, el: el };
  }

  // 通用多模态识图反推 & 风格迁移磨砂弹窗（支持上传图片 file 或已有 input 文件名 image_name）
  var _visMask = null;
  function openVisionModal(opts) {
    opts = opts || {};
    if (!_visMask) {
      _visMask = document.createElement('div');
      _visMask.className = 'st-sheet-mask';
      _visMask.style.zIndex = '148';
      _visMask.innerHTML =
        '<div class="st-sheet">'
        + '<div class="st-sheet-head"><b style="font-size:15px;flex:1" data-vt>✨ AI 识图反推 & 风格迁移</b>'
        + '<button type="button" class="st-icon-btn" data-vc>✕</button></div>'
        + '<div class="st-sheet-body" data-vb></div></div>';
      document.body.appendChild(_visMask);
      _visMask.querySelector('[data-vc]').onclick = function () { _visMask.classList.remove('on'); };
      _visMask.addEventListener('click', function (e) { if (e.target === _visMask) _visMask.classList.remove('on'); });
    }
    _visMask.querySelector('[data-vt]').textContent = opts.title || '✨ AI 识图反推 & 风格迁移';
    var body = _visMask.querySelector('[data-vb]');
    body.innerHTML = '<p class="hint">✨ 多模态 AI 正在分析参考图并生成原图反推 + 3 条风格迁移变体（约 6–12 秒）…</p>';
    _visMask.classList.add('on');

    var req;
    if (opts.file) {
      var fd = new FormData();
      fd.append('file', opts.file);
      fd.append('mode', opts.mode || 'mj');
      if (opts.instruction) fd.append('instruction', opts.instruction);
      req = fetch(withToken('/api/ai/upload-vision'), {
        method: 'POST',
        headers: TOKEN ? { 'X-Token': TOKEN } : {},
        body: fd
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status));
          return j;
        });
      });
    } else {
      req = api('/api/ai/vision-prompt', {
        method: 'POST',
        body: JSON.stringify({
          mode: opts.mode || 'k2real',
          image_name: opts.image_name || '',
          job_id: opts.job_id || '',
          index: opts.index != null ? opts.index : 1,
          instruction: opts.instruction || ''
        })
      });
    }

    req.then(function (r) {
      if (r.refused) { body.innerHTML = '<p class="hint">' + escHtml(r.message || '内容超出 SFW 边界') + '</p>'; return; }
      var rec = r.record || null;
      var cards = [];
      if (rec && rec.items && rec.items.length) {
        cards = rec.items.map(function (it) {
          return {
            tag: (it.kind === 'reverse' ? '🎯 ' : '🎨 ') + (it.direction || '创意变体'),
            summary: it.summary || '',
            text: it.prompt || '',
            variant_id: rec.id,
            item_id: it.id
          };
        });
      } else {
        if (r.prompt) cards.push({ tag: '🎯 原图精准反推（' + (r.model || 'AI') + '）', summary: r.summary || '', text: r.prompt });
        (r.variations_detail || r.variations || []).forEach(function (v, idx) {
          if (v && typeof v === 'object') {
            cards.push({ tag: '🎨 ' + (v.direction || ('创意变体 #' + (idx + 1))), summary: v.summary || '', text: v.prompt || '' });
          } else {
            cards.push({ tag: '🎨 创意变体 #' + (idx + 1), summary: '', text: String(v || '') });
          }
        });
      }
      if (!cards.length) { body.innerHTML = '<p class="hint">未提取到可用提示词</p>'; return; }
      body.innerHTML = cards.map(function (c, i) {
        return '<div class="st-var-card">'
          + '<div class="st-var-head"><span class="st-var-tag">' + escHtml(c.tag) + '</span></div>'
          + (c.summary ? ('<div class="st-var-sum">' + escHtml(c.summary) + '</div>') : '')
          + '<div class="st-var-prompt">' + escHtml(c.text) + '</div>'
          + '<div class="st-row"><button type="button" class="chip on" data-va="' + i + '">填入使用</button>'
          + '<button type="button" class="chip" data-vcp="' + i + '">复制</button></div></div>';
      }).join('');
      body.querySelectorAll('[data-va]').forEach(function (b) {
        b.onclick = function () {
          var card = cards[Number(b.dataset.va)];
          _visMask.classList.remove('on');
          if (typeof opts.onApply === 'function') opts.onApply(card.text, card);
          toast('已填入并保存至创意词库 ✓');
        };
      });
      body.querySelectorAll('[data-vcp]').forEach(function (b) {
        b.onclick = function () {
          var txt = cards[Number(b.dataset.vcp)].text;
          copyText(txt).then(function (ok) { if (ok) b.textContent = '已复制 ✓'; });
        };
      });
    }).catch(function (e) {
      body.innerHTML = '<p class="hint" style="color:var(--bad)">识图失败：' + escHtml(e.message) + '</p>';
    });
  }

  function bindInspireBar(pillEl, barEl, mode, onPick) {
    if (!pillEl || !barEl) return;
    pillEl.onclick = function () {
      if (barEl.style.display !== 'none' && barEl.children.length) {
        barEl.style.display = 'none';
        return;
      }
      barEl.style.display = 'flex';
      barEl.innerHTML = '<span style="font-size:12px;color:var(--muted);padding:4px 8px">✨ AI 构思灵感中…</span>';
      api('/api/ai/inspire?mode=' + encodeURIComponent(mode || 'anime')).then(function (r) {
        var ideas = (r && r.ideas) || [];
        barEl.innerHTML = ideas.map(function (t) {
          return '<button type="button" class="st-pill" data-ins="' + String(t).replace(/"/g, '&quot;') + '">💡 ' + t + '</button>';
        }).join('') + '<button type="button" class="st-pill" data-ins-ref="1">↻ 换一批</button>';
        barEl.querySelectorAll('[data-ins]').forEach(function (b) {
          b.onclick = function () {
            if (typeof onPick === 'function') onPick(b.dataset.ins);
            barEl.style.display = 'none';
            toast('已填入灵感 ✓');
          };
        });
        var ref = barEl.querySelector('[data-ins-ref]');
        if (ref) ref.onclick = function () { barEl.innerHTML = ''; pillEl.click(); };
      }).catch(function (e) {
        barEl.innerHTML = '<span style="font-size:12px;color:var(--bad);padding:4px 8px">灵感加载失败：' + e.message + '</span>';
      });
    };
  }

  function saveMedia(it) {
    if (!it) return;
    var fn = String(it.filename || it.img || it.url || '').toLowerCase();
    var isVid = !!(it.is_video || /\.(mp4|webm|mov|mkv|m4v)(\?|$)/.test(fn) || String(it.img || '').indexOf('/video/') >= 0);
    var rawUrl = '';
    if (isVid) {
      rawUrl = it.dl || it.img || '';
      if (!rawUrl && it.job_id) {
        rawUrl = '/api/job/' + encodeURIComponent(it.job_id) + '/video/' + encodeURIComponent(it.index != null ? it.index : 1) + '?filename=1';
      } else if (rawUrl && rawUrl.indexOf('filename=1') < 0 && rawUrl.indexOf('dl=1') < 0) {
        rawUrl += (rawUrl.indexOf('?') >= 0 ? '&' : '?') + 'filename=1';
      }
    } else {
      rawUrl = it.img || it.full || it.url || '';
      if (rawUrl && rawUrl.indexOf('/view/') >= 0) {
        rawUrl = rawUrl.replace('/view/', '/img/');
      }
      if (rawUrl && rawUrl.indexOf('dl=1') < 0) {
        rawUrl += (rawUrl.indexOf('?') >= 0 ? '&' : '?') + 'dl=1';
      }
    }
    if (!rawUrl) return;
    var full = withToken(rawUrl);
    var fname = it.filename || ('anima_' + (it.job_id || Date.now()) + '_' + (it.index != null ? it.index : 1) + (isVid ? '.mp4' : '.png'));
    var ua = navigator.userAgent || '';
    var isApp = ua.indexOf('AnimaApp') >= 0;
    if (isApp) {
      // 安卓 APK WebView：必须用 <a>.click() 走 shouldOverrideUrlLoading 存进相册，不能用 blob download 或裸 location.href
      var a0 = document.createElement('a');
      a0.href = full;
      a0.setAttribute('data-fname', fname);
      a0.rel = 'noopener';
      document.body.appendChild(a0);
      a0.click();
      setTimeout(function () { a0.remove(); }, 2000);
      toast(isVid ? '正在保存视频到相册…' : '正在保存到相册…');
      return;
    }
    fetch(full, { credentials: 'omit' })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.blob();
      })
      .then(function (blob) {
        var a = document.createElement('a');
        var obj = URL.createObjectURL(blob);
        a.href = obj;
        a.download = fname;
        document.body.appendChild(a);
        a.click();
        setTimeout(function () { URL.revokeObjectURL(obj); a.remove(); }, 4000);
        toast('已保存 ' + fname);
      })
      .catch(function () {
        window.open(full, '_blank');
        toast('已打开原图，长按可保存');
      });
  }

  window.AnimaStudio = {
    token: TOKEN,
    withToken: withToken,
    api: api,
    toast: toast,
    copyText: copyText,
    escHtml: escHtml,
    saveMedia: saveMedia,
    AI_MODES: AI_MODES,
    AI_FOCUSES: AI_FOCUSES,
    MODE_LABEL: MODE_LABEL,
    MODE_PATH: MODE_PATH,
    inferMode: inferMode,
    relayVariantToPage: relayVariantToPage,
    consumeRelay: consumeRelay,
    generateFromVariant: generateFromVariant,
    openQuickPreview: openQuickPreview,
    openAiVariantsSheet: openAiVariantsSheet,
    preloadAround: preloadAround,
    bindAutoLoad: bindAutoLoad,
    openVisionModal: openVisionModal,
    bindInspireBar: bindInspireBar,
    attachPinchZoom: attachPinchZoom,
    initThemeBtn: initThemeBtn,
    buildRelayUrl: buildRelayUrl,
    createLightbox: createLightbox
  };
})();
