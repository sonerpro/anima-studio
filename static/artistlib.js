/* 画师串库（可复用组件）
 * 用法：
 *   <div id="artistLib"></div>
 *   <script src="/static/artistlib.js"></script>
 *   ArtistLib.mount({ boxId: 'artistLib', target: '#artistBox', token: K });
 * 数据来自 /api/krea2/artist-styles（Anima 23 条 / 光辉系 39 条，带作者示例图 + 我的实测图）。
 */
(function () {
  var CSS = ''
    + '.al-wrap .al-row{display:flex;gap:8px;flex-wrap:wrap;margin:6px 0}'
    + '.al-chip{display:inline-flex;align-items:center;justify-content:center;padding:8px 14px;border-radius:999px;'
    + 'border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.05);color:#dfe5ee;font-size:var(--fs-sm);cursor:pointer}'
    + '.al-chip.on{background:rgba(255,60,110,.18);border-color:rgba(255,60,110,.55);color:#ffd9e2;font-weight:700}'
    + '.al-thumbs{display:flex;gap:8px;overflow-x:auto;padding:4px 0 8px}'
    + '.al-item{flex:0 0 auto;width:92px;cursor:pointer;border-radius:12px}'
    + '.al-item.on{outline:3px solid #ff3b5c;outline-offset:2px}'
    + '.al-item img,.al-item .al-ph{width:92px;height:122px;object-fit:cover;border-radius:10px;display:block}'
    + '.al-item .al-ph{background:#262631;display:flex;align-items:center;justify-content:center;'
    + 'font-size:var(--fs-2xs);color:#7d8396;text-align:center}'
    + '.al-item b{display:block;font-weight:400;font-size:var(--fs-2xs);color:#9aa3b2;margin-top:3px;'
    + 'white-space:nowrap;overflow:hidden;text-overflow:ellipsis}'
    + '.al-item.on b{color:#ff8fa3}'
    + '.al-item em{display:block;font-style:normal;font-size:var(--fs-2xs);color:#6f7787;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}';

  function clean(s) {
    return String(s || '')
      .replace(/\s*,\s*,+/g, ', ')
      .replace(/\s*,\s*/g, ', ')
      .replace(/^[\s,]+|[\s,]+$/g, '')
      .replace(/\s{2,}/g, ' ')
      .trim();
  }

  function caseLabel(prompt) {
    var s = String(prompt || '').split(',')[0] || '';
    s = s.replace(/[()\[\]]/g, ' ').replace(/:\s*[\d.]+\s*$/, '').trim().replace(/\s+/g, ' ');
    return s.length > 16 ? s.slice(0, 16) + '…' : s;
  }

  function mount(opt) {
    opt = opt || {};
    var host = document.getElementById(opt.boxId || 'artistLib');
    var target = document.querySelector(opt.target || '#artistBox');
    if (!host || !target) return;

    var st = document.createElement('style');
    st.textContent = CSS;
    document.head.appendChild(st);
    host.classList.add('al-wrap');

    var state = { group: 0, insMode: 'artist', thumbSrc: 'author', autoAt: true, picked: null, data: [] };
    var token = opt.token || new URLSearchParams(location.search).get('k') || localStorage.getItem('anima_token') || '';
    function withToken(u) { return u + (u.indexOf('?') >= 0 ? '&k=' : '?k=') + encodeURIComponent(token); }

    host.innerHTML =
      '<div class="al-row"><b style="font-size:var(--fs-md)">画师串库</b><span id="alGroupName" style="font-size:var(--fs-xs);color:#9aa3b2"></span></div>'
      + '<div class="al-row" id="alGroups"></div>'
      + '<div class="al-row" id="alMode">'
      + '  <span class="al-chip on" data-atconv="1">artist: → @</span>'
      + '  <span class="al-chip on" data-ins="artist">只要画师串</span>'
      + '  <span class="al-chip" data-ins="prompt">完整用例词</span>'
      + '</div>'
      + '<div class="al-row" id="alSrc">'
      + '  <span class="al-chip on" data-src="author">作者示例</span>'
      + '  <span class="al-chip" data-src="ours">我的实测</span>'
      + '  <span class="al-chip" id="alClear">✕ 清除画师</span>'
      + '</div>'
      + '<div class="al-thumbs" id="alThumbs"></div>';

    var $ = function (s) { return host.querySelector(s); };

    function pickText(it) {
      var base = (state.insMode === 'prompt' && it.prompt) ? it.prompt : (it.artist || '');
      return toAt(clean(base));
    }
    function toAt(s) {
      if (!state.autoAt) return s;
      return String(s || '').replace(/artist:\s*([^,()]+)/gi, function (_m, name) { return '@' + name.trim(); });
    }
    function apply(next) {
      state.picked = next;
      target.value = next ? pickText(next) : '';
      target.dispatchEvent(new Event('input'));
      render();
    }

    function render() {
      var g = state.data[state.group];
      if (!g) return;
      $('#alGroupName').textContent = state.picked ? ('已选：' + (state.picked.artist || '')) : g.name;
      var box = $('#alThumbs');
      box.innerHTML = g.items.map(function (it, i) {
        var src = state.thumbSrc === 'ours'
          ? (it.our_sm || it.our_at_sm || it.thumb_sm || it.our || it.our_at || it.thumb)
          : (it.thumb_sm || it.our_sm || it.our_at_sm || it.thumb || it.our || it.our_at);
        var on = state.picked && state.picked.group === state.group && state.picked.index === i;
        var img = src
          ? '<img src="' + withToken(src) + '" alt="" onerror="this.style.display=\'none\';this.nextElementSibling&&(this.nextElementSibling.style.display=\'flex\')">'
            + '<div class="al-ph" style="display:none">图挂了</div>'
          : '<div class="al-ph">无示例图</div>';
        return '<div class="al-item' + (on ? ' on' : '') + '" data-i="' + i + '">' + img
          + '<b>' + (it.artist || ('#' + (i + 1))) + '</b>'
          + (state.insMode === 'prompt' ? '<em>' + caseLabel(it.prompt) + '</em>' : '')
          + '</div>';
      }).join('');
      Array.prototype.forEach.call(box.querySelectorAll('[data-i]'), function (el) {
        el.onclick = function () {
          var i = Number(el.dataset.i);
          var it = g.items[i];
          if (!it) return;
          if (state.picked && state.picked.group === state.group && state.picked.index === i) { apply(null); return; }
          apply({ group: state.group, index: i, artist: it.artist || '', prompt: it.prompt || '', tag: it.artist || '' });
        };
      });
    }

    fetch('/api/krea2/artist-styles' + (token ? '?k=' + encodeURIComponent(token) : ''))
      .then(function (r) { return r.json(); })
      .then(function (j) {
        state.data = j.groups || [];
        if (!state.data.length) { host.style.display = 'none'; return; }
        $('#alGroups').innerHTML = state.data.map(function (g, i) {
          return '<span class="al-chip' + (i === 0 ? ' on' : '') + '" data-g="' + i + '">' + g.name + '（' + g.items.length + '）</span>';
        }).join('');
        Array.prototype.forEach.call(host.querySelectorAll('[data-g]'), function (b) {
          b.onclick = function () {
            state.group = Number(b.dataset.g);
            Array.prototype.forEach.call(host.querySelectorAll('[data-g]'), function (x) { x.classList.toggle('on', x === b); });
            render();
          };
        });
        Array.prototype.forEach.call(host.querySelectorAll('[data-ins]'), function (b) {
          b.onclick = function () {
            state.insMode = b.dataset.ins;
            Array.prototype.forEach.call(host.querySelectorAll('[data-ins]'), function (x) { x.classList.toggle('on', x === b); });
            if (state.picked) { var keep = state.picked; apply(null); apply(keep); } else { render(); }
          };
        });
        Array.prototype.forEach.call(host.querySelectorAll('[data-src]'), function (b) {
          b.onclick = function () {
            state.thumbSrc = b.dataset.src;
            Array.prototype.forEach.call(host.querySelectorAll('[data-src]'), function (x) { x.classList.toggle('on', x === b); });
            render();
          };
        });
        Array.prototype.forEach.call(host.querySelectorAll('[data-atconv]'), function (b) {
          b.onclick = function () {
            state.autoAt = !state.autoAt;
            b.classList.toggle('on', state.autoAt);
            if (state.picked) { var keep = state.picked; apply(null); apply(keep); }
          };
        });
        $('#alClear').onclick = function () { apply(null); };
        render();
      })
      .catch(function () { host.style.display = 'none'; });
  }

  window.ArtistLib = { mount: mount };
})();
