/* 统一画廊：Anima 页和 MJ 页共用
 * 用法：AnimaGallery.open({ fetch: () => api('/api/jobs?limit=200'),
 *                          withToken: (u) => withToken(u) });
 * 两边看到的是同一份历史（Anima + MJ 混排），同一套筛选和大图页。
 * 大图页支持：左右滑动 / 鼠标拖拽 / 方向键切换，顶部显示当前位置。
 */
(function () {
  'use strict';

  var root = null, listEl = null, barEl = null, viewEl = null;
  var vImg = null, vVideo = null, vArea = null, vTitle = null, vSave = null, vPrompt = null, vPos = null, vPromptMore = null, vOrig = null, hiRes = false;
  var vCopy = null, vToMj = null, vToast = null, toastTimer = 0;
  var vRedraw = null, sheetEl = null, sheetText = null, sheetNum = null, sheetGo = null, sheetX = null;
  var sheetScale = null;
  var sheetSteps = null;
  var sheetMode = null;
  var sheetOn = null;
  var sheetPose = null, sheetReal = null;
  var sheetPoseStrength = null;
  var sheetPlist = null, sheetPsave = null, sheetPsrc = null, sheetVision = null, sheetVision2 = null, sheetMore = null, sheetMoreBtn = null;
  var matItems = [], matSel = {}, matEl = null, matPickEl = null, matAutoEl = null;
  var autoMat = true;
  var maskEl = null, vRectEl = null, matRect = null, maskDrag = null;
  var sheetSeed = null;
  var vDraft = null, showDraft = false;
  var sheetMsg = null;
  var zoomScale = 1, panX = 0, panY = 0, lastTap = { t: 0, x: 0, y: 0 };
var pointers = {}, pinch = null;
  var selMode = false, selMap = {};
  var dragSel = null, suppressClickUntil = 0, dragLoop = null, dragPoint = null;
  var vSelBtn = null, selBar = null, selCount = null, selDel = null, selCancel = null;
  var vDel = null;
  var SKELETON = '保留：\n改成：\n风格：真人摄影，哑光肤质与织物质感，柔光为主，只留极少边缘高光，不要油亮反光';
  var presetItems = [];
  var mode = null;                 // null | 'grid' | 'viewer'
  var all = [];                    // 平铺后的条目
  var byKey = {};
  var filter = '';                 // '' | 'anima' | 'mj'
  var cfg = {};

  var viewItems = [];              // 大图页当前可切换的序列
  var viewIdx = -1;
  var loadSeq = 0;
  var drag = null;
  var stepLockUntil = 0;           // 连划时不叠动画
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function kindOf(j) { if (j.kind === 'mj') return 'mj'; if (j.kind === 'upscale') return 'up'; return 'anima'; }

  function titleOf(j) {
    if (kindOf(j) === 'mj') {
      var bits = [j.model_label, j.krea_label].filter(Boolean);
      return bits.length ? bits.join(' · ') : 'MJ 4.5';
    }
    return j.theme || 'Anima';
  }

  function imagePrompt(j, im) {
    var ps = j.prompts || [];
    var hit = null;
    for (var i = 0; i < ps.length; i++) {
      if (ps[i] && ps[i].index === im.index) { hit = ps[i]; break; }
    }
    if (!hit) hit = ps[0];
    return (hit && hit.text) || j.prompt || '';
  }

  function dayLabel(ts) {
    var d = new Date((ts || 0) * 1000);
    var now = new Date();
    var today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    var that = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    var md = (d.getMonth() + 1) + '月' + d.getDate() + '日';
    if (that === today) return '今天 · ' + md;
    if (today - that === 86400000) return '昨天 · ' + md;
    return d.getFullYear() + '年' + md;
  }

  function timeLabel(ts) {
    if (!ts) return '';
    var d = new Date(ts * 1000);
    var h = ('0' + d.getHours()).slice(-2), m = ('0' + d.getMinutes()).slice(-2);
    return dayLabel(ts) + ' ' + h + ':' + m;
  }

  function tok(u) {
    if (!u) return '';
    try { return cfg.withToken ? cfg.withToken(u) : u; } catch (e) { return u; }
  }

  /* ---------------------------------------------------------------- 骨架 */

  function ensure() {
    if (root) return;
    root = document.createElement('div');
    root.id = 'animaGal';
    root.hidden = true;
    root.innerHTML =
      '<div class="gal-top"><b>画廊</b><span class="gal-count"></span>' +
      '<button class="gal-selbtn" type="button">选择</button>' +
'<button class="gal-reload" type="button" aria-label="刷新">⟳</button>' +
'<button class="gal-x" type="button" aria-label="关闭">✕</button></div>' +
      '<div class="gal-bar"></div>' +
      '<div class="gal-list"></div>' +
      '<div class="gal-view" hidden>' +
      '  <div class="gal-vtop">' +
'    <button class="gal-vx" type="button" aria-label="关闭">✕</button>' +
      '    <div class="gal-vmeta"><span class="gal-vtitle"></span><span class="gal-vpos"></span></div>' +
      '  </div>' +
      '  <div class="gal-vimg">' +
      '    <img alt="">' +
      '    <video class="gal-vvideo" playsinline controls loop hidden></video>' +
'    <button class="gal-nav prev" type="button" aria-label="上一张">‹</button>' +
'    <button class="gal-nav next" type="button" aria-label="下一张">›</button>' +
      '    <div class="gal-vmask" hidden><div class="gal-vrect"></div>' +
      '      <div class="gal-vmask-hint">在图上拖出要换材质的范围</div></div>' +
      '  </div>' +
      '  <div class="gal-vprompt-wrap"><div class="gal-vprompt"></div>' +
      '    <button class="gal-vprompt-more" type="button" hidden>展开全部</button></div>' +
      '  <div class="gal-vbar">' +
'    <button class="gal-vact" type="button" data-act="draft" hidden>一采</button>' +
      '    <button class="gal-vact" type="button" data-act="redraw" hidden>重绘</button>' +
'    <button class="gal-vact" type="button" data-act="tomj" hidden>转 MJ</button>' +
'    <button class="gal-vact" type="button" data-act="copy">复制词</button>' +
      '    <button class="gal-vact" type="button" data-act="del">删除</button>' +
      '    <button class="gal-vact gal-vk2" type="button">漫转</button>' +
      '    <button class="gal-vact gal-vsec" type="button">二采</button>' +
      '    <button class="gal-vact gal-vsame" type="button">换背景</button>' +
      '    <button class="gal-vact gal-vup" type="button">放大</button>' +
      '    <button class="gal-vact gal-va" type="button">保存</button>' +
      '    <button class="gal-vact gal-vorig" type="button">原图</button>' +
      '  </div>' +
      '  <div class="gal-toast" hidden></div>' +
      '  <div class="gal-k2ov" hidden>' +
      '    <div class="gal-k2box">' +
      '      <div class="gal-k2head"><b>漫转真 · K2</b><button class="gal-k2x" type="button">×</button></div>' +
      '      <p class="gal-k2stat">准备中…</p>' +
      '      <img class="gal-k2img" alt="" hidden>' +
      '      <div class="gal-k2btns" hidden><button class="gal-k2save" type="button">保存到相册</button></div>' +
      '    </div>' +
      '  </div>' +
      '  <div class="gal-sheet" hidden>' +
      '    <div class="gal-sheet-box">' +
  '      <div class="gal-sheet-head">' +
  '        <b>以这张图为底重绘</b>' +
  '        <p class="gal-hint">构图、姿势、配色基本保留；改提示词就能换内容。</p>' +
  '      </div>' +
  '      <div class="gal-sheet-sec">' +
  '        <div class="gal-sheet-sectitle">提示词</div>' +
  '        <div class="gal-sheet-row gal-sheet-row--tight">' +
  '          <select class="gal-sheet-plist"><option value="">预设 / 历史…</option></select>' +
  '          <button class="gal-sheet-psave" type="button">存为预设</button>' +
  '        </div>' +
  '        <div class="gal-sheet-actions">' +
  '          <button class="gal-sheet-psrc" type="button">用原图提示词</button>' +
  '          <button class="gal-sheet-pvision" type="button">视觉描述</button>' +
  '          <button class="gal-sheet-pvision2" type="button">读图+真脸</button>' +
  '        </div>' +
  '        <textarea class="gal-sheet-text" rows="6"></textarea>' +
  '      </div>' +
  '      <div class="gal-sheet-sec">' +
  '        <div class="gal-sheet-sectitle">引擎</div>' +
  '        <div class="gal-sheet-actions">' +
  '          <button class="gal-sheet-preset gal-engine" type="button" data-engine="moss2">MOSS 二采 · 约70秒</button>' +
  '        </div>' +

  '      </div>' +
  '      <div class="gal-sheet-sec">' +
      '        <div class="gal-sheet-sectitle">材质 <span class="gal-mats-count"></span></div>' +
      '        <label class="gal-sheet-toggle gal-sheet-toggle--pill gal-mat-auto-wrap">' +
  '          <input type="checkbox" class="gal-mat-auto"> 按提示词自动选</label>' +
  '        <div class="gal-mat-preview"></div>' +
  '        <div class="gal-mats" id="galMats"><span class="gal-hint">加载材质库…</span></div>' +
      '      </div>' +
  '      <div class="gal-sheet-sec">' +
  '        <div class="gal-sheet-sectitle">参数</div>' +
  '        <div class="gal-sheet-grid">' +
  '          <label>重绘幅度</label><div class="gal-sheet-ctl">' +
  '            <input class="gal-sheet-num gal-chain-denoise" type="number" min="0.2" max="0.85" step="0.05" value="0.70">' +
  '            <span class="gal-hint">动漫 0.70 / 真人 0.50</span></div>' +
  '          <label>锁结构</label><div class="gal-sheet-ctl">' +
  '            <input class="gal-sheet-num gal-chain-pose" type="number" min="0" max="1.5" step="0.05" value="0.85">' +
  '            <span class="gal-hint">越高越贴原姿势</span></div>' +
  '          <label>年龄</label><div class="gal-sheet-ctl gal-age-wrap">' +
  '            <input class="gal-sheet-num gal-chain-age" type="number" min="18" max="70" step="1" placeholder="留空">' +
  '            <button class="gal-age-chip" type="button" data-age="22">22</button>' +
  '            <button class="gal-age-chip" type="button" data-age="28">28</button>' +
  '            <button class="gal-age-chip" type="button" data-age="35">35</button>' +
  '            <button class="gal-age-chip" type="button" data-age="45">45</button>' +
  '            <span class="gal-hint">点数字套用，留空=25 上下</span></div>' +
  '          <label>真人增强</label><div class="gal-sheet-ctl">' +
  '            <label class="gal-hint" style="display:flex;align-items:center;gap:8px">' +
  '              <input type="checkbox" class="gal-chain-realmoss" checked> Moss Realism Enhancer 0.8' +
  '            </label></div>' +
  '          <label>步数</label><div class="gal-sheet-ctl">' +
  '            <input class="gal-sheet-num gal-chain-steps" type="number" min="6" max="40" step="1" value="12">' +
  '            <span class="gal-hint">12 够用，20 更细</span></div>' +
  '          <label>分辨率</label><div class="gal-sheet-ctl">' +
  '            <select class="gal-sheet-select gal-chain-edge">' +
  '              <option value="1.5" selected>1.5 MP · 约 1000×1500</option>' +
  '              <option value="3">3 MP · 约 1440×2100</option>' +
  '              <option value="4.5">4.5 MP · 约 1760×2560</option>' +
  '            </select><span class="gal-hint">按原图比例换算</span></div>' +
  '          <label>种子</label><div class="gal-sheet-ctl">' +
  '            <input class="gal-sheet-num gal-sheet-seed" type="number" min="0" step="1" placeholder="留空=随机">' +
  '            <button class="gal-sheet-preset" type="button" data-p="seedclear">随机</button></div>' +
  '        </div>' +
  '        <div class="gal-engine-hint"></div>' +
  '      </div>' +
  '      <div class="gal-sheet-sec">' +
  '        <div class="gal-sheet-sectitle">推荐</div>' +
  '        <div class="gal-rec">' +
  '          <button class="gal-rec-item" type="button" data-rec="anime"><b>动漫转真人</b><span>幅度 0.70 · 12 步 · 1.5MP</span></button>' +
  '          <button class="gal-rec-item" type="button" data-rec="real"><b>真人微调</b><span>幅度 0.50 · 12 步 · 1.5MP</span></button>' +
  '          <button class="gal-rec-item" type="button" data-rec="hires"><b>出片细节</b><span>幅度 0.70 · 20 步 · 4.5MP</span></button>' +
  '          <button class="gal-rec-item" type="button" data-rec="fast"><b>快速预览</b><span>幅度 0.70 · 8 步 · 1.5MP</span></button>' +
  '        </div>' +
  '      </div>' +
  '      <button class="gal-sheet-more-btn" type="button">更多设置 ▾</button>' +
  '      <div class="gal-sheet-more" hidden>' +
  '        <div class="gal-sheet-row"><span>二采步数</span>' +
  '          <input class="gal-sheet-num gal-sheet-steps" type="number" min="4" max="40" step="1" value="8">' +
  '          <span class="gal-hint">越大越自由发挥</span></div>' +
  '      </div>' +
  '      <div class="gal-sheet-foot">' +
  '        <button class="gal-sheet-go" type="button">开始重绘</button>' +
  '        <button class="gal-sheet-x" type="button">取消</button>' +
  '      </div>' +
  '      <div class="gal-sheet-msg" hidden></div>' +
      '    </div>' +
      '  </div>' +
      '</div>' +
'<div class="gal-selbar" hidden><span class="gal-selcount">已选 0 张</span>' +
      '  <button class="gal-seldel" type="button">删除</button>' +
      '  <button class="gal-selcancel" type="button">取消</button></div>' +
      '</div>';
    document.body.appendChild(root);

    listEl = root.querySelector('.gal-list');
    barEl = root.querySelector('.gal-bar');
    viewEl = root.querySelector('.gal-view');
    vArea = root.querySelector('.gal-vimg');
    vImg = root.querySelector('.gal-vimg img');
  vVideo = root.querySelector('.gal-vvideo');
    vTitle = root.querySelector('.gal-vtitle');
    vSave = root.querySelector('.gal-va');
    vOrig = root.querySelector('.gal-vorig');
    if (typeof bindViewerActions === 'function') bindViewerActions();
    if (typeof bindK2Overlay === 'function') bindK2Overlay();
    if (typeof bindAgeChips === 'function') bindAgeChips();
    vPrompt = root.querySelector('.gal-vprompt');
    vPromptMore = root.querySelector('.gal-vprompt-more');
    vPos = root.querySelector('.gal-vpos');
    vCopy = root.querySelector('[data-act="copy"]');
    vToMj = root.querySelector('[data-act="tomj"]');
    vRedraw = root.querySelector('[data-act="redraw"]');
    vDraft = root.querySelector('[data-act="draft"]');
    vDel = root.querySelector('[data-act="del"]');
    vSelBtn = root.querySelector('.gal-selbtn');
    selBar = root.querySelector('.gal-selbar');
    selCount = root.querySelector('.gal-selcount');
    selDel = root.querySelector('.gal-seldel');
    selCancel = root.querySelector('.gal-selcancel');
    vToast = root.querySelector('.gal-toast');
    sheetEl = root.querySelector('.gal-sheet');
    sheetText = root.querySelector('.gal-sheet-text');
    sheetNum = root.querySelector('.gal-sheet-num');
    sheetGo = root.querySelector('.gal-sheet-go');
    sheetX = root.querySelector('.gal-sheet-x');
    sheetScale = root.querySelector('.gal-sheet-scale');
    sheetSteps = root.querySelector('.gal-sheet-steps');
    sheetMode = root.querySelector('.gal-sheet-mode');
    sheetOn = root.querySelector('.gal-sheet-on');
    sheetPose = root.querySelector('.gal-sheet-pose');
    sheetReal = root.querySelector('.gal-sheet-real');
    sheetPoseStrength = root.querySelector('.gal-sheet-pose-strength');
    sheetPlist = root.querySelector('.gal-sheet-plist');
    sheetPsave = root.querySelector('.gal-sheet-psave');
    sheetPsrc = root.querySelector('.gal-sheet-psrc');
    sheetVision = root.querySelector('.gal-sheet-pvision');
    sheetVision2 = root.querySelector('.gal-sheet-pvision2');
    matEl = root.querySelector('.gal-mats');
    matAutoEl = root.querySelector('.gal-mat-auto');
    matPickEl = root.querySelector('.gal-matpick');
    maskEl = root.querySelector('.gal-vmask');
    vRectEl = root.querySelector('.gal-vrect');
    sheetMore = root.querySelector('.gal-sheet-more');
    sheetSeed = root.querySelector('.gal-sheet-seed');
    sheetMsg = root.querySelector('.gal-sheet-msg');
    sheetMoreBtn = root.querySelector('.gal-sheet-more-btn');
    if (sheetMoreBtn) {
      sheetMoreBtn.addEventListener('click', function () {
        var open = sheetMore.hidden;
        sheetMore.hidden = !open;
        sheetMoreBtn.textContent = open ? '更多设置 ▴' : '更多设置 ▾';
      });
    }
    if (sheetPlist) sheetPlist.addEventListener('change', function () {
      var v = sheetPlist.value;
      if (v === '') return;
      var txt = presetItems[Number(v)];
      if (txt) sheetText.value = txt;
    });
    if (sheetPsave) sheetPsave.addEventListener('click', savePreset);
    if (sheetPsrc) sheetPsrc.addEventListener('click', useSourcePrompt);
    if (sheetVision) sheetVision.addEventListener('click', function () { describeSource(false); });
    if (sheetVision2) sheetVision2.addEventListener('click', function () { describeSource(true); });
    var matUp = root.querySelector('.gal-mat-upload input');
    if (matUp) matUp.addEventListener('change', function () {
      if (matUp.files && matUp.files[0]) uploadMaterial(matUp.files[0]);
      matUp.value = '';
    });
    var matMaskBtn = root.querySelector('.gal-mat-mask');
    var matSearch = root.querySelector('.gal-matpick-search');
    if (matSearch) matSearch.addEventListener('input', function () { renderMatGrid(matSearch.value); });
    if (matMaskBtn) matMaskBtn.addEventListener('click', startMask);
    if (maskEl) {
      maskEl.addEventListener('pointerdown', maskDown);
      maskEl.addEventListener('pointermove', maskMove);
      maskEl.addEventListener('pointerup', maskUp);
      maskEl.addEventListener('pointercancel', maskUp);
      maskEl.addEventListener('touchstart', maskDown, { passive: false });
      maskEl.addEventListener('touchmove', maskMove, { passive: false });
      maskEl.addEventListener('touchend', maskUp);
    }
    if (matAutoEl) {
      autoMat = localStorage.getItem('mj_auto_material') !== '0';
      matAutoEl.checked = autoMat;
      var syncAuto = function () {
        autoMat = !!matAutoEl.checked;
        localStorage.setItem('mj_auto_material', autoMat ? '1' : '0');
        if (matEl) matEl.style.display = autoMat ? 'none' : '';
        var cnt = root.querySelector('.gal-mats-count');
        if (cnt && autoMat) cnt.textContent = '自动';
      };
      matAutoEl.addEventListener('change', function () { syncAuto(); refreshMatPreview(); });
      syncAuto();
    }
    var matApplyBtn = root.querySelector('.gal-mat-apply');
    if (matApplyBtn) matApplyBtn.addEventListener('click', openMatPick);
    if (matPickEl) {
      matPickEl.addEventListener('click', function (e) {
        if (e.target.closest('.gal-matpick-x')) { closeMatPick(); return; }
        var b = e.target.closest ? e.target.closest('.gal-matpick-item') : null;
        if (b && b.dataset.m) applyMaterial(b.dataset.m);
      });
    }
    if (matEl) matEl.addEventListener('click', function (e) {
      var b = e.target.closest ? e.target.closest('.gal-mat') : null;
      if (b && b.dataset.m) {
        if (autoMat && matAutoEl) { matAutoEl.checked = false; matAutoEl.dispatchEvent(new Event('change')); }
        toggleMaterial(b.dataset.m, b);
      }
    });
    if (sheetText) sheetText.addEventListener('input', function () {
      sheetHint('');
      if (autoMat) {
        clearTimeout(sheetText._pv);
        sheetText._pv = setTimeout(refreshMatPreview, 400);
      }
    });
    if (sheetOn) sheetOn.addEventListener('change', syncUpscaleUI);
    function paintEngine() {
      var cur = localStorage.getItem('mj_redraw_engine') || 'moss2';
      if (cur === 'chain' || cur === 'h3') { cur = 'moss2'; localStorage.setItem('mj_redraw_engine', 'moss2'); }
      Array.prototype.forEach.call(root.querySelectorAll('.gal-engine'), function (b) {
        b.classList.toggle('on', b.dataset.engine === cur);
      });
    }
    var recEls = root.querySelectorAll('.gal-rec-item');
    var dnEl = root.querySelector('.gal-chain-denoise');
    var psEl = root.querySelector('.gal-chain-pose');
    var stEl = root.querySelector('.gal-chain-steps');
    var edEl = root.querySelector('.gal-chain-edge');
    var REC = {
      anime: { dn: 0.70, steps: 12, mp: 1.5 },
      real: { dn: 0.50, steps: 12, mp: 1.5 },
      hires: { dn: 0.70, steps: 20, mp: 4.5 },
      fast: { dn: 0.70, steps: 8, mp: 1.5 }
    };
    function paintRec() {
      // 按当前控件值反推哪一档命中，没命中就都不高亮
      var dn = dnEl ? parseFloat(dnEl.value) : NaN;
      var stp = stEl ? parseInt(stEl.value, 10) : NaN;
      var ed = edEl ? parseFloat(edEl.value) : NaN;
      var hit = '';
      Object.keys(REC).forEach(function (k) {
        var r = REC[k];
        if (Math.abs(r.dn - dn) < 0.001 && r.steps === stp) hit = k;
      });
      Array.prototype.forEach.call(recEls, function (b) {
        b.classList.toggle('on', b.dataset.rec === hit);
      });
    }
    function applyRec(name) {
      var r = REC[name];
      if (!r) return;
      if (dnEl) dnEl.value = String(r.dn);
      if (stEl) stEl.value = String(r.steps);
      if (edEl) edEl.value = String(r.mp);
      localStorage.setItem('mj_rec', name);
      localStorage.setItem('mj_chain_denoise', String(r.dn));
      localStorage.setItem('mj_moss_steps', String(r.steps));
      localStorage.setItem('mj_final_mp', String(r.mp));
      paintRec();
      sheetHint('已套用：' + name);
    }
    Array.prototype.forEach.call(recEls, function (b) {
      b.addEventListener('click', function (e) { e.preventDefault(); applyRec(b.dataset.rec); });
    });
    // 打开时按上次选择恢复
    (function () {
      var cur = localStorage.getItem('mj_rec') || 'anime';
      var r = REC[cur] || REC.anime;
      if (dnEl) dnEl.value = localStorage.getItem('mj_chain_denoise') || String(r.dn);
      if (stEl) stEl.value = localStorage.getItem('mj_moss_steps') || String(r.steps);
      if (edEl) {
        var _mp = localStorage.getItem('mj_final_mp') || String(r.mp || 1.5);
        if (!Array.prototype.some.call(edEl.options, function (o) { return o.value === _mp; })) _mp = '1.5';
        edEl.value = _mp;
      }
      paintRec();
    })();

    var engineHint = root.querySelector('.gal-engine-hint');
    // 分辨率下拉：按当前画幅 + 源图尺寸算出真实 W×H
    var ratioSel = root.querySelector('.gal-chain-ratio');
    var edgeSel = root.querySelector('.gal-chain-edge');
    var sizeHint = null;
    var srcSize = null;
    function paintResOptions() {
      if (!edgeSel || !srcSize) return;
      var forced = ratioSel ? ratioSel.value : '';
      var a = srcSize.w / srcSize.h;
      if (forced) {
        var bits = forced.split(':');
        a = Number(bits[0]) / Math.max(1, Number(bits[1]));
      }
      var keep = edgeSel.value || '3';
      var html = '';
      [[1.5, '1.5 MP'], [3, '3 MP'], [4.5, '4.5 MP']].forEach(function (p) {
        var h = Math.sqrt(p[0] * 1e6 / a);
        var w = h * a;
        var mw = Math.round(Math.max(w, h) / 8) * 8;
        var ow = Math.round(mw * (a >= 1 ? 1 : a) / 8) * 8;
        var oh = Math.round(mw * (a >= 1 ? 1 / a : 1) / 8) * 8;
        if (a >= 1) { ow = mw; oh = Math.round(mw / a / 8) * 8; }
        else { oh = mw; ow = Math.round(mw * a / 8) * 8; }
        html += '<option value="' + p[0] + '"' + (String(p[0]) === keep ? ' selected' : '') + '>'
          + p[1] + ' · ' + ow + '×' + oh + '</option>';
      });
      edgeSel.innerHTML = html;
      if (sizeHint) {
        var cur = edgeSel.options[edgeSel.selectedIndex];
        sizeHint.textContent = '输出 ' + (cur ? cur.textContent.split('· ')[1] : '');
      }
    }
    if (ratioSel && edgeSel && cfg.api) {
      var curJob = (viewItems[viewIdx] || {}).job;
      if (curJob) {
        Promise.resolve(cfg.api('/api/job/' + curJob.id + '/size?index=' +
          ((viewItems[viewIdx] || {}).im || {}).index))
          .then(function (d) {
            if (d && d.w) { srcSize = d; paintResOptions(); }
          }).catch(function () {});
      }
      ratioSel.addEventListener('change', paintResOptions);
      edgeSel.addEventListener('change', function () {
        if (sizeHint && edgeSel.selectedIndex >= 0) {
          sizeHint.textContent = '输出 ' + edgeSel.options[edgeSel.selectedIndex].textContent.split('· ')[1];
        }
      });
    }

    function paintHint() {
      if (!engineHint) return;
      engineHint.textContent = 'MOSS 一采 · 锁结构 · Krea2 二采（步数与幅度见上方）';
    }
    Array.prototype.forEach.call(root.querySelectorAll('.gal-engine'), function (b) {
      b.addEventListener('click', function (e) {
        e.preventDefault();
        localStorage.setItem('mj_redraw_engine', b.dataset.engine);
        paintEngine();
        paintHint();
      });
    });
    paintEngine();
    paintHint();
    var refineEl = root.querySelector('.gal-h3-refine');
    if (refineEl) {
      refineEl.checked = localStorage.getItem('mj_h3_refine') === '1';
      refineEl.addEventListener('change', function () {
        localStorage.setItem('mj_h3_refine', refineEl.checked ? '1' : '0');
      });
    }
    Array.prototype.forEach.call(root.querySelectorAll('.gal-sheet-preset'), function (b) {
      b.addEventListener('click', function () { applyPreset(b.dataset.p); });
    });

    root.querySelector('.gal-x').addEventListener('click', closeTop);
    root.querySelector('.gal-vx').addEventListener('click', closeTop);
    barEl.addEventListener('click', function (e) {
      var b = e.target.closest ? e.target.closest('.gal-chip') : null;
      if (!b) return;
      filter = b.dataset.k || '';
      render();
    });
    // 缩略图淡入
    listEl.addEventListener('load', function (e) {
      if (e.target && e.target.tagName === 'IMG') e.target.classList.add('ok');
    }, true);

    listEl.addEventListener('click', function (e) {
      var b = e.target.closest ? e.target.closest('.gal-item') : null;
      if (!b) return;
      var item = byKey[b.dataset.key];
      if (!item) return;
      if (suppressClickUntil && Date.now() < suppressClickUntil) return;
      if (selMode) { togglePick(item, b); return; }
      openViewer(item);
    });

    /* 手指滑过连续选（安卓相册那种） */
    function cellAt(x, y) {
      var el = document.elementFromPoint(x, y);
      var cell = el && el.closest ? el.closest('.gal-item') : null;
      return cell && byKey[cell.dataset.key] ? byKey[cell.dataset.key] : null;
    }

    function keyOf(item) { return item.job.id + ':' + item.im.index; }

    function paintOne(item, on) {
      var key = keyOf(item);
      if (on) selMap[key] = item; else delete selMap[key];
      var el = listEl.querySelector('.gal-item[data-key="' + key + '"]');
      if (el) {
        el.classList.toggle('picked', on);
        var c = el.querySelector('.gal-check');
        if (c) c.textContent = on ? '✓' : '';
      }
      updateSelCount();
    }

    function beginDrag(item) {
      dragSel = { on: !selMap[keyOf(item)], last: keyOf(item) };
      paintOne(item, dragSel.on);
      suppressClickUntil = Date.now() + 600;
      if (!dragLoop) dragLoop = requestAnimationFrame(autoScrollTick);
    }

    // 手指拖到上下边缘时自动滚动，这样能一键选到屏幕外的图
    function autoScrollTick() {
      dragLoop = null;
      if (!dragSel || !dragPoint) return;
      var r = listEl.getBoundingClientRect();
      var edge = 80, v = 0;
      if (dragPoint.y < r.top + edge) v = -Math.ceil((r.top + edge - dragPoint.y) / 3);
      else if (dragPoint.y > r.bottom - edge) v = Math.ceil((dragPoint.y - (r.bottom - edge)) / 3);
      if (v) {
        var before = listEl.scrollTop;
        listEl.scrollTop = before + v;
        if (listEl.scrollTop !== before) {
          var item = cellAt(dragPoint.x, dragPoint.y);
          if (item && keyOf(item) !== dragSel.last) {
            dragSel.last = keyOf(item);
            paintOne(item, dragSel.on);
          }
        }
      }
      dragLoop = requestAnimationFrame(autoScrollTick);
    }

    listEl.addEventListener('touchstart', function (e) {
      if (mode !== 'grid' || !e.touches || e.touches.length !== 1) return;
      var cell = e.target.closest ? e.target.closest('.gal-item') : null;
      if (!cell) return;
      var item = byKey[cell.dataset.key];
      if (!item) return;
      var t = e.touches[0];
      var startX = t.clientX, startY = t.clientY, moved = false;
      if (selMode) {
        beginDrag(item);
        return;
      }
      // 长按 400ms 进入多选，并开始拖选
      var lp = { timer: 0, x: startX, y: startY, moved: false };
      lp.timer = setTimeout(function () {
        if (lp.moved) return;
        listEl._longPress = null;
        setSelMode(true);
        var again = byKey[cell.dataset.key];
        if (again) beginDrag(again);
      }, 400);
      listEl._longPress = lp;
    }, { passive: true });

    listEl.addEventListener('touchmove', function (e) {
      var lp = listEl._longPress;
      if (lp) {
        var t0 = e.touches[0];
        if (Math.abs(t0.clientX - lp.x) > 10 || Math.abs(t0.clientY - lp.y) > 10) {
          lp.moved = true;
          clearTimeout(lp.timer);
          listEl._longPress = null;
        }
      }
      if (!dragSel) return;
      if (e.cancelable) e.preventDefault();   // 拖选时不滚页面
      var t = e.touches[0];
      dragPoint = { x: t.clientX, y: t.clientY };
      if (!dragLoop) dragLoop = requestAnimationFrame(autoScrollTick);
      var item = cellAt(t.clientX, t.clientY);
      if (!item) return;
      if (keyOf(item) === dragSel.last) return;
      dragSel.last = keyOf(item);
      paintOne(item, dragSel.on);
      suppressClickUntil = Date.now() + 600;
    }, { passive: false });

    function endDrag() {
      dragPoint = null;
      if (dragLoop) { cancelAnimationFrame(dragLoop); dragLoop = null; }
      if (listEl._longPress) { clearTimeout(listEl._longPress.timer); listEl._longPress = null; }
      if (dragSel) {
        dragSel = null;
        suppressClickUntil = Date.now() + 400;
      }
    }
    listEl.addEventListener('touchend', endDrag);
    listEl.addEventListener('touchcancel', endDrag);
    if (vSelBtn) vSelBtn.addEventListener('click', function () { setSelMode(!selMode); });
    var vReload = root.querySelector('.gal-reload');
    if (vReload) vReload.addEventListener('click', function () {
      toast('刷新中…');
      reload().then(function () {
        // 缩略图 URL 带文件名指纹，重新拿一遍列表就能换掉旧图
        toast('已刷新');
      });
    });
    if (selCancel) selCancel.addEventListener('click', function () { setSelMode(false); });
    if (selDel) selDel.addEventListener('click', function () {
      var list = [];
      Object.keys(selMap).forEach(function (k) { list.push({ job_id: selMap[k].job.id, index: selMap[k].im.index }); });
      deleteItems(list);
    });
    if (vDel) vDel.addEventListener('click', function () {
      var it = currentItem();
      if (!it) return;
      deleteItems([{ job_id: it.job.id, index: it.im.index }], true);
    });

    var prev = root.querySelector('.gal-nav.prev');
    var next = root.querySelector('.gal-nav.next');
    if (prev) prev.addEventListener('click', function () { step(-1, true); });
    if (next) next.addEventListener('click', function () { step(1, true); });

    var vPromptWrap = root.querySelector('.gal-vprompt-wrap');
    if (vPromptMore) {
      vPromptMore.addEventListener('click', function () {
        var on = !vPrompt.classList.contains('open');
        vPrompt.classList.toggle('open', on);
        vPromptMore.textContent = on ? '收起' : '展开全部';
      });
    }
    var vK2 = root.querySelector('.gal-vk2');
    if (vK2) vK2.addEventListener('click', startK2);
    var vSec = root.querySelector('.gal-vsec');
    if (vSec) vSec.addEventListener('click', startSecond);
    var vUp = root.querySelector('.gal-vup');
    if (vUp) vUp.addEventListener('click', startUpscale);
    var vSame = root.querySelector('.gal-vsame');
    if (vSame) vSame.addEventListener('click', startSame);
    vCopy.addEventListener('click', copyPrompt);
    vToMj.addEventListener('click', toMj);
    if (vRedraw) vRedraw.addEventListener('click', openRedraw);
    if (vDraft) vDraft.addEventListener('click', function () {
      var it = currentItem();
      if (!it || !it.draft) return;
      showDraft = !showDraft;
      showAt(viewIdx);
    });
    if (sheetX) sheetX.addEventListener('click', function () { sheetEl.hidden = true; });
    if (sheetGo) sheetGo.addEventListener('click', doRedraw);

    if (window.PointerEvent) {
      vArea.addEventListener('pointerdown', onDown);
      vArea.addEventListener('pointermove', onMove);
      vArea.addEventListener('pointerup', onUp);
      vArea.addEventListener('pointercancel', onUp);
    } else {
      vArea.addEventListener('touchstart', onDown, { passive: true });
      vArea.addEventListener('touchmove', onMove, { passive: false });
      vArea.addEventListener('touchend', onUp);
      vArea.addEventListener('touchcancel', onUp);
    }
  }

  /* ---------------------------------------------------------------- 历史 */

  function pushState() {
    try { history.pushState({ animaGal: mode }, ''); } catch (e) { /* noop */ }
  }

  window.addEventListener('popstate', function () {
    if (!root || root.hidden) return;
    if (cfg && cfg.single) {      // 单图模式：返回键直接退出
      closeGrid();
      return;
    }
    if (mode === 'viewer') {      // 返回键先关大图
      viewEl.hidden = true;
      vImg.src = '';
      vImg.style.transform = '';
      vImg.style.opacity = '';
      mode = 'grid';
    } else if (mode === 'grid') { // 再按一次关画廊
      closeGrid();
    }
  });

  function closeTop() {
    if (cfg && cfg.single) {            // 从「最近」单张开进来：退出就回原页面，不落到画廊网格
      closeGrid();
      return;
    }
    if (mode === 'viewer' || mode === 'grid') {
      try { history.back(); return; } catch (e) { /* noop */ }
    }
    closeGrid();
  }

  function closeGrid() {
    viewEl.hidden = true;
    vImg.src = '';
    vImg.style.transform = '';
    vImg.style.opacity = '';
    root.hidden = true;
    root.style.display = 'none';
    document.body.style.overflow = '';
    mode = null;
    try { if (typeof cfg.onClose === 'function') cfg.onClose(); } catch (e) { /* noop */ }
  }

  /* ---------------------------------------------------------------- 渲染 */

  function entries() {
    var out = [];
    all.forEach(function (e) { out.push(e); });
    // 按出图时间倒序；同一单内按索引
    out.sort(function (a, b) {
      return (b.job.created || 0) - (a.job.created || 0) || a.im.index - b.im.index;
    });
    return out;
  }

  function visible() {
    var items = entries();
    return filter ? items.filter(function (e) { return e.album === filter; }) : items;
  }

  function collect(jobs) {
    all = [];
    byKey = {};
    (jobs || []).forEach(function (j) {
      if (!j || j.status !== 'done') return;
      var imgs = (j.images || []).slice().sort(function (a, b) { return a.index - b.index; });
      if (!imgs.length) return;
      // 一采草稿不单独占格子；只显示成品，草稿挂在条目上供大图页切
      var drafts = imgs.filter(function (im) { return im.role === 'draft'; });
      var finals = imgs.filter(function (im) {
        return !im.role || im.role === 'final' || im.role === 'k2real' || im.role === 'k2second';
      });
      var show = finals.length ? finals : imgs;
      show.forEach(function (im, i) {
        var item = { job: j, im: im, draft: drafts[i] || drafts[0] || null,
                     kind: kindOf(j), album: j.album || kindOf(j) };
        all.push(item);
        byKey[j.id + ':' + im.index] = item;
      });
    });
  }

  function render(keepScroll) {
    // 默认回顶（切分类时应该回顶）；删除/切换选择模式时传 true 保持当前滚动位置
    var keep = keepScroll && listEl ? listEl.scrollTop : 0;
    var items = entries();
    var n = { '': items.length };
    var order = [];
    items.forEach(function (e) {
      var a = e.album || '其他';
      if (n[a] === undefined) { n[a] = 0; order.push(a); }
      n[a]++;
    });
    var ICONS = { 'Anima': '🎲 ', 'V6': '🧩 ', 'MJ 4.5': '🎨 ', 'MOSS 一采': '🌿 ', '巨构': '🏛 ',
                  'Krea2 动漫': '🖌 ', '漫转真': '🧿 ', '二采': '🎞 ', '同人四组': '👥 ',
                  'H3 视频': '🎬 ', '放大': '🔍 ', '视频': '📹 ', '其他': '' };
    var pref = ['Anima', 'MJ 4.5', 'MOSS 一采', '巨构', 'Krea2 动漫', '漫转真', '二采', '同人四组',
                'H3 视频', '放大', '视频', '其他'];
    order.sort(function (a, b) {
      var ia = pref.indexOf(a); if (ia < 0) ia = pref.length;
      var ib = pref.indexOf(b); if (ib < 0) ib = pref.length;
      return ia - ib;
    });
    var SHORT = { 'MOSS 一采': 'MOSS', 'MJ 4.5': 'MJ', '同人四组': '同人', '漫转真': '漫转', 'V6': 'V6',
                  'Krea2 动漫': '动漫', 'H3 视频': 'H3' };
    var chips = [['', '全部']].concat(order.map(function (a) {
      return [a, ICONS[a] + (SHORT[a] || a)];
    }));
    barEl.innerHTML = chips.map(function (c) {
      return '<button class="gal-chip' + (filter === c[0] ? ' on' : '') + '" type="button" data-k="' + c[0] + '">' +
        c[1] + '<i>' + n[c[0]] + '</i></button>';
    }).join('');

    var sel = visible();
    root.querySelector('.gal-count').textContent = sel.length ? sel.length + ' 张' : '';

    if (!sel.length) {
      listEl.innerHTML = '<p class="gal-empty">' +
        (items.length ? '这个分类还没有图' : '还没有出过图') + '</p>';
      return;
    }

    var html = '', last = '', cnt = 0;
    sel.forEach(function (e) {
      var day = groupLabel(e.job.created);
      if (day !== last) {
        if (last) html += '</div>';
        cnt = sel.filter(function (x) { return groupLabel(x.job.created) === day; }).length;
        html += '<div class="gal-day">' + esc(day) + '<i>' + cnt + '</i></div><div class="gal-grid">';
        last = day;
      }
      var key = e.job.id + ':' + e.im.index;
      var _isVid = isVideoItem(e.im);
      html += '<button class="gal-item' + (selMap[key] ? ' picked' : '') + (_isVid ? ' is-video' : '') + '" type="button" data-key="' + esc(key) + '">' +
        '<img loading="lazy" decoding="async" alt="" src="' + esc(tok(e.im.thumb + (e.im.thumb.indexOf('?') < 0 ? '?' : '&') + 'w=260')) + '">' +
        (_isVid ? '<span class="gal-vplay">▶</span>' : '') +
        (e.kind === 'mj' ? '<span class="gal-dot mj"></span>' : '<span class="gal-dot anima"></span>') +
        (selMode ? '<span class="gal-check">' + (selMap[key] ? '✓' : '') + '</span>' : '') +
        '</button>';
    });
    if (last) html += '</div>';
    listEl.innerHTML = html;
    listEl.scrollTop = keep;
  }

  function groupLabel(ts) {
    var d = new Date((ts || 0) * 1000);
    var now = new Date();
    var today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    var that = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    var diff = Math.round((today - that) / 86400000);
    if (diff === 0) return '今天';
    if (diff === 1) return '昨天';
    if (diff < 7) return '本周';
    if (diff < 30) return (d.getMonth() + 1) + '月';
    return d.getFullYear() + '年';
  }

  /* ---------------------------------------------------------------- 大图 */


  /* ---------------------------------------------------------------- 漫转真 */
  var k2Timer = null;

  function k2Els() {
    return {
      ov: root.querySelector('.gal-k2ov'),
      stat: root.querySelector('.gal-k2stat'),
      img: root.querySelector('.gal-k2img'),
      btns: root.querySelector('.gal-k2btns'),
      save: root.querySelector('.gal-k2save'),
      x: root.querySelector('.gal-k2x')
    };
  }

  function startSame() {
    var it = currentItem();
    if (!it) return;
    var im = shownImage(it) || it.im;
    var q = [];
    if (cfg && cfg.token) q.push('k=' + encodeURIComponent(cfg.token));
    q.push('job=' + encodeURIComponent(it.job.id));
    q.push('idx=' + encodeURIComponent(im.index));
    if (im.filename) q.push('fn=' + encodeURIComponent(im.filename));
    if (im.subfolder) q.push('sub=' + encodeURIComponent(im.subfolder));
    if (im.type) q.push('type=' + encodeURIComponent(im.type));
    try { closeGrid(); } catch (e) { /* noop */ }
    location.href = '/same?' + q.join('&');
  }

  function startUpscale() {
    var it = currentItem();
    if (!it) return;
    var im = shownImage(it) || it.im;
    var q = [];
    if (cfg && cfg.token) q.push('k=' + encodeURIComponent(cfg.token));
    if (isVideoItem(im)) {
      q.push('pick=' + encodeURIComponent(im.filename || ''));
      try { closeGrid(); } catch (e) { /* noop */ }
      location.href = '/video?' + q.join('&');
      return;
    }
    q.push('pick=' + encodeURIComponent(it.job.id + ':' + im.index));
    try { closeGrid(); } catch (e) { /* noop */ }
    location.href = '/upscale?' + q.join('&');
  }

  function startSecond() {
    var it = currentItem();
    if (!it) return;
    var im = shownImage(it) || it.im;
    var q = [];
    if (cfg && cfg.token) q.push('k=' + encodeURIComponent(cfg.token));
    q.push('act=second');
    q.push('job=' + encodeURIComponent(it.job.id));
    q.push('idx=' + encodeURIComponent(im.index));
    if (im.filename) q.push('fn=' + encodeURIComponent(im.filename));
    if (im.subfolder) q.push('sub=' + encodeURIComponent(im.subfolder));
    if (im.type) q.push('type=' + encodeURIComponent(im.type));
    try { closeGrid(); } catch (e) { /* noop */ }
    location.href = '/k2?' + q.join('&');
  }

  function startK2() {
    var it = currentItem();
    if (!it) return;
    var im = shownImage(it) || it.im;
    // 不在当前页跑，直接切到漫转页，把源图带过去
    var q = [];
    if (cfg && cfg.token) q.push('k=' + encodeURIComponent(cfg.token));
    q.push('job=' + encodeURIComponent(it.job.id));
    q.push('idx=' + encodeURIComponent(im.index));
    if (im.filename) q.push('fn=' + encodeURIComponent(im.filename));
    if (im.subfolder) q.push('sub=' + encodeURIComponent(im.subfolder));
    if (im.type) q.push('type=' + encodeURIComponent(im.type));
    var u = '/k2' + (q.length ? '?' + q.join('&') : '');
    try { closeGrid(); } catch (e) { /* noop */ }
    location.href = u;
  }

  function bindK2Overlay() {
    var e = k2Els();
    if (!e.ov || e.ov.__bound) return;
    e.ov.__bound = true;
    e.x.addEventListener('click', function () {
      clearInterval(k2Timer);
      e.ov.hidden = true;
    });
    e.save.addEventListener('click', function () {
      if (!e.img.src) return;
      var url = e.img.src;
      var ua = navigator.userAgent || '';
      if (ua.indexOf('AnimaApp') >= 0) {
        var a = document.createElement('a');
        a.href = url; a.rel = 'noopener';
        document.body.appendChild(a); a.click();
        setTimeout(function () { a.remove(); }, 2000);
        toast('正在保存到相册…');
        return;
      }
      fetch(url).then(function (r) { return r.blob(); }).then(function (b) {
        var u = URL.createObjectURL(b);
        var a = document.createElement('a');
        a.href = u; a.download = 'k2real.png';
        document.body.appendChild(a); a.click();
        setTimeout(function () { a.remove(); URL.revokeObjectURL(u); }, 3000);
        toast('已保存 k2real.png');
      }).catch(function () { window.open(url, '_blank'); });
    });
  }

  function openViewer(item) {
    if (!item) return;
    viewItems = visible();
    viewIdx = -1;
    var key = item.job.id + ':' + item.im.index;
    for (var i = 0; i < viewItems.length; i++) {
      if (viewItems[i].job.id + ':' + viewItems[i].im.index === key) { viewIdx = i; break; }
    }
    if (viewIdx < 0) { viewItems = [item]; viewIdx = 0; }
    showDraft = false;
    viewEl.hidden = false;
    mode = 'viewer';
    vImg.style.transition = 'none';
    vImg.style.transform = 'translateX(0)';
    showAt(viewIdx);
    pushState();
  }

  function preload(i) {
    var it = viewItems[i];
    if (!it) return;
    var _vim = it.im;
    var _vu = _vim.view ? (_vim.view + (_vim.view.indexOf('?') >= 0 ? '&' : '?') + 'w=2560') : _vim.full;
    var u = tok(_vu);
    if (!u) return;
    var im = new Image();
    im.src = u;
  }

  function isVideoItem(im) {
    return !!(im && /\.(mp4|webm|mov|mkv)$/i.test(String(im.filename || '')));
  }

  function shownImage(item) {
    return (showDraft && item && item.draft) ? item.draft : (item ? item.im : null);
  }

  function syncMeta(item) {
    var im = shownImage(item) || item.im;
    resetZoom();
    vTitle.textContent = titleOf(item.job) + ' · ' + timeLabel(item.job.created) +
      (showDraft && item.draft ? ' · 一采' : '');
    var dlUrl = String(im.full).indexOf('?') >= 0 ? im.full + '&dl=1' : im.full + '?dl=1';
    // 视频走 /api/job/{id}/video/{i}，那边认 dl=1 或 filename=1
    if (isVideoItem(im)) dlUrl = dlUrl.replace(/&dl=1|\?dl=1/, '&filename=1');
    vSave.href = tok(dlUrl);
    // 不能让 <a download> 接管：安卓 WebView 不支持 download 属性，
    // 改用服务端 Content-Disposition: attachment 触发 DownloadListener。
    vSave.removeAttribute('download');
    var ptxt = imagePrompt(item.job, im) || '（这条没有提示词）';
    if (item.job && item.job.seed) ptxt += '\n\nseed: ' + item.job.seed;
    if (item.job && item.job.elapsed) ptxt += '\n⏱ 生成耗时 ' + Number(item.job.elapsed).toFixed(1) + ' 秒';
    vPrompt.textContent = ptxt;
    vPrompt.classList.remove('open');
    if (vPromptMore) {
      vPromptMore.textContent = '展开全部';
      vPromptMore.hidden = (ptxt || '').length < 90;
    }
    vPos.textContent = (viewIdx + 1) + ' / ' + viewItems.length;
    vToMj.hidden = !(item.kind === 'anima' && typeof cfg.api === 'function' && typeof cfg.goMj === 'function');
    if (vRedraw) vRedraw.hidden = !(typeof cfg.api === 'function' && typeof cfg.goMj === 'function');
    if (vDraft) {
      vDraft.hidden = !item.draft;
      vDraft.textContent = (showDraft && item.draft) ? '成品' : '一采';
    }
    if (sheetEl) sheetEl.hidden = true;
    vToMj.disabled = false;
    vToMj.textContent = '转 MJ';
  }

  function toast(msg) {
    if (!vToast) return;
    vToast.textContent = msg;
    vToast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { vToast.hidden = true; }, 2200);
  }

  function currentItem() {
    return viewIdx >= 0 && viewIdx < viewItems.length ? viewItems[viewIdx] : null;
  }

  function copyPrompt() {
    var it = currentItem();
    if (!it) return;
    var txt = imagePrompt(it.job, it.im);
    if (!txt) { toast('这条没有提示词'); return; }
    var ok = function () { toast('提示词已复制'); };
    var fallback = function () {
      // 局域网是 http，不是安全上下文，navigator.clipboard 直接没有；
      // 用 textarea + execCommand 兜底，WebView 里也能用
      try {
        var ta = document.createElement('textarea');
        ta.value = txt;
        ta.setAttribute('readonly', '');
        ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
        document.body.appendChild(ta);
        ta.select();
        ta.setSelectionRange(0, txt.length);
        var done = document.execCommand('copy');
        ta.remove();
        if (done) { ok(); return; }
      } catch (e) { /* noop */ }
      // 最后兜底：把提示词展开选中，让用户长按复制
      vPrompt.classList.add('open');
      if (vPromptMore) { vPromptMore.textContent = '收起'; }
      try {
        var rng = document.createRange();
        rng.selectNodeContents(vPrompt);
        var sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(rng);
      } catch (e) { /* noop */ }
      toast('已选中提示词，长按复制');
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(ok, fallback);
    } else {
      fallback();
    }
  }

  function toMj() {
    var it = currentItem();
    if (!it || typeof cfg.api !== 'function') return;
    if (it.kind !== 'anima') { toast('这张已经是 MJ 出的图，不用再转'); return; }
    vToMj.disabled = true;
    vToMj.textContent = '转 MJ 中…';
    sheetHint && sheetHint('');
    var job = it.job, im = it.im;
    Promise.resolve(cfg.api('/api/mj/from-image', {
      method: 'POST',
      body: JSON.stringify({
        job_id: job.id,
        index: im.index,
        filename: im.filename,
        subfolder: im.subfolder || '',
        type: im.type || 'output',
        model: localStorage.getItem('mj_model') || '',
        look: localStorage.getItem('mj_look') || ''
      })
    })).then(function (r) {
      var used = r && r.job
        ? [(r.job.model_label || ''), (r.job.look_label || '')].filter(Boolean).join(' · ')
        : '';
      if (location.pathname === '/mj') {
        closeGrid();
        toast('已提交 MJ' + (used ? '（' + used + '）' : '') + '，进度看顶部');
        try { if (typeof cfg.onChange === 'function') cfg.onChange(); } catch (e) {}
        try { window.scrollTo({ top: 0, behavior: 'smooth' }); } catch (e) { window.scrollTo(0, 0); }
      } else {
        toast('已提交 MJ' + (used ? '（' + used + '）' : '') + '，跳转中…');
        setTimeout(function () { if (cfg.goMj) cfg.goMj(); }, 700);
      }
    }).catch(function (e) {
      toast('转 MJ 失败：' + ((e && e.message) || e));
      vToMj.disabled = false;
    vToMj.textContent = '转 MJ';
    });
  }

  function bindAgeChips() {
    var wrap = root.querySelector('.gal-age-wrap');
    if (!wrap) return;
    var inp = wrap.querySelector('.gal-chain-age');
    Array.prototype.forEach.call(wrap.querySelectorAll('.gal-age-chip'), function (btn) {
      btn.addEventListener('click', function (e) {
        e.preventDefault();
        var v = btn.dataset.age;
        if (inp) inp.value = v;
        Array.prototype.forEach.call(wrap.querySelectorAll('.gal-age-chip'), function (x) {
          x.classList.toggle('on', x === btn);
        });
      });
    });
    if (inp) {
      inp.addEventListener('input', function () {
        var v = String(inp.value || '');
        Array.prototype.forEach.call(wrap.querySelectorAll('.gal-age-chip'), function (x) {
          x.classList.toggle('on', x.dataset.age === v);
        });
      });
    }
  }

  function bindViewerActions() {
  if (vOrig) {
    vOrig.addEventListener('click', function () {
      hiRes = !hiRes;
      vOrig.classList.toggle('on', hiRes);
      vOrig.textContent = hiRes ? '高清' : '原图';
      toast(hiRes ? '已切到原图（加载会慢一点）' : '已切回压缩图');
      showAt(viewIdx);
    });
  }

  function saveCurrent() {
    var it = currentItem();
    if (!it) return;
    var im = shownImage(it) || it.im;
    var base = String(im.full);
    var url = base + (base.indexOf('?') >= 0 ? '&' : '?') + 'dl=1';
    var full = tok(url);
    var isVid = isVideoItem(im);
    var fname = 'anima_' + it.job.id + '_' + im.index + (isVid ? '.mp4' : '.png');
    var ua = navigator.userAgent || '';
    var isApp = ua.indexOf('AnimaApp') >= 0;
    if (isApp) {
      // APK 的 WebView 只认「跳到 /api/job/.../img/...」这一下，
      // 由 shouldOverrideUrlLoading 抓走存进相册；blob download 在 WebView 里没反应
      var a0 = document.createElement('a');
      a0.href = full;
      a0.setAttribute('data-fname', fname);
      a0.rel = 'noopener';
      document.body.appendChild(a0);
      a0.click();
      setTimeout(function () { a0.remove(); }, 2000);
      toast('正在保存到相册…');
      return;
    }
    // 浏览器/外网：fetch→blob，失败再退回直接打开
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
        // 退路：直接打开原图，让系统下载器接
        window.open(full, '_blank');
        toast('已打开原图，长按可保存');
      });
  }

  if (vSave) {
    vSave.addEventListener('click', function (e) {
      e.preventDefault();
      saveCurrent();
    });
  }
  }

  function showAt(i) {
    if (!viewItems.length) return;
    i = Math.max(0, Math.min(viewItems.length - 1, i));
    var item = viewItems[i];
    if (!item) return;
    viewIdx = i;
    syncMeta(item);

    var _im = shownImage(item) || item.im;
    if (isVideoItem(_im) && vVideo) {
      var vurl = tok(_im.full);
      vImg.style.display = 'none';
      vImg.src = '';
      vVideo.hidden = false;
      vVideo.style.display = '';
      if (vVideo.getAttribute('src') !== vurl) vVideo.setAttribute('src', vurl);
      // 一定要带声音：之前模板里带 muted，手机上看视频完全没声
      vVideo.muted = false;
      vVideo.volume = 1;
      try {
        var pr = vVideo.play();
        if (pr && pr.catch) pr.catch(function () {});
      } catch (e) {}
      preload(i - 1);
      preload(i + 1);
      return;
    }
    if (vVideo) {
      try { vVideo.pause(); } catch (e) {}
      vVideo.hidden = true;
      vVideo.style.display = 'none';
      vVideo.removeAttribute('src');
      vVideo.load();
    }
    vImg.style.display = '';
    var _v = hiRes ? _im.full
      : (_im.view ? (_im.view + (_im.view.indexOf('?') >= 0 ? '&' : '?') + 'w=2560') : _im.full);
    var url = tok(_v);
    var seq = ++loadSeq;
    vImg.style.opacity = '0';
    var pre = new Image();
    pre.onload = pre.onerror = function () {
      if (seq !== loadSeq) return;
      vImg.src = url;
      vImg.style.opacity = '1';
    };
    pre.src = url;

    preload(i - 1);
    preload(i + 1);
  }

  function step(dir, animate) {
    if (mode !== 'viewer' || viewIdx < 0) return;
    showDraft = false;   // 换图就回到成品
    var target = viewIdx + dir;
    if (target < 0 || target >= viewItems.length) return;
    var w = vArea.clientWidth || 360;
    if (!animate) { showAt(target); return; }
    var now = Date.now();
    if (now < stepLockUntil) return;
    stepLockUntil = now + 380;
    vImg.style.transition = 'transform .2s ease, opacity .2s ease';
    vImg.style.transform = 'translateX(' + (dir * -w * 0.9) + 'px)';
    vImg.style.opacity = '0';
    setTimeout(function () {
      vImg.style.transition = 'none';
      vImg.style.transform = 'translateX(' + (dir * w * 0.35) + 'px)';
      showAt(target);
      vImg.style.opacity = '0';
      requestAnimationFrame(function () {
        vImg.style.transition = 'transform .22s ease, opacity .18s ease';
        vImg.style.transform = 'translateX(0)';
      });
    }, 170);
  }

  /* ---------------------------------------------------------------- 手势 */

  function pointOf(e) {
    if (e.touches && e.touches.length) return { x: e.touches[0].clientX, y: e.touches[0].clientY };
    if (e.changedTouches && e.changedTouches.length) return { x: e.changedTouches[0].clientX, y: e.changedTouches[0].clientY };
    return { x: e.clientX, y: e.clientY };
  }

  function onDown(e) {
    if (mode !== 'viewer' || viewEl.hidden) return;
    if (e.target && e.target.closest && e.target.closest('.gal-nav')) return;
    if (e.button != null && e.button !== 0) return;
    var p = pointOf(e);

    // 多指：捏合缩放
    if (e.pointerId != null) {
      pointers[e.pointerId] = { x: p.x, y: p.y };
      var ids = Object.keys(pointers);
      if (ids.length === 2) {
        startPinch();
        drag = null;
        return;
      }
    }
    var now = Date.now();
    // 双击放大 / 还原
    if (now - lastTap.t < 320 && Math.abs(p.x - lastTap.x) < 30 && Math.abs(p.y - lastTap.y) < 30) {
      toggleZoom(p.x, p.y);
      lastTap.t = 0;
      drag = null;
      return;
    }
    lastTap = { t: now, x: p.x, y: p.y };
    drag = { x: p.x, y: p.y, dx: 0, active: false, id: e.pointerId, t: now, px: panX, py: panY };
  }

  function onMove(e) {
    if (mode !== 'viewer') return;
    if (e.pointerId != null && pointers[e.pointerId]) {
      var pp = pointOf(e);
      pointers[e.pointerId] = { x: pp.x, y: pp.y };
    }
    if (pinch) {
      if (e.cancelable) e.preventDefault();
      movePinch();
      return;
    }
    if (!drag) return;
    if (drag.id != null && e.pointerId != null && e.pointerId !== drag.id) return;
    var p = pointOf(e);
    var dx = p.x - drag.x, dy = p.y - drag.y;

    // 放大状态：拖动时平移，不切换
    if (zoomScale > 1) {
      if (!drag.active) {
        if (Math.abs(dx) < 6 && Math.abs(dy) < 6) return;
        drag.active = true;
        try { if (e.pointerId != null) vArea.setPointerCapture(e.pointerId); } catch (_) { /* noop */ }
        vImg.style.transition = 'none';
      }
      if (e.cancelable) e.preventDefault();
      panX = drag.px + dx;
      panY = drag.py + dy;
      clampPan();
      vImg.style.transform = 'translate(' + panX + 'px,' + panY + 'px) scale(' + zoomScale + ')';
      return;
    }

    if (!drag.active) {
      if (Math.abs(dx) < 8) return;
      if (Math.abs(dx) <= Math.abs(dy)) return;   // 竖着划就交给页面滚动
      drag.active = true;
      try { if (e.pointerId != null) vArea.setPointerCapture(e.pointerId); } catch (_) { /* noop */ }
      vImg.style.transition = 'none';
    }
    if (e.cancelable) e.preventDefault();
    var atStart = viewIdx <= 0 && dx > 0;
    var atEnd = viewIdx >= viewItems.length - 1 && dx < 0;
    var move = (atStart || atEnd) ? dx * 0.25 : dx;   // 到头了给点阻尼
    drag.dx = move;
    vImg.style.transform = 'translateX(' + move + 'px)';
    vImg.style.opacity = String(Math.max(0.4, 1 - Math.abs(move) / 460));
  }

  function onUp(e) {
    if (e && e.pointerId != null) {
      delete pointers[e.pointerId];
      if (pinch && Object.keys(pointers).length < 2) {
        pinch = null;
        clampPan();
        vImg.style.transition = 'transform .16s ease';
        if (zoomScale <= 1.02) resetZoom();
      }
    }
    if (!drag) return;
    var d = drag;
    drag = null;
    if (!d.active) return;
    if (zoomScale > 1) return;   // 放大时松手不切图
    var w = vArea.clientWidth || 360;
    var threshold = Math.min(96, w * 0.2);
    var far = Math.abs(d.dx) > threshold;
    var dir = d.dx < 0 ? 1 : -1;
    var canGo = viewIdx + dir >= 0 && viewIdx + dir < viewItems.length;

    if (far && canGo) {
      step(dir, true);
      return;
    }
    vImg.style.transition = 'transform .18s ease, opacity .18s ease';
    vImg.style.transform = 'translateX(0)';
    vImg.style.opacity = '1';
  }

  /* ---------------------------------------------------------------- 放大 */

  function startPinch() {
    var ids = Object.keys(pointers);
    if (ids.length < 2) return;
    var a = pointers[ids[0]], b = pointers[ids[1]];
    var r = vArea.getBoundingClientRect();
    var cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    pinch = {
      d0: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)),
      m0x: (a.x + b.x) / 2 - cx,
      m0y: (a.y + b.y) / 2 - cy,
      s0: zoomScale,
      px0: panX,
      py0: panY,
    };
    vImg.style.transition = 'none';
    vArea.classList.add('zoomed');
  }

  function movePinch() {
    if (!pinch) return;
    var ids = Object.keys(pointers);
    if (ids.length < 2) return;
    var a = pointers[ids[0]], b = pointers[ids[1]];
    var r = vArea.getBoundingClientRect();
    var cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    var d1 = Math.max(1, Math.hypot(a.x - b.x, a.y - b.y));
    var m1x = (a.x + b.x) / 2 - cx;
    var m1y = (a.y + b.y) / 2 - cy;
    var s1 = Math.max(1, Math.min(6, pinch.s0 * (d1 / pinch.d0)));
    var k = s1 / pinch.s0;
    zoomScale = s1;
    if (s1 <= 1.001) { panX = 0; panY = 0; }
    else {
      panX = m1x - (pinch.m0x - pinch.px0) * k;
      panY = m1y - (pinch.m0y - pinch.py0) * k;
    }
    clampPan();
    vImg.style.transform = 'translate(' + panX + 'px,' + panY + 'px) scale(' + zoomScale + ')';
  }

  function clampPan() {
    var r = vArea.getBoundingClientRect();
    var mx = r.width * (zoomScale - 1) / 2;
    var my = r.height * (zoomScale - 1) / 2;
    panX = Math.max(-mx, Math.min(mx, panX));
    panY = Math.max(-my, Math.min(my, panY));
  }

  function resetZoom() {
    zoomScale = 1;
    panX = 0;
    panY = 0;
    if (vImg) {
      vImg.style.transition = 'transform .16s ease';
      vImg.style.transform = '';
    }
    if (vArea) vArea.classList.remove('zoomed');
  }

  function toggleZoom(clientX, clientY) {
    if (zoomScale > 1) { resetZoom(); return; }
    var r = vArea.getBoundingClientRect();
    zoomScale = 2.4;
    panX = -((clientX - (r.left + r.width / 2)) * (zoomScale - 1));
    panY = -((clientY - (r.top + r.height / 2)) * (zoomScale - 1));
    clampPan();
    vImg.style.transition = 'transform .18s ease';
    vImg.style.transform = 'translate(' + panX + 'px,' + panY + 'px) scale(' + zoomScale + ')';
    vArea.classList.add('zoomed');
    toast('已放大 · 双击还原');
  }

  function syncUpscaleUI() {
    var on = !!(sheetOn && sheetOn.checked);
    if (sheetScale) sheetScale.disabled = !on;
    if (sheetMode) sheetMode.disabled = !on;
  }

  function applyPreset(name) {
    var dnEl = root.querySelector('.gal-chain-denoise');
    var psEl = root.querySelector('.gal-chain-pose');
    if (name === 'opt' || name === 'light' || name === 'heavy') {
      var dn = name === 'light' ? 0.40 : name === 'heavy' ? 0.70 : 0.55;
      if (dnEl) dnEl.value = String(dn);
      if (psEl) psEl.value = '0.85';
      sheetHint('已套用：幅度 ' + dn + ' · 锁结构 0.85');
      return;
    }
    if (name === 'seedclear') {
      if (sheetSeed) sheetSeed.value = '';
      localStorage.removeItem('mj_seed');
      toast('种子已清空，下次随机');
      return;
    }
    if (name === 'a2' || name === 'a3') {
      // A2：0.68 + 锁姿态 0.6（保衣服细节 + 姿势，日常首选）
      // A3：0.80 不锁姿态（更接近纯文生图的 MJ 味，姿势会飘）
      var dn = name === 'a2' ? '0.68' : '0.80';
      var pose = name === 'a2';
      sheetNum.value = dn;
      if (sheetPose) sheetPose.checked = pose;
      if (sheetPoseStrength) sheetPoseStrength.value = '0.6';
      if (sheetSteps) sheetSteps.value = '8';
      if (sheetReal) {
        sheetReal.checked = true;
        localStorage.setItem('mj_redraw_look', 'real');
      }
      syncUpscaleUI();
      toast((name === 'a2' ? 'A2 MJ味' : 'A3 不锁') + '：幅度 ' + dn + ' · '
        + (pose ? '锁姿态 0.6' : '不锁姿态') + ' · 真实脸 · 放大不动');
      return;
    }
    if (name === 'loose') {
      sheetNum.value = '0.45';
      if (sheetOn) sheetOn.checked = true;
      if (sheetScale) sheetScale.value = '1.5';
      if (sheetSteps) sheetSteps.value = '12';
      if (sheetMode) sheetMode.value = 'latent';
      toast('发挥：幅度 0.45 · 1.5× latent · 12 步');
    } else if (name === 'esrgan') {
      sheetNum.value = '0.45';
      if (sheetOn) sheetOn.checked = true;
      if (sheetScale) sheetScale.value = '1.5';
      if (sheetSteps) sheetSteps.value = '8';
      if (sheetMode) sheetMode.value = 'model:RealESRGAN_x2plus.pth';
      toast('超分：幅度 0.45 · RealESRGAN x2 → 1.5× · 8 步');
    } else if (name === 'pixel') {
      sheetNum.value = '0.45';
      if (sheetOn) sheetOn.checked = true;
      if (sheetScale) sheetScale.value = '1.5';
      if (sheetSteps) sheetSteps.value = '8';
      if (sheetMode) sheetMode.value = 'pixel';
      toast('像素放大：幅度 0.45 · 1.5× bicubic · 8 步');
    } else {
      sheetNum.value = '0.45';
      if (sheetOn) sheetOn.checked = false;
      if (sheetScale) sheetScale.value = '1.5';
      if (sheetSteps) sheetSteps.value = '8';
      if (sheetMode) sheetMode.value = 'pixel';
      toast('忠实：幅度 0.45 · 不放大 · 8 步');
    }
    syncUpscaleUI();
  }

  function loadPresets() {
    if (!sheetPlist || typeof cfg.api !== 'function') return;
    presetItems = [];
    Promise.resolve(cfg.api('/api/presets')).then(function (d) {
      var html = '<option value="">预设 / 历史…</option>';
      (d.presets || []).forEach(function (p) {
        presetItems.push(p.prompt);
        html += '<option value="' + (presetItems.length - 1) + '">★ ' + esc(p.name) + '</option>';
      });
      (d.recent || []).forEach(function (p) {
        presetItems.push(p);
        html += '<option value="' + (presetItems.length - 1) + '">· ' +
          esc(String(p).replace(/\s+/g, ' ').slice(0, 22)) + '…</option>';
      });
      sheetPlist.innerHTML = html;
    }).catch(function () {
      sheetPlist.innerHTML = '<option value="">预设 / 历史…</option>';
    });
  }

  /* ---------------------------------------------------------------- 对话框
     原生 confirm()/prompt() 在 App 的 WebView 里不弹窗（WebChromeClient 默认 onJsConfirm 返回 false），
     所以自己画一个，返回 Promise<boolean> / Promise<string|null>。样式内联，不依赖 CSS 文件。 */
  function askBox(opts) {
    return new Promise(function (resolve) {
      var wrap = document.createElement('div');
      wrap.style.cssText = 'position:fixed;inset:0;z-index:80;display:flex;align-items:center;'
        + 'justify-content:center;padding:24px;background:rgba(0,0,0,.55)';
      var card = document.createElement('div');
      card.style.cssText = 'width:100%;max-width:320px;padding:18px;border-radius:16px;'
        + 'background:#1c1c26;border:1px solid rgba(255,255,255,.12);'
        + 'box-shadow:0 12px 40px rgba(0,0,0,.5);font-family:inherit;color:#ececf2';
      var msg = document.createElement('p');
      msg.style.cssText = 'margin:0 0 14px;font-size:var(--fs-md);line-height:1.55;white-space:pre-wrap';
      msg.textContent = opts.message || '';
      card.appendChild(msg);

      var inp = null;
      if (opts.input) {
        inp = document.createElement('input');
        inp.type = 'text';
        inp.value = opts.value || '';
        inp.style.cssText = 'width:100%;box-sizing:border-box;margin:0 0 14px;padding:11px 12px;'
          + 'border-radius:10px;border:1px solid rgba(255,255,255,.16);background:rgba(255,255,255,.06);'
          + 'color:inherit;font-size:var(--fs-base);font-family:inherit;outline:none';
        card.appendChild(inp);
      }

      var row = document.createElement('div');
      row.style.cssText = 'display:flex;gap:10px;margin-top:4px';
      var no = document.createElement('button');
      no.type = 'button';
      no.textContent = '取消';
      no.style.cssText = 'flex:1;height:44px;border-radius:12px;border:1px solid rgba(255,255,255,.16);'
        + 'background:transparent;color:#ececf2;font-size:var(--fs-md);font-family:inherit';
      var yes = document.createElement('button');
      yes.type = 'button';
      yes.textContent = opts.ok || '确定';
      yes.style.cssText = 'flex:1;height:44px;border-radius:12px;border:0;color:#fff;font-size:var(--fs-md);'
        + 'font-weight:700;font-family:inherit;background:linear-gradient(100deg,#ff5c8a,#ff9d5c)';
      row.appendChild(no); row.appendChild(yes);
      card.appendChild(row);
      wrap.appendChild(card);

      function done(val) {
        if (wrap.parentNode) wrap.parentNode.removeChild(wrap);
        resolve(val);
      }
      no.onclick = function () { done(opts.input ? null : false); };
      yes.onclick = function () { done(opts.input ? ((inp.value || '').trim() || null) : true); };
      wrap.onclick = function (e) { if (e.target === wrap) done(opts.input ? null : false); };
      document.body.appendChild(wrap);
      if (inp) { inp.focus(); inp.select(); }
    });
  }

  function askConfirm(msg, okLabel) { return askBox({ message: msg, ok: okLabel || '确定' }); }
  function askText(msg, value) { return askBox({ message: msg, input: true, value: value, ok: '保存' }); }

  function savePreset() {
    var txt = (sheetText.value || '').trim();
    if (!txt) { toast('提示词是空的'); return; }
    askText('预设名字', '我的风格').then(function (name) {
      if (!name) return;
      Promise.resolve(cfg.api('/api/presets', {
        method: 'POST', body: JSON.stringify({ name: name, prompt: txt })
      })).then(function () {
        toast('已存为预设：' + name);
        loadPresets();
      }).catch(function (e) { toast('保存失败：' + ((e && e.message) || e)); });
    });
  }

  function useSourcePrompt() {
    var it = currentItem();
    if (!it) return;
    sheetText.value = imagePrompt(it.job, it.im) || '';
    toast('已填入原图提示词');
  }

  /* ---------------------------------------------------------------- 选择 / 删除 */

  function setSelMode(on) {
    selMode = !!on;
    selMap = {};
    if (vSelBtn) {
      vSelBtn.textContent = selMode ? '完成' : '选择';
      vSelBtn.classList.toggle('on', selMode);
    }
    if (selBar) selBar.hidden = !selMode;
    if (root) root.classList.toggle('selecting', selMode);
    updateSelCount();
    render(true);   // 保持滚动位置：滚到中间按「选择」不该弹回顶部
  }

  function togglePick(item, el) {
    var key = item.job.id + ':' + item.im.index;
    if (selMap[key]) delete selMap[key];
    else selMap[key] = item;
    if (el) el.classList.toggle('picked', !!selMap[key]);
    updateSelCount();
  }

  function updateSelCount() {
    if (!selCount) return;
    var n = Object.keys(selMap).length;
    selCount.textContent = '已选 ' + n + ' 张';
    if (selDel) selDel.disabled = (n === 0);
  }

  function reload() {
    if (typeof cfg.fetch !== 'function') return Promise.resolve();
    return Promise.resolve(cfg.fetch()).then(function (d) {
      collect((d && d.jobs) || []);
      render(true);
    }).catch(function () { /* noop */ });
  }

  function deleteItems(list, fromViewer) {
    if (!list || !list.length) return;
    var n = list.length;
    askConfirm('删除 ' + n + ' 张图？文件会从硬盘删掉，不能恢复', '删除').then(function (ok) {
      if (!ok) return;
      doDelete(list, fromViewer);
    });
  }

  function doDelete(list, fromViewer) {
    Promise.resolve(cfg.api('/api/gallery/delete', {
      method: 'POST',
      body: JSON.stringify({ items: list })
    })).then(function (r) {
      var dn = (r && r.deleted) || 0, fl = (r && r.failed) || 0;
      toast('已删除 ' + dn + ' 张' + (fl ? '，' + fl + ' 张没删掉（文件占用）' : ''));
      selMap = {};
      updateSelCount();
      // 通知宿主页面刷新它的列表（最近/结果区），否则那里还挂着已删的图、序号也乱了
      if (dn && typeof cfg.onChange === 'function') {
        try { cfg.onChange(); } catch (e) {}
      }
      if (fromViewer) {
        viewEl.hidden = true;
        vImg.src = '';
        mode = 'grid';
        setSelMode(false);
        reload();
      } else {
        reload();
      }
    }).catch(function (e) {
      toast('删除失败：' + ((e && e.message) || e));
    });
  }

  function sheetHint(msg) {    if (!sheetMsg) return;
    sheetMsg.textContent = msg || '';
    sheetMsg.hidden = !msg;
  }

  function openRedraw() {
    var it = currentItem();
    if (!it) return;
    // 默认填上一次真正提交过的提示词；没有才用骨架
    var lastPrompt = '';
    try { lastPrompt = localStorage.getItem('anima_redraw_prompt') || ''; } catch (e) {}
    sheetText.value = lastPrompt.trim() ? lastPrompt : SKELETON;
    if (sheetPlist) sheetPlist.selectedIndex = 0;
    loadPresets();
    if (sheetNum) sheetNum.value = localStorage.getItem('mj_chain_denoise') || '0.70';
    if (sheetScale) sheetScale.value = localStorage.getItem('mj_upscale') || '1.5';
    if (sheetOn) sheetOn.checked = localStorage.getItem('mj_upscale_on') === '1';
    if (sheetPose) sheetPose.checked = localStorage.getItem('mj_pose') === '1';
    var chPos = root.querySelector('.gal-chain-pose');
    if (chPos) chPos.value = localStorage.getItem('mj_chain_pose') || '0.85';
    if (sheetMode) sheetMode.value = localStorage.getItem('mj_mode') || 'pixel';
    if (sheetSteps) sheetSteps.value = localStorage.getItem('mj_steps') || '8';
    if (sheetSeed) sheetSeed.value = localStorage.getItem('mj_seed') || '';
    syncUpscaleUI();
    try {
      var savedMats = JSON.parse(localStorage.getItem('mj_materials') || '[]');
      matSel = {};
      (savedMats || []).forEach(function (id) { matSel[id] = true; });
    } catch (e) { matSel = {}; }
    if (matAutoEl) {
      matAutoEl.checked = localStorage.getItem('mj_auto_material') !== '0';
      matAutoEl.dispatchEvent(new Event('change'));
    }
    loadMaterials();
    renderMaterials();
    refreshMatPreview();
    // 重绘默认走「真实脸」：美颜模式会把脸往动漫方向拉（实测），要美颜自己取消勾选
    if (sheetReal) {
      sheetReal.checked = localStorage.getItem('mj_redraw_look') !== 'beauty';
      sheetReal.onchange = function () {
        localStorage.setItem('mj_redraw_look', sheetReal.checked ? 'real' : 'beauty');
      };
    }
    sheetEl.hidden = false;
    sheetHint('');
    // 自动读图 + 真人脸：每次打开都用当前图重新描述，避免沿用上一次的错误提示词
    var v2 = root.querySelector('.gal-sheet-pvision2');
    var _curTxt = (sheetText && sheetText.value || '').trim();
    // 已经有一整段描述（>120 字）就不再自动重读，免得每次打开都等半天
    if (v2 && _curTxt.length < 120) {
      setTimeout(function () { try { describeSource(true); } catch (e) {} }, 300);
    }
    // 默认不聚焦输入框：一聚焦 WebView 就弹软键盘，挡住半个面板。要改再点一下即可。
    try { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); } catch (e) {}
  }

  function startMask() {
    if (!maskEl) return;
    closeMatPick();
    matRect = null;
    if (vRectEl) { vRectEl.style.display = 'none'; }
    maskEl.hidden = false;
  }

  function endMask() {
    if (maskEl) maskEl.hidden = true;
  }

  function maskPos(e) {
    var r = maskEl.getBoundingClientRect();
    var t = (e.touches && e.touches[0]) || e;
    return { x: Math.min(Math.max(t.clientX - r.left, 0), r.width),
             y: Math.min(Math.max(t.clientY - r.top, 0), r.height),
             w: r.width, h: r.height, r: r };
  }

  function maskDown(e) {
    if (!maskEl || maskEl.hidden) return;
    e.preventDefault(); e.stopPropagation();
    var p = maskPos(e);
    maskDrag = { x0: p.x, y0: p.y };
    if (vRectEl) {
      vRectEl.style.display = 'block';
      vRectEl.style.left = p.x + 'px'; vRectEl.style.top = p.y + 'px';
      vRectEl.style.width = '0px'; vRectEl.style.height = '0px';
    }
  }

  function maskMove(e) {
    if (!maskDrag) return;
    e.preventDefault(); e.stopPropagation();
    var p = maskPos(e);
    var x = Math.min(maskDrag.x0, p.x), y = Math.min(maskDrag.y0, p.y);
    var w = Math.abs(p.x - maskDrag.x0), h = Math.abs(p.y - maskDrag.y0);
    if (vRectEl) {
      vRectEl.style.left = x + 'px'; vRectEl.style.top = y + 'px';
      vRectEl.style.width = w + 'px'; vRectEl.style.height = h + 'px';
    }
    maskDrag.x = x; maskDrag.y = y; maskDrag.w = w; maskDrag.h = h;
    maskDrag.boxW = p.w; maskDrag.boxH = p.h;
  }

  function maskUp(e) {
    if (!maskDrag) return;
    if (e && e.stopPropagation) { e.preventDefault(); e.stopPropagation(); }
    var d = maskDrag; maskDrag = null;
    endMask();
    if (d.w > 8 && d.h > 8 && d.boxW > 0) {
      // 相对整块大图区归一化（服务端按整张图裁）
      matRect = { x: +(d.x / d.boxW).toFixed(4), y: +(d.y / d.boxH).toFixed(4),
                  w: +(d.w / d.boxW).toFixed(4), h: +(d.h / d.boxH).toFixed(4) };
    }
    openMatPick();
  }

  function uploadMaterial(file) {
    if (!file || !matPickEl) return;
    var go = function (name) {
      var grid = matPickEl.querySelector('.gal-matpick-grid');
      if (grid) grid.innerHTML = '<span class="gal-hint">上传中，随后会写材质描述…</span>';
      doUpload(file, name);
    };
    if (typeof askText === 'function') {
      askText('材质名字', '上传材质').then(function (n) {
        go((n || '上传材质').trim().slice(0, 20));
      }).catch(function () { go('上传材质'); });
    } else {
      go('上传材质');
    }
  }

  function doUpload(file, name) {
    var fd = new FormData();
    fd.append('file', file);
    fd.append('name', name || '上传材质');
    var upUrl = (typeof cfg.withToken === 'function') ? cfg.withToken('/api/materials/upload') : '/api/materials/upload';
    fetch(upUrl, { method: 'POST', body: fd })
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || r.status); return j; }); })
      .then(function (j) {
        var it = j.item;
        if (it && matItems.every(function (x) { return x.id !== it.id; })) matItems.push(it);
        loadMaterialsAgain();
        toast('已加入材质库：' + ((it && it.name) || ''));
      })
      .catch(function (e) {
        toast('上传失败：' + ((e && e.message) || e));
        loadMaterialsAgain();
      });
  }

  function loadMaterialsAgain() {
    if (typeof cfg.api !== 'function') return;
    cfg.api('/api/materials').then(function (r) {
      matItems = (r && r.items) || [];
      renderMaterials();
      openMatPick();
    }).catch(function () {});
  }

  function refreshMatPreview() {
    var el = root.querySelector('.gal-mat-preview');
    if (!el) return;
    if (!autoMat) { el.textContent = ''; return; }
    var txt = (sheetText && sheetText.value || '').trim();
    if (!txt) { el.textContent = ''; return; }
    var url = '/api/material/match?q=' + encodeURIComponent(txt.slice(0, 200));
    (cfg.api ? cfg.api(url) : Promise.reject()).then(function (r) {
      var items = (r && r.items) || [];
      if (!items.length) { el.textContent = '自动材质：无匹配'; return; }
      el.innerHTML = '自动材质：<b>' + esc(items.map(function (x) { return x.name; }).join(' + ')) + '</b>'
        + '<span class="gal-mat-preview-text">' + esc(items[0].text || '') + '</span>';
    }).catch(function () { el.textContent = ''; });
  }

  function renderMatGrid(q) {
    var grid = matPickEl.querySelector('.gal-matpick-grid');
    var kw = String(q || '').trim().toLowerCase();
    var withImg = matItems.filter(function (it) {
      if (!it.image) return false;
      if (!kw) return true;
      return (String(it.name || '') + ' ' + String(it.text || '')).toLowerCase().indexOf(kw) >= 0;
    });
    var order = [], bucket = {};
    withImg.forEach(function (it) {
      var g = it.group || 'fabric';
      if (!bucket[g]) { bucket[g] = []; order.push(g); }
      bucket[g].push(it);
    });
    var base = ['fabric', 'leather', 'metal', 'hosiery'];
    order.sort(function (a, b) {
      var ia = base.indexOf(a), ib = base.indexOf(b);
      if (ia < 0) ia = 99; if (ib < 0) ib = 99;
      return ia - ib;
    });
    var LABELS = { fabric: '织物', leather: '皮革 / 乳胶', metal: '配饰', hosiery: '袜类' };
    var html = order.map(function (g) {
      var label = LABELS[g] || g.replace(/^系列·/, '');
      var head = '<div class="gal-matpick-sec">' + esc(label) + '</div>';
      var cells = bucket[g].map(function (it) {
        return '<button type="button" class="gal-matpick-item" data-m="' + esc(it.id) + '">' +
          '<img loading="lazy" src="/api/material/img/' + encodeURIComponent(it.id) + '?s=400" alt="">' +
          '<span>' + esc(it.name) + '</span></button>';
      }).join('');
      return head + cells;
    }).join('');
    if (!html) html = '<span class="gal-hint">没有匹配的材质</span>';
    grid.innerHTML = (kw ? '' : autoCellHtml()) + html;
  }

  function autoCellHtml() {
    return '<button type="button" class="gal-matpick-item gal-matpick-auto" data-m="">' +
      '<span class="gal-matpick-auto-box">自动<small>按提示词</small></span>' +
      '<span>自动选择</span></button>';
  }

  function openMatPick() {
    if (!matPickEl) return;
    renderMatGrid('');
    var search = matPickEl.querySelector('.gal-matpick-search');
    if (search) search.value = '';
    var maskBtn = matPickEl.querySelector('.gal-mat-mask');
    if (maskBtn) {
      maskBtn.classList.toggle('on', !!matRect);
      maskBtn.textContent = matRect ? '已框选 · 重框' : '框选区域';
    }
    matPickEl.hidden = false;
  }

  function closeMatPick() {
    if (matPickEl) matPickEl.hidden = true;
  }

  function applyMaterial(id) {
    var it = currentItem();
    if (!it || typeof cfg.api !== 'function') return;
    var grid = matPickEl.querySelector('.gal-matpick-grid');
    var label = '换材质中…（Qwen-Edit 双图，约 2 分钟）';
    if (grid) grid.innerHTML = '<span class="gal-hint">' + label + '</span>';
    cfg.api('/api/material/apply', {
      method: 'POST',
      body: JSON.stringify({ job_id: it.job.id, index: it.im.index, material: id || '',
        prompt: (sheetText && sheetText.value || '').trim(),
        rect: matRect || null })
    }).then(function (r) {
      var jid = r && r.job && r.job.id;
      if (!jid) throw new Error('没拿到任务号');
      // 后台任务：轮询到完成再跳
      var t0 = Date.now();
      var tick = function () {
        return cfg.api('/api/job/' + jid).then(function (j) {
          var sec = Math.round((Date.now() - t0) / 1000);
          if (j.status === 'done') {
            closeMatPick();
            sheetEl.hidden = true;
            toast('已换材质，在画廊顶部');
            return reload().then(function () { jumpTo(jid + ':1'); });
          }
          if (j.status === 'error') throw new Error(j.error || '失败');
          if (grid) grid.innerHTML = '<span class="gal-hint">' + label + ' ' + sec + 's</span>';
          if (sec > 600) throw new Error('超时');
          return new Promise(function (res) { setTimeout(res, 2500); }).then(tick);
        });
      };
      return tick();
    }).catch(function (e) {
      openMatPick();
      toast('换材质失败：' + ((e && e.message) || e));
    });
  }

  function loadMaterials() {
    if (matItems.length || typeof cfg.api !== 'function' || !matEl) return;
    cfg.api('/api/materials').then(function (r) {
      matItems = (r && r.items) || [];
      renderMaterials();
    }).catch(function () {
      if (matEl) matEl.innerHTML = '<span class="gal-hint">材质库读取失败</span>';
    });
  }

  function renderMaterials() {
    if (!matEl) return;
    var selCount = Object.keys(matSel).filter(function (k) { return matSel[k]; }).length;
    var cnt = root.querySelector('.gal-mats-count');
    if (cnt) cnt.textContent = selCount ? '已选 ' + selCount : '';
    matEl.innerHTML = matItems.map(function (it) {
      var on = !!matSel[it.id];
      return '<button type="button" class="gal-mat' + (on ? ' on' : '') + '" data-m="' +
        esc(it.id) + '" title="' + esc(it.note || '') + '">' + esc(it.name) + '</button>';
    }).join('');
  }

  function toggleMaterial(id, btn) {
    matSel[id] = !matSel[id];
    try { localStorage.setItem('mj_materials', JSON.stringify(Object.keys(matSel).filter(function (k) { return matSel[k]; }))); } catch (e) {}
    // 只改被点的这颗，避免整排重建把连点丢掉
    if (btn) btn.classList.toggle('on', !!matSel[id]);
    var cnt = root.querySelector('.gal-mats-count');
    if (cnt) {
      var n = Object.keys(matSel).filter(function (k) { return matSel[k]; }).length;
      cnt.textContent = n ? '已选 ' + n : '';
    }
  }

  function selectedMaterials() {
    return Object.keys(matSel).filter(function (k) { return matSel[k]; });
  }

  var FACE_TAIL = '\n改成：脸换成真实亚洲女性的脸，年轻成年、约 25 岁上下，眼睛偏小、双眼皮自然、'
    + '鼻梁有高度、嘴唇偏薄，皮肤有毛孔、哑光不油亮、不要磨皮\n风格：真人摄影，35mm，自然光，胶片颗粒';

  function describeSource(faceMode) {
    var it = currentItem();
    if (!it || typeof cfg.api !== 'function') return;
    var old = sheetText.value;
    sheetHint(faceMode ? '视觉读图 + 套真人脸，约 10–30 秒…' : '视觉模型读图中，约 10–30 秒…');
    var btn = faceMode ? sheetVision2 : sheetVision;
    if (btn) { btn.disabled = true; btn.textContent = '识别中…'; }
    var _go = root.querySelector('.gal-sheet-go');
    // 只加提示，不禁用：读图慢的时候用户应该能直接用已有提示词开跑
    if (_go) _go.textContent = '读图中…（也可直接开始）';
    function _restoreGo() {
      if (!_go) return;
      _go.disabled = false;
      _go.textContent = '开始重绘';
    }
    cfg.api('/api/mj/describe', {
      method: 'POST',
      body: JSON.stringify({ job_id: it.job.id, index: it.im.index,
        filename: it.im.filename, subfolder: it.im.subfolder || '',
        type: it.im.type || 'output' })
    }).then(function (r) {
      if (r && r.text) {
        var txt = r.text;
        if (faceMode) {
          txt = txt.replace(/\s+$/, '') + FACE_TAIL;
          if (sheetReal) {
            sheetReal.checked = true;
            localStorage.setItem('mj_redraw_look', 'real');
          }
        }
        sheetText.value = txt;
        try { localStorage.setItem('anima_redraw_prompt', txt); } catch (e) {}
        sheetHint(faceMode
          ? '已填入：视觉描述 + 真人脸（' + (r.chars || r.text.length) + ' 字描述），真实脸已勾上'
          : '已填入视觉描述（' + (r.chars || r.text.length) + ' 字），可再补「改成」');
      } else {
        sheetHint('没拿到描述');
      }
    }).catch(function (e) {
      sheetText.value = old;
      sheetHint('视觉描述失败：' + ((e && e.message) || e));
    }).finally(function () {
      _restoreGo();
      if (btn) {
        btn.disabled = false;
        btn.textContent = faceMode ? '读图+真脸' : '视觉描述';
      }
    });
  }

  function doRedraw() {
    var it = currentItem();
    if (!it || typeof cfg.api !== 'function') return;
    var txt = (sheetText.value || '').trim();
    if (!txt) { sheetHint('提示词不能为空'); return; }
    // 骨架没填（只有「保留：」「改成：」两行空着）就别提交：模型会收到无意义文本
    var body = txt.replace(/保留：|改成：|风格：/g, '').replace(/真人摄影|冷蓝底|暖金高光|湿光皮肤|，|\+|。/g, '').trim();
    if (body.length < 4) {
      sheetHint('先把「保留」和「改成」填上，或者点「用原图提示词」');
      try { sheetText.focus(); } catch (e) { /* noop */ }
      return;
    }
    sheetHint('');
    try { localStorage.setItem('anima_redraw_prompt', txt); } catch (e) {}   // 记住这次用的，下次默认带出来
    var dn = parseFloat(sheetNum.value);
    if (!(dn > 0)) dn = 0.45;
    dn = Math.max(0.15, Math.min(0.85, dn));
    localStorage.setItem('mj_denoise', String(dn));
    var sc = parseFloat(sheetScale ? sheetScale.value : 1);
    if (!(sc >= 1)) sc = 1;
    sc = Math.max(1, Math.min(2, sc));
    localStorage.setItem('mj_upscale', String(sc));
    var stp = parseInt(sheetSteps ? sheetSteps.value : 8, 10);
    if (!(stp >= 4)) stp = 8;
    stp = Math.max(4, Math.min(40, stp));
    localStorage.setItem('mj_steps', String(stp));
    var mode = sheetMode ? sheetMode.value : 'pixel';
    var upscaleOn = !!(sheetOn && sheetOn.checked);
    localStorage.setItem('mj_mode', mode);
    localStorage.setItem('mj_upscale_on', upscaleOn ? '1' : '0');
    var modelName = (upscaleOn && mode.indexOf('model:') === 0) ? mode.slice(6) : '';
    var latUp = (upscaleOn && mode === 'latent') ? sc : 1;
    var imgUp = (upscaleOn && (mode === 'pixel' || modelName)) ? sc : 1;
    var poseOn = !!(sheetPose && sheetPose.checked);
    var poseStr = parseFloat(sheetPoseStrength ? sheetPoseStrength.value : 0.85);
    if (!(poseStr >= 0)) poseStr = 0.85;
    poseStr = Math.max(0, Math.min(1.5, poseStr));
    localStorage.setItem('mj_pose', poseOn ? '1' : '0');
    localStorage.setItem('mj_pose_strength', String(poseStr));
    var seedVal = sheetSeed ? String(sheetSeed.value || '').trim() : '';
    if (seedVal && !isNaN(Number(seedVal))) localStorage.setItem('mj_seed', seedVal);
    else { seedVal = ''; localStorage.removeItem('mj_seed'); }
    sheetGo.disabled = true;
    sheetGo.textContent = '开始重绘';
    Promise.resolve(cfg.api('/api/mj/redraw', {
      method: 'POST',
      body: JSON.stringify({
        job_id: it.job.id,
        index: it.im.index,
        filename: it.im.filename,
        subfolder: it.im.subfolder || '',
        type: it.im.type || 'output',
        prompt: txt,
        denoise: dn,
        upscale: latUp,
        img_scale: imgUp,
        img_method: 'bicubic',
        upscale_model: modelName || null,
        upscale_on: upscaleOn,
        pose_lock: poseOn,
        pose_strength: poseStr,
        seed: seedVal ? Number(seedVal) : null,
        krea_steps: stp,
        model: localStorage.getItem('mj_model') || '',
        look: localStorage.getItem('mj_redraw_look') === 'beauty' ? 'beauty' : 'real',
        materials: autoMat ? [] : selectedMaterials(),
        auto_material: autoMat,
        engine: localStorage.getItem('mj_redraw_engine') || 'moss2',
        refine: !!(root.querySelector('.gal-h3-refine') && root.querySelector('.gal-h3-refine').checked),
        chain_denoise: (function () {
          var el = root.querySelector('.gal-chain-denoise');
          var v = el ? parseFloat(el.value) : NaN;
          return isNaN(v) ? 0.55 : v;
        })(),
        chain_pose: (function () {
          var el = root.querySelector('.gal-chain-pose');
          var v = el ? parseFloat(el.value) : NaN;
          return isNaN(v) ? 0.85 : v;
        })(),
        age_hint: (function () {
          var el = root.querySelector('.gal-chain-age');
          var v = el ? parseInt(el.value, 10) : NaN;
          return isNaN(v) ? 0 : v;
        })(),
        moss_loras: (function () {
          var el = root.querySelector('.gal-chain-realmoss');
          return (el && el.checked)
            ? [['Moss-RealismEnhancer-V1.safetensors', 0.8]] : [];
        })(),
        moss_steps: (function () {
          var el = root.querySelector('.gal-chain-steps');
          var v = el ? parseInt(el.value, 10) : NaN;
          return isNaN(v) ? 12 : v;
        })(),
        final_mp: (function () {
          var el = root.querySelector('.gal-chain-edge');
          var v = el ? parseFloat(el.value) : NaN;
          return isNaN(v) ? 3 : v;
        })(),
      })
    })).then(function () {
      sheetEl.hidden = true;
      // 已经在 MJ 页就不用再跳（同 URL 跳转会像没反应），改成刷新列表 + 滚到进度
      if (location.pathname === '/mj') {
        // 同页：关掉画廊/大图，露出 MJ 页的进度
        closeGrid();
        toast('已提交重绘（' + dn + ' · ' + stp + ' 步），进度看顶部');
        try { if (typeof cfg.onChange === 'function') cfg.onChange(); } catch (e) {}
        try { window.scrollTo({ top: 0, behavior: 'smooth' }); } catch (e) { window.scrollTo(0, 0); }
      } else {
        toast('已提交重绘（' + dn + ' · ' + sc + '× · ' + stp + ' 步），跳转中…');
        setTimeout(function () { if (cfg.goMj) cfg.goMj(); }, 700);
      }
    }).catch(function (e) {
      toast('重绘失败：' + ((e && e.message) || e));
    }).then(function () {
      sheetGo.disabled = false;
    sheetGo.textContent = '开始重绘';
    });
  }

  document.addEventListener('keydown', function (e) {
    if (mode !== 'viewer' || !root || root.hidden) return;
    if (e.key === 'ArrowLeft') { e.preventDefault(); step(-1, true); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); step(1, true); }
    else if (e.key === 'Escape') { e.preventDefault(); closeTop(); }
  });

  /* ---------------------------------------------------------------- 入口 */

  function galSpec() {
    try { return new URLSearchParams(location.search).get('gal') || ''; } catch (e) { return ''; }
  }

  /** ?gal=jobid:index 或 jobid:filename — 定位到某张图。删除会让同一任务里的图重新编号，索引会漂；文件名不会，所以优先用文件名。 */
  function jumpTo(spec) {
    if (!spec) return false;
    var bits = String(spec).split(':');
    var jid = bits[0];
    var key = bits.slice(1).join(':');
    var byName = !/^\d+$/.test(key);
    var idx = parseInt(key || '1', 10);
    var hit = null;
    for (var i = 0; i < all.length; i++) {
      var it = all[i];
      if (it.job.id !== jid) continue;
      if (byName ? it.im.filename === key : it.im.index === idx) { hit = it; break; }
    }
    if (!hit) return false;
    viewItems = visible();
    viewIdx = viewItems.indexOf(hit);
    if (viewIdx < 0) { viewItems = [hit]; viewIdx = 0; }
    openViewer(hit);
    return true;
  }

  function open(opts) {
    var spec = (opts && opts.spec) || galSpec();
    // 壳子版：画廊一律走网页（原生画廊已回退），AnimaNative 桥不再使用
    cfg = opts || {};
    ensure();
    if (!root.hidden) return;
    root.style.display = '';
    root.hidden = false;
    document.body.style.overflow = 'hidden';
    mode = cfg.single ? 'viewer' : 'grid';
    pushState();
    listEl.innerHTML = '<p class="gal-empty">加载中…</p>';
    var p;
    try {
      p = cfg.fetch ? cfg.fetch() : Promise.resolve({ jobs: [] });
    } catch (e) {
      p = Promise.reject(e);
    }
    Promise.resolve(p).then(function (d) {
      collect((d && d.jobs) || []);
      render();
      if (spec) {
        if (!jumpTo(spec)) listEl.innerHTML = '<p class="gal-empty">找不到这张图</p>';
      }
    }).catch(function (e) {
      listEl.innerHTML = '<p class="gal-empty">读不到历史：' + esc(e && e.message || e) + '</p>';
    });
  }

  window.AnimaGallery = { open: open, close: closeGrid };
})();
