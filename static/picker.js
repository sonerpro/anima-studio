/* 库选择器（LoRA / 底模 / 画风 共用一个底部弹层）
 * 用法：
 *   LibraryPicker.open({ title:'选 LoRA', kind:'loras', onPick: item => {...} })
 * 数据来自 /api/krea2/library（带 thumb）；没有图的显示占位块。
 */
(function () {
  var CSS = ''
    + '.lp-mask{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:120;opacity:0;pointer-events:none;transition:.18s}'
    + '.lp-mask.on{opacity:1;pointer-events:auto}'
    + '.lp-sheet{position:fixed;left:0;right:0;bottom:0;z-index:121;max-height:82vh;display:flex;flex-direction:column;'
    + 'background:var(--card);border-top:1px solid var(--line);border-radius:22px 22px 0 0;'
    + 'box-shadow:0 -18px 50px rgba(0,0,0,.45);transform:translateY(102%);transition:transform .24s cubic-bezier(.32,.72,.24,1)}'
    + '.lp-sheet.on{transform:none}'
    + '.lp-head{display:flex;align-items:center;gap:10px;padding:14px 16px 10px}'
    + '.lp-head b{font-size:var(--fs-lg);font-weight:650}'
    + '.lp-head span{font-size:var(--fs-xs);color:var(--muted)}'
    + '.lp-x{margin-left:auto;width:36px;height:36px;border-radius:50%;border:1px solid var(--line);'
    + 'background:var(--card2);color:var(--text);font-size:var(--fs-lg);cursor:pointer}'
    + '.lp-search{margin:0 16px 8px}'
    + '.lp-search input{width:100%;height:44px;border-radius:12px;border:1px solid var(--line);'
    + 'background:var(--card2);color:var(--text);padding:0 14px;font-size:var(--fs-md);font-family:inherit}'
    + '.lp-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;padding:6px 16px 20px;overflow-y:auto}'
    + '.lp-card{border:1px solid var(--line);border-radius:12px;overflow:hidden;background:var(--card2);cursor:pointer;position:relative}'
    + '.lp-card.on{border-color:var(--accent);box-shadow:0 0 0 2px rgba(255,92,138,.35)}'
    + '.lp-card .ph,.lp-card img{width:100%;height:126px;object-fit:cover;display:block;background:#20222c}'
    + '.lp-card .ph{display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:var(--fs-2xs);text-align:center;padding:6px}'
    + '.lp-card .nm{position:absolute;left:0;right:0;bottom:0;font-size:var(--fs-2xs);line-height:1.3;padding:16px 7px 5px;'
    + 'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#fff;'
    + 'background:linear-gradient(transparent,rgba(0,0,0,.82) 55%)}'
    + '.lp-card .meta{position:absolute;left:0;right:0;bottom:-16px;display:none}'
    + '.lp-card .meta{display:none}'
    + '.lp-card.on .nm{color:#ffb3c6;font-weight:650}'
    + '@media (min-width:520px){.lp-grid{grid-template-columns:repeat(5,1fr)}}';

  var data = null, loading = false;
  var sheet, mask, grid, titleEl, subEl, searchEl;
  var current = { kind: 'loras', onPick: null, selectedKey: '', items: null };

  function ensure() {
    if (sheet) return;
    var st = document.createElement('style');
    st.textContent = CSS;
    document.head.appendChild(st);

    mask = document.createElement('div');
    mask.className = 'lp-mask';
    sheet = document.createElement('div');
    sheet.className = 'lp-sheet';
    sheet.innerHTML =
      '<div class="lp-head"><b id="lpTitle">库</b><span id="lpSub"></span>'
      + '<button class="lp-x" id="lpClose" aria-label="关闭">✕</button></div>'
      + '<div class="lp-search"><input id="lpSearch" placeholder="搜名字 / 标签" autocomplete="off"></div>'
      + '<div class="lp-grid" id="lpGrid"></div>';
    document.body.appendChild(mask);
    document.body.appendChild(sheet);

    titleEl = sheet.querySelector('#lpTitle');
    subEl = sheet.querySelector('#lpSub');
    grid = sheet.querySelector('#lpGrid');
    searchEl = sheet.querySelector('#lpSearch');
    sheet.querySelector('#lpClose').onclick = close;
    mask.onclick = close;
    searchEl.oninput = render;
  }

  function token() {
    return new URLSearchParams(location.search).get('k') || localStorage.getItem('anima_token') || '';
  }

  function url(u) {
    if (!u) return '';
    var t = token();
    return u + (u.indexOf('?') >= 0 ? '&k=' : '?k=') + encodeURIComponent(t);
  }

  function load() {
    if (data || loading) return Promise.resolve(data);
    loading = true;
    return fetch('/api/krea2/library?k=' + encodeURIComponent(token()))
      .then(function (r) { return r.json(); })
      .then(function (j) { data = j; loading = false; return j; })
      .catch(function () { loading = false; return null; });
  }

  function items() {
    if (current.items) return current.items;
    if (!data) return [];
    return data[current.kind] || [];
  }

  function keyOf(it) {
    return it.file || it.name || '';
  }

  function sub(it) {
    if (current.kind === 'loras') return (it.folder || '') + (it.mb ? ' · ' + it.mb + 'MB' : '');
    if (current.kind === 'basemodels') return it.gb ? it.gb + ' GB' : '';
    return it.group || '';
  }

  function render() {
    var q = (searchEl.value || '').trim().toLowerCase();
    var list = items().filter(function (it) {
      if (!q) return true;
      var hay = (it.name || '') + ' ' + (it.file || '') + ' ' + (it.group || '')
        + ' ' + (it.tags || []).join(' ') + ' ' + (it.triggers || []).join(' ');
      return hay.toLowerCase().indexOf(q) >= 0;
    });
    subEl.textContent = list.length + ' / ' + items().length + ' 条';
    if (!list.length) {
      grid.innerHTML = '<div style="grid-column:1/-1;color:var(--muted);font-size:var(--fs-sm);padding:20px 0">没有匹配项</div>';
      return;
    }
    grid.innerHTML = list.map(function (it, i) {
      var k = keyOf(it);
      var on = k && k === current.selectedKey;
      var img = it.thumb
        ? '<img src="' + url(it.thumb) + '" alt="" loading="lazy">'
        : '<div class="ph">' + (current.kind === 'basemodels' ? '无预览' : '无图') + '</div>';
      return '<div class="lp-card' + (on ? ' on' : '') + '" data-i="' + i + '">' + img
        + '<div class="nm">' + (it.name || k) + '</div>'
        + '<div class="meta">' + sub(it) + '</div></div>';
    }).join('');
    Array.prototype.forEach.call(grid.querySelectorAll('[data-i]'), function (el) {
      el.onclick = function () {
        var it = list[Number(el.dataset.i)];
        if (!it) return;
        if (current.onPick) current.onPick(it);
        close();
      };
    });
  }

  function open(opt) {
    ensure();
    current.kind = opt.kind || 'loras';
    current.onPick = opt.onPick || null;
    current.selectedKey = opt.selected || '';
    current.items = opt.items || null;
    titleEl.textContent = opt.title || '库';
    searchEl.value = '';
    grid.innerHTML = '<div style="grid-column:1/-1;color:var(--muted);font-size:var(--fs-sm);padding:20px 0">加载中…</div>';
    mask.classList.add('on');
    sheet.classList.add('on');
    if (current.items && current.items.length) { render(); return; }
    load().then(function (j) {
      if (!j) { grid.innerHTML = '<div style="grid-column:1/-1;color:var(--bad)">库没加载出来</div>'; return; }
      render();
    });
  }

  function close() {
    if (!sheet) return;
    sheet.classList.remove('on');
    mask.classList.remove('on');
  }

  window.LibraryPicker = { open: open, close: close, preload: load };
})();
