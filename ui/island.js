/* 学习通作业助手 · 流体玻璃灵动岛
 * 一个位于主区域顶部居中的状态岛，统一承载：状态提示（断线、登录、忙碌、读取失败等）、
 * 弹出通知（原 toast）和空闲轮播（更新时间、最近截止、下次提醒、作答进度）。
 *
 * 动效：空闲时缩回顶边；鼠标靠近顶部时，像粘稠液体一样先从顶边流下来，再向两边铺开，
 * 最后定型成玻璃胶囊（液体本身逐渐变清透，玻璃折射从中心跟着液体宽度露出）。
 * 鼠标移到岛上展开成面板，离开整个面板范围后才收回。有状态或通知时自动流下并保持。
 * 液体用融球滤镜（#island-goo）画；玻璃用 SVG 位移贴图做边缘折射（#island-glass），
 * 不支持时退回普通毛玻璃。所有文字一律用 textContent 写入，不拼接 HTML。 */
(() => {
  'use strict';
  const NS = 'http://www.w3.org/2000/svg';
  const reduced = () => window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
  const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const num = (name, fallback) => { const v = parseFloat(css(name)); return Number.isFinite(v) ? v : fallback; };
  const make = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null && text !== '') n.textContent = text;
    return n;
  };
  const lerp = (a, b, t) => a + (b - a) * t;
  const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
  const smooth = (a, b, x) => { const t = clamp((x - a) / (b - a), 0, 1); return t * t * (3 - 2 * t); };
  const easeIn = t => t * t * (1.6 - 0.6 * t);
  const elastic = t => t <= 0 ? 0 : t >= 1 ? 1 : 1 - Math.pow(2, -9 * t) * Math.cos(t * Math.PI * 2.6);

  const P = {k: 45, edge: 16, disp: 4, frost: 0.6, tint: 0.06, reachX: 320, reachY: 190, tIn: 1.05, tOut: 0.7};
  const TOP = 7, HOLD_MS = 2500;
  let root = null, glass = null, tint = null, measure = null, alertBox = null, mapNode = null;
  let gooSvg = null, gooBody = null, gooLight = null, blobs = [], gooRect = null;
  let glassOn = false, iconFactory = () => document.createElement('span');
  const mapCache = new Map();

  /* ---------- 玻璃材质 ---------- */
  // 圆角矩形的有符号距离场：边缘带内把像素沿法线向内取样，越靠边越强（三次方衰减）。
  function glassMap(w, h, r) {
    w = Math.max(2, Math.round(w)); h = Math.max(2, Math.round(h)); r = Math.min(r, h / 2, w / 2);
    const key = w + 'x' + h + 'x' + Math.round(r) + 'x' + P.edge;
    if (mapCache.has(key)) return {url: mapCache.get(key), w, h};
    const cv = document.createElement('canvas');
    cv.width = w; cv.height = h;
    const ctx = cv.getContext('2d'), img = ctx.createImageData(w, h), D = img.data;
    const cx = w / 2, cy = h / 2, B = P.edge;
    for (let j = 0; j < h; j++) {
      for (let i = 0; i < w; i++) {
        const px = i + 0.5 - cx, py = j + 0.5 - cy;
        const qx = Math.abs(px) - (w / 2 - r), qy = Math.abs(py) - (h / 2 - r);
        const d = -(Math.hypot(Math.max(qx, 0), Math.max(qy, 0)) + Math.min(Math.max(qx, qy), 0) - r);
        let nx = 0, ny = 0, m = 0;
        if (d < B && d > -1) {
          const t = 1 - Math.max(d, 0) / B;
          m = t * t * t;
          if (qx > 0 && qy > 0) { const l = Math.hypot(qx, qy) || 1; nx = qx / l; ny = qy / l; }
          else if (qx > qy) nx = 1; else ny = 1;
          nx *= Math.sign(px) || 1; ny *= Math.sign(py) || 1;
        }
        const k = (j * w + i) * 4;
        D[k] = 128 - nx * m * 127; D[k + 1] = 128 - ny * m * 127; D[k + 2] = 128; D[k + 3] = 255;
      }
    }
    ctx.putImageData(img, 0, 0);
    const url = cv.toDataURL();
    if (mapCache.size > 40) mapCache.delete(mapCache.keys().next().value);
    mapCache.set(key, url);
    return {url, w, h};
  }
  function setupFilter() {
    const f = document.getElementById('island-glass');
    if (!f) return false;
    mapNode = f.querySelector('feImage');
    const disp = f.querySelectorAll('feDisplacementMap');
    if (!mapNode || disp.length < 3) return false;
    disp[0].setAttribute('scale', P.k + P.disp);
    disp[1].setAttribute('scale', P.k);
    disp[2].setAttribute('scale', Math.max(0, P.k - P.disp));
    f.querySelector('feGaussianBlur')?.setAttribute('stdDeviation', P.frost);
    return !!CSS.supports?.('backdrop-filter', 'url(#island-glass)') || !!CSS.supports?.('-webkit-backdrop-filter', 'url(#island-glass)');
  }
  // 形变过程中只拉伸现有贴图；静止后再按实际尺寸生成新贴图。
  function stretchMap(w, h) {
    if (!glassOn || !mapNode) return;
    mapNode.setAttribute('width', w);
    mapNode.setAttribute('height', h);
  }
  function applyMap(w, h, r) {
    if (!glassOn || !mapNode) return;
    const m = glassMap(w, h, r);
    if (mapNode.getAttribute('href') !== m.url) mapNode.setAttribute('href', m.url);
    mapNode.setAttribute('width', m.w);
    mapNode.setAttribute('height', m.h);
  }

  /* ---------- 液体层 ---------- */
  function setupGoo() {
    gooSvg = document.createElementNS(NS, 'svg');
    gooSvg.setAttribute('class', 'island-goo');
    gooSvg.setAttribute('aria-hidden', 'true');
    const g = document.createElementNS(NS, 'g');
    g.setAttribute('filter', 'url(#island-goo)');
    for (let i = 0; i < 9; i++) { const e = document.createElementNS(NS, 'ellipse'); g.append(e); blobs.push(e); }
    gooRect = document.createElementNS(NS, 'rect');
    g.append(gooRect);
    gooSvg.append(g);
    const f = document.getElementById('island-goo');
    gooBody = f?.querySelector('[data-body]') || null;
    gooLight = f?.querySelector('fePointLight') || null;
    return gooSvg;
  }
  function blob(i, cx, cy, rx, ry) {
    const e = blobs[i];
    e.setAttribute('cx', cx.toFixed(1)); e.setAttribute('cy', cy.toFixed(1));
    e.setAttribute('rx', Math.max(0, rx).toFixed(1)); e.setAttribute('ry', Math.max(0, ry).toFixed(1));
  }

  /* ---------- 主循环：时间轴 tl（0 收起 → 1 胶囊）+ 尺寸弹簧 ---------- */
  let tl = 0, want = 0, wantForward = true, time = 0, lastT = 0, rafId = 0, settledFrames = 0;
  const G = {w: 160, h: 38, r: 19, vw: 0, vh: 0, vr: 0};   // 当前尺寸（弹簧）
  let target = {w: 160, h: 38, r: 19};                     // 目标尺寸（由内容测量）
  let near = false, overFace = false, focusOpen = false, touchOpen = false, holdUntil = 0, holdTimer = 0, lastBody = -1;
  let mx = -1, my = -1;

  function isActive() {
    return statuses.length > 0 || queue.length > 0;
  }
  function kick() {
    if (!rafId) { lastT = performance.now(); rafId = requestAnimationFrame(frame); }
  }
  function frame(t) {
    rafId = 0;
    // 时间轴按真实经过的时间推进（掉帧时也按时播完）；弹簧积分用有上限的步长，保持稳定。
    const raw = Math.min(0.25, Math.max(0, (t - lastT) / 1000) || 0.016);
    const dt = Math.min(0.033, raw);
    lastT = t; time += raw;
    const now = Date.now();
    if (isActive()) holdUntil = now + HOLD_MS;
    // 状态结束后停留 2.5 秒；画面静止时循环会停下，所以到点时要再唤醒一次来收回。
    else if (holdUntil > now && !holdTimer) holdTimer = setTimeout(() => { holdTimer = 0; kick(); }, holdUntil - now + 30);
    // sticky：当前显示的内容需要常驻（例如详情页的截止倒计时），不收回顶边。
    const shouldShow = hasContent && (near || overFace || focusOpen || touchOpen || pinned || now < holdUntil || shownSticky);
    if (shouldShow !== !!want) { want = shouldShow ? 1 : 0; wantForward = !!want; }
    if (reduced()) tl = want;
    else tl = clamp(tl + (want ? raw / P.tIn : -raw / P.tOut), 0, 1);
    // 尺寸弹簧：与样稿一致（k=200，c=19），用于内容换宽度和展开成面板。
    for (const [p, v] of [['w', 'vw'], ['h', 'vh'], ['r', 'vr']]) {
      if (reduced()) { G[p] = target[p]; G[v] = 0; continue; }
      G[v] += (-200 * (G[p] - target[p]) - 19 * G[v]) * dt;
      G[p] += G[v] * dt;
    }
    draw();
    updateOver();
    const moving = Math.abs(G.vw) + Math.abs(G.vh) > 0.05 || (tl > 0 && tl < 1);
    if (moving) settledFrames = 0;
    else if (++settledFrames === 3 && tl > 0) applyMap(target.w, target.h, target.r);
    if (tl >= 1 && queue[0] && !(statuses[0]?.spec.block)) startNotifTimer(queue[0]);
    // 画面静止（完全收起或完全展开、尺寸不再变化）且没有需要摆动的液体时停下循环，省电。
    if (moving || settledFrames < 4 || (want && tl < 1) || (!want && tl > 0)) rafId = requestAnimationFrame(frame);
  }
  function draw() {
    const host = root.parentElement;
    const hostW = host.clientWidth;
    const cx = hostW / 2, w = Math.max(40, G.w), h = Math.max(20, G.h), r = clamp(G.r, 6, h / 2);
    const left = cx - w / 2;
    // 由 CSS 负责水平居中（left:50% + 负 margin）：窗口尺寸变化时不依赖 JS 及时更新，也不会撑出横向滚动条。
    Object.assign(root.style, {left: '50%', marginLeft: -w / 2 + 'px', top: TOP + 'px', width: w + 'px', height: h + 'px', borderRadius: r + 'px'});
    root.classList.toggle('live', tl >= 0.97);
    root.classList.toggle('tucked', tl <= 0.02);
    // 液体层与 .main 坐标系对齐：放在岛内部，用负偏移抵消岛的位置。
    // SVG 盒子只有 1×1，液体靠 overflow:visible 画在盒子外，不会撑宽页面。
    gooSvg.style.left = -left + 'px';
    gooSvg.style.top = -TOP + 'px';
    const flowing = !reduced();
    // 收起时顶边仍留一个小凸点（液体的源头），提示岛在这里。
    gooSvg.style.display = flowing && hasContent ? '' : 'none';
    // 融球滤镜（模糊 + 阈值）会让圆形液滴比实际半径"缩"一圈（半径 19 → 有效 18.4），
    // 而胶囊矩形的长边几乎不缩（19 → 19.74）。液滴终点半径取「半高 + 1.25」，
    // 让液滴的有效边缘和定型后的矩形一致，定型时上下边缘不会突然撑开（跳一下）。
    const R = h / 2 + 1.25, mid = TOP + h / 2, half = Math.max(0, w / 2 - h / 2);
    const fall = easeIn(clamp(tl / 0.4, 0, 1));
    const sp = clamp((tl - 0.32) / 0.5, 0, 1);
    const spread = wantForward ? elastic(sp) : smooth(0, 1, sp);
    const settle = smooth(0.72, 1, tl);
    const wob = sp > 0 && sp < 1 ? 1 - settle : 0, sr = Math.min(1, spread), on = sp > 0 ? 1 : 0;
    // 定型时两侧液滴平滑收拢到胶囊两端（不再继续回弹），和玻璃胶囊的边缘对齐。
    const reach = lerp(spread, 1, settle);
    if (flowing && hasContent) {
      blob(0, cx, -6, lerp(9, 30, fall) * (1 - 0.85 * settle), lerp(7, 13, fall) * (1 - 0.8 * settle));
      const dy = lerp(-6, mid, fall), dr = lerp(4, R - 3, fall), s = Math.sin(Math.PI * fall);
      blob(1, cx, dy, Math.min(R, dr * (1 - 0.25 * s) + sr * 3), Math.min(R, dr * (1 + 0.55 * s) + sr * 3));
      blob(2, cx, lerp(-2, dy * 0.55, fall), lerp(3, 7, fall) * (1 - settle), lerp(4, 9, fall) * (1 - settle));
      for (const k of [-1, 1]) {
        const w1 = Math.sin(time * 9 + k) * 2.2 * wob;
        // 中间两对连接液滴：铺开时保持原来的大小（17），定型时长到 R，与矩形边缘对齐。
        const mr = lerp(17, R, settle);
        blob(k < 0 ? 3 : 4, cx + k * reach * half, mid + Math.sin(time * 7 + k * 2) * 1.5 * wob, lerp(6, R, sr) * on + w1, lerp(6, R, sr) * on - w1);
        blob(k < 0 ? 5 : 6, cx + k * reach * half * 0.5, mid, lerp(7, mr, sr) * on, lerp(7, mr, sr) * on + w1 * 0.5);
        blob(k < 0 ? 7 : 8, cx + k * reach * half * 0.78, mid + w1, lerp(5, mr, sr) * on, lerp(5, mr, sr) * on);
      }
      const rw = w * settle;
      gooRect.setAttribute('x', (cx - rw / 2).toFixed(1)); gooRect.setAttribute('y', TOP);
      gooRect.setAttribute('width', Math.max(0, rw).toFixed(1)); gooRect.setAttribute('height', h.toFixed(1));
      gooRect.setAttribute('rx', r.toFixed(1));
      if (gooLight) { gooLight.setAttribute('x', cx - 140); gooLight.setAttribute('y', -90); }
      // 定型时液体本体逐渐变清透（0.34 → 0.12），边缘白线和高光保留：看起来是液体自己变成了玻璃。
      const ba = +lerp(0.34, 0.12, settle).toFixed(3);
      if (gooBody && ba !== lastBody) { lastBody = ba; gooBody.setAttribute('values', `0 0 0 0 1  0 0 0 0 .99  0 0 0 0 .97  0 0 0 ${ba} 0`); }
    }
    // 玻璃从中心跟着液体宽度露出；减少动态效果时直接淡入淡出。
    if (flowing) {
      const ix = Math.max(0, (w - w * settle) / 2);
      const clip = settle > 0 ? `inset(0px ${ix.toFixed(1)}px 0px ${ix.toFixed(1)}px round ${r.toFixed(1)}px)` : 'inset(50%)';
      glass.style.clipPath = clip; tint.style.clipPath = clip;
      glass.style.opacity = tint.style.opacity = '';
    } else {
      glass.style.clipPath = tint.style.clipPath = '';
      glass.style.opacity = String(tl);
    }
    stretchMap(w, h);
    root.style.setProperty('--face-op', smooth(0.86, 1, tl).toFixed(3));
  }

  function shake() {
    if (reduced()) return;
    root.animate([0, -7, 6, -4, 2, 0].map(x => ({translate: x + 'px 0'})), {duration: 460, delay: 240, easing: 'ease-out'});
  }
  function swapContent(node, dir, instant = false) {
    if (instant) {
      // 同一项内容只是数字、文字或进度变了：原地替换，不做淡出淡入，避免闪烁。
      root.querySelectorAll(':scope > .island-ct').forEach(old => { if (!old.classList.contains('leaving')) old.remove(); });
      root.append(node);
      return;
    }
    root.querySelectorAll(':scope > .island-ct').forEach(old => {
      if (old.classList.contains('leaving')) return;
      old.classList.add('leaving');
      if (reduced()) { old.remove(); return; }
      // 旧内容固定在原尺寸淡出，不跟着岛一起被压扁或拉伸。
      const w = old.offsetWidth, h = old.offsetHeight, panel = old.classList.contains('island-panel');
      Object.assign(old.style, {inset: 'auto', left: '50%', top: '0', width: w + 'px', height: h + 'px', marginLeft: -w / 2 + 'px'});
      old.animate([
        {opacity: 1, filter: 'blur(0)', transform: 'none'},
        {opacity: 0, filter: 'blur(6px)', transform: dir === 'up' ? 'translateY(-10px)' : 'scale(.96)'},
      ], {duration: panel ? 130 : 200, easing: 'ease-in', fill: 'forwards'}).finished.then(() => old.remove(), () => old.remove());
    });
    root.append(node);
    if (reduced()) return;
    [...node.children].forEach((n, i) => n.animate([
      {opacity: 0, filter: 'blur(8px)', transform: dir === 'up' ? 'translateY(10px)' : 'scale(.88)'},
      {opacity: 1, filter: 'blur(0)', transform: 'none'},
    ], {duration: 540, delay: 130 + i * 60, easing: 'cubic-bezier(.22,1,.36,1)', fill: 'backwards'}));
  }

  /* ---------- 内容 ---------- */
  function iconChip(spec, large) {
    const chip = make('span', 'island-ic tone-' + (spec.tone || 'neutral') + (large ? ' lg' : '') + (spec.spin ? ' spin' : '') + (spec.iconBare ? ' bare' : ''));
    const ic = typeof spec.icon === 'string' ? iconFactory(spec.icon) : spec.icon;
    if (ic) chip.append(ic);
    return chip;
  }
  function textOrNode(v, cls) {
    if (v === undefined || v === null || v === '') return null;
    // 文字节点每次复制一份：旧内容淡出时仍保留原样，计时器（data-elapsed）也会同步更新所有副本。
    if (v instanceof Node) { const c = v.cloneNode(true); if (cls) c.classList?.add(...cls.split(' ')); return c; }
    return make('span', cls, String(v));
  }
  // 状态角标：颜色取最严重的一条；只有「正在处理」时显示转圈，不显示数字。
  const TONE_RANK = {danger: 4, warn: 3, clay: 2, neutral: 1, ok: 0};
  function badgeInfo(list) {
    if (!list.length) return null;
    let tone = 'neutral';
    for (const s of list) if ((TONE_RANK[s.tone] || 0) > (TONE_RANK[tone] || 0)) tone = s.tone;
    const spinOnly = list.every(s => s.spin);
    return {tone, spinOnly, count: list.length};
  }
  function buildBadge(b, list) {
    const n = make('span', 'island-badge tone-' + b.tone + (b.spinOnly ? ' spin' : ''));
    n.append(iconFactory(b.spinOnly ? 'loader' : b.tone === 'danger' || b.tone === 'warn' ? 'alert' : 'info'));
    if (!b.spinOnly) n.append(make('span', 'island-badge-n', String(b.count)));
    n.setAttribute('aria-hidden', 'true');
    const sr = make('span', 'sr-only', '另有 ' + b.count + ' 条提示：' + list.map(o => [o.title, typeof o.detail === 'string' ? o.detail : '', o.srText || ''].filter(Boolean).join('：')).join('；'));
    return [n, sr];
  }
  function buildRow(spec, extra, others = [], badge = null) {
    const large = !!spec.large;
    const ct = make('div', 'island-ct' + (large ? ' large' : ''));
    ct.append(iconChip(spec, large));
    if (large) {
      const txt = make('span', 'island-txt');
      txt.append(make('span', 'island-title', spec.title));
      const d = textOrNode(spec.detail, 'island-sub');
      if (d) txt.append(d);
      ct.append(txt);
    } else {
      ct.append(make('span', 'island-title', spec.title));
      const d = textOrNode(spec.detail, 'island-sub');
      if (d) ct.append(d);
    }
    const meta = textOrNode(spec.meta, 'island-meta');
    if (meta) ct.append(meta);
    if (spec.actions?.length) {
      const box = make('span', 'island-actions');
      box.append(...spec.actions);
      ct.append(box);
    }
    if (spec.srText) ct.append(make('span', 'sr-only', spec.srText));
    if (extra > 0) {
      ct.append(make('span', 'island-more', '+' + extra));
      // 收进「+N」的状态也写进读屏文字，信息不会因为被折叠而丢失。
      ct.append(make('span', 'sr-only', others.map(o => [o.title, typeof o.detail === 'string' ? o.detail : '', o.srText || ''].filter(Boolean).join('：')).join('；')));
    }
    if (badge) ct.append(...buildBadge(badge.info, badge.list));
    if (spec.close) {
      const x = make('button', 'island-x');
      x.type = 'button';
      x.setAttribute('aria-label', '关闭提示');
      x.append(iconFactory('x'));
      x.onclick = e => { e.stopPropagation(); spec.close(); };
      ct.append(x);
    }
    return ct;
  }
  function buildPanel(spec, others) {
    // panelBare：展开时只显示正文（例如居中的大号倒计时），不加标题行。
    if (spec.panelBare && !others.length) {
      const bare = make('div', 'island-ct island-panel bare');
      const body = spec.panel?.();
      if (body) { body.classList.add('island-body'); bare.append(body); }
      return bare;
    }
    const ct = make('div', 'island-ct island-panel');
    const head = make('div', 'island-head');
    head.append(iconChip(spec, false), make('span', 'island-title', spec.title));
    const meta = textOrNode(spec.meta, 'island-meta');
    if (meta) head.append(meta);
    ct.append(head);
    if (spec.srText) ct.append(make('span', 'sr-only', spec.srText));
    const body = spec.panel?.();
    if (body) { body.classList.add('island-body'); ct.append(body); }
    else if (spec.detail) ct.append(textOrNode(spec.detail, 'island-sub island-body'));
    // panelOwnActions：面板正文里已经放了全部按钮，不再重复列出紧凑态的主按钮。
    if (spec.actions?.length && !spec.panelOwnActions) {
      const box = make('div', 'island-actions');
      box.append(...spec.actions);
      ct.append(box);
    }
    for (const o of others) {
      const row = make('div', 'island-other');
      row.append(iconChip(o, false));
      const txt = make('span', 'island-txt');
      txt.append(make('span', 'island-title', o.title));
      const d = textOrNode(o.detail, 'island-sub');
      if (d) txt.append(d);
      row.append(txt);
      if (o.actions?.length) { const box = make('span', 'island-actions'); box.append(...o.actions); row.append(box); }
      ct.append(row);
    }
    return ct;
  }
  // 统一面板（A 方案）：顶部一行时间，下面每条提示只占一行（色点 + 标题 + 简述），
  // 点一行展开它的详情和按钮。展开过的行记在 openRows 里，状态刷新重绘后仍保持展开。
  const openRows = new Set();
  let panelW = 400;
  function buildStatusRow(item) {
    const spec = item.spec, key = item.key;
    const wrap = make('div', 'island-item tone-' + (spec.tone || 'neutral'));
    const body = spec.panel?.() || null;
    const detailText = typeof spec.detail === 'string' ? spec.detail : '';
    const actions = spec.actions?.length && !spec.panelOwnActions ? spec.actions : [];
    // 没有正文和按钮时，简述就是全部信息：这一行不需要展开。
    const expandable = !!(body || actions.length || spec.close || detailText.length > 14);
    const row = make(expandable ? 'button' : 'div', 'island-row');
    if (expandable) row.type = 'button';
    row.append(make('span', 'island-dot' + (spec.spin ? ' spin' : '')));
    if (spec.spin) row.lastChild.append(iconFactory('loader'));
    row.append(make('span', 'island-title', spec.title));
    const brief = textOrNode(spec.detail, 'island-sub');
    if (brief) row.append(brief);
    const meta = textOrNode(spec.meta, 'island-meta');
    if (meta) row.append(meta);
    wrap.append(row);
    if (spec.srText) wrap.append(make('span', 'sr-only', spec.srText));
    if (!expandable) return wrap;
    row.append(make('span', 'island-chev'));
    row.lastChild.append(iconFactory('chevron'));
    const more = make('div', 'island-more-body');
    if (body) { body.classList.add('island-body'); more.append(body); }
    else if (detailText) more.append(make('div', 'island-body', detailText));
    if (actions.length || spec.close) {
      const box = make('div', 'island-actions island-actions-wrap');
      box.append(...actions);
      if (spec.close) {
        const x = make('button', 'island-btn ghost', '关闭');
        x.type = 'button';
        x.onclick = e => { e.stopPropagation(); spec.close(); };
        box.append(x);
      }
      more.append(box);
    }
    wrap.append(more);
    // 紧急提示默认展开，其余默认收起；用户手动开合后以用户为准。
    // 必须是严格的布尔值：classList.toggle 的第二个参数为 undefined 时会变成「切换」。
    const isOpen = openRows.has(key) || (!openRows.has('!' + key) && (spec.tone === 'danger' || !!spec.block));
    wrap.classList.toggle('open', isOpen);
    row.setAttribute('aria-expanded', String(isOpen));
    row.onclick = e => {
      e.stopPropagation();
      const open = !wrap.classList.contains('open');
      wrap.classList.toggle('open', open);
      row.setAttribute('aria-expanded', String(open));
      openRows.delete(open ? '!' + key : key);
      openRows.add(open ? key : '!' + key);
      relayout();
    };
    return wrap;
  }
  // 行开合后只重新量高度，不重建内容（避免闪烁、保留滚动位置）。
  function relayout() {
    const cur = [...root.querySelectorAll(':scope > .island-ct.unified')].find(n => !n.classList.contains('leaving'));
    if (!cur) return;
    const hostH = root.parentElement?.clientHeight || 600;
    const maxH = Math.max(160, Math.min(560, hostH - 24));
    const h = measureNode(cur.cloneNode(true), panelW).h + 2;
    // 只有内容确实超出最大高度时才允许滚动；否则岛长高的过程中会闪出滚动条。
    cur.classList.toggle('scroll', h > maxH);
    target = {w: panelW, h: clamp(h, 60, maxH), r: 22};
    applyMap(target.w, target.h, target.r);
    kick();
  }
  function buildUnified(idle, items) {
    // 没有任何提示时只剩时间：改成居中的大号倒计时（solo），不用左右分布的单行时间头。
    const solo = !items.length && !!idle?.spec.panel;
    const ct = make('div', 'island-ct island-panel unified' + (solo ? ' solo' : ''));
    if (idle?.spec.panel) {
      const sec = make('div', 'island-time');
      const body = idle.spec.panel();
      if (body) { body.classList.add('island-body'); sec.append(body); }
      ct.append(sec);
    } else if (idlePanel) {
      const head = make('div', 'island-head');
      head.append(iconChip({tone: 'neutral', icon: 'clock'}, false), make('span', 'island-title', idlePanel.title));
      if (idle?.spec.title) head.append(make('span', 'island-meta', idle.spec.title + (idle.spec.detail ? ' · ' + idle.spec.detail : '')));
      ct.append(head);
      const body = idlePanel.build();
      if (body) { body.classList.add('island-body'); ct.append(body); }
    } else if (idle) {
      const head = make('div', 'island-head');
      head.append(iconChip(idle.spec, false), make('span', 'island-title', idle.spec.title));
      const d = textOrNode(idle.spec.detail, 'island-meta');
      if (d) head.append(d);
      ct.append(head);
    }
    if (items.length) {
      const listBox = make('div', 'island-list');
      for (const it of items) listBox.append(buildStatusRow(it));
      ct.append(listBox);
    }
    return ct;
  }
  function maxWidth() {
    // 两侧留白由 CSS 变量 --island-gutter 决定：窄屏时给左侧的「列表」返回按钮让出位置。
    const host = root.parentElement, gutter = parseFloat(getComputedStyle(root).getPropertyValue('--island-gutter')) || 12;
    return Math.max(160, Math.min(460, (host?.clientWidth || 600) - gutter * 2));
  }
  function measureNode(node, width) {
    measure.replaceChildren(node);
    measure.style.width = width ? width + 'px' : '';
    const r = {w: Math.ceil(node.scrollWidth), h: Math.ceil(node.scrollHeight)};
    measure.replaceChildren();
    return r;
  }

  /* ---------- 状态机 ---------- */
  const statusCache = new Map();   // key -> {sig, spec}
  const idleCache = new Map();
  let statuses = [], idles = [], idleIdx = 0, idlePanel = null, hasContent = false, shownSticky = false;
  let queue = [], notifId = 0;
  let hover = false, pinned = false, hoverTimer = 0, shownKey = '', shownIdentity = '', swappedAt = 0;
  const seenStatus = new Set(), seenBlock = new Set();
  let lastPointerType = 'mouse';

  function resolve(list, cache) {
    const seen = new Set(), out = [];
    for (const it of list) {
      if (!it) continue;
      seen.add(it.key);
      let c = cache.get(it.key);
      if (!c || c.sig !== (it.sig || '')) { c = {sig: it.sig || '', spec: it.build(), stamp: Date.now()}; cache.set(it.key, c); }
      out.push({key: it.key, sig: c.sig, spec: c.spec, stamp: c.stamp});
    }
    for (const k of [...cache.keys()]) if (!seen.has(k)) cache.delete(k);
    return out;
  }

  // 平常是小胶囊：主体是时间（详情页倒计时 / 首页最近截止），状态只以角标出现；
  // 悬停、点按或紧急状态刚出现时展开成统一面板：时间 + 全部状态、警告与核对提示。
  // 弹出通知（原 toast）仍短暂占用胶囊，结束后回到时间。
  function render(dir) {
    if (!root) return;
    const blocking = statuses.some(s => s.spec.block);
    const notif = !blocking ? queue[0] || null : null;
    const idle = idles.length ? idles[idleIdx % idles.length] : null;
    if (!notif && !statuses.length && !idle) { hasContent = false; shownSticky = false; root.classList.remove('expanded', 'expandable'); kick(); return; }
    hasContent = true;
    const list = statuses.map(s => s.spec);
    // 带面板且要求直接打开的通知（例如刷新结果）仍以自己的面板出现。
    const notifPanel = notif && notif.spec.panel ? notif : null;
    const canExpand = !!(notifPanel || list.length || idle?.spec.panel || idlePanel);
    const expanded = canExpand && (hover || pinned || !!notifPanel?.spec.open);
    // 收起态：通知 > 时间 > （还没有时间可显示时）第一条状态。
    let compact, compactKey, rest = list;
    if (notif) { compact = notif.spec; compactKey = 'n' + notif.id; }
    else if (idle) { compact = idle.spec; compactKey = 'i:' + idle.key + ':' + idle.stamp; }
    else { compact = {...list[0], large: false}; compactKey = 's:' + statuses[0].key + ':' + statuses[0].stamp; rest = list.slice(1); }
    const statusSig = statuses.map(s => s.key + ':' + s.stamp).join(',');
    const idleSig = idle ? idle.key + ':' + idle.stamp : '';
    let fullKey;
    // 悬停在带面板的通知上时看通知自己的面板；其余情况都展开统一面板。
    if (expanded) fullKey = notifPanel ? 'xn' + notifPanel.id : 'xu:' + idleSig + '|' + statusSig;
    else fullKey = 'c:' + compactKey + '|' + statusSig;
    shownSticky = !!(idle?.spec.sticky);
    if (fullKey === shownKey) { kick(); return; }
    shownKey = fullKey;
    // 只有显示的“是哪一项”变了（新通知、轮播换项、展开/收起）才播放切换动画；
    // 同一项的内容更新（作答进度、刷新进度文字、角标数量）原地替换。
    const identity = expanded ? (notifPanel ? 'xn' + notifPanel.id : 'xu') : compactKey.replace(/:\d+$/, '');
    // 上一次切换动画还没播完（例如切换作业时先收回、紧接着换成新作业的数据）就继续用动画，不把它截断。
    const instant = identity === shownIdentity && performance.now() - swappedAt > 700
      && !!root.querySelector(':scope > .island-ct:not(.leaving)');
    shownIdentity = identity;
    if (!instant) swappedAt = performance.now();
    root.hidden = false;
    root.classList.toggle('expandable', canExpand);
    root.classList.toggle('expanded', expanded);
    const badge = !notif && rest.length ? {info: badgeInfo(rest), list: rest} : null;
    root.dataset.tone = badge ? badge.info.tone : compact.tone || 'neutral';
    let node;
    const hostW = root.parentElement?.clientWidth || 600, hostH = root.parentElement?.clientHeight || 600;
    if (expanded) {
      let w;
      if (fullKey.startsWith('xn')) {
        node = buildPanel(notifPanel.spec, []);
        w = notifPanel.spec.panelWidth || 440;
      } else {
        node = buildUnified(idle, statuses);
        w = list.length ? Math.max(400, ...list.map(s => s.panelWidth || 0)) : idle?.spec.panelWidth || 440;
      }
      w = Math.max(200, Math.min(w, hostW - 24));
      panelW = w;
      // 状态多时面板不超出主区域，超出部分在面板内滚动。
      const maxH = Math.max(160, Math.min(560, hostH - 24));
      // 多留 2px：测量值取整后偶尔比实际少 1px，会凭空出现滚动条。
      const h = measureNode(node, w).h + 2;
      node.classList.toggle('scroll', h > maxH);
      target = {w, h: clamp(h, 60, maxH), r: 22};
    } else {
      node = buildRow(compact, 0, [], badge);
      const m = measureNode(node);
      const large = !!compact.large && !!notif;
      target = {w: Math.max(large ? 260 : 120, Math.min(maxWidth(), m.w + 2)), h: large ? 60 : 38, r: large ? 26 : 19};
    }
    // 收起时直接采用新尺寸，下次流下时液体按内容宽度铺开。
    if (tl <= 0) Object.assign(G, target, {vw: 0, vh: 0, vr: 0});
    // 立刻按最终尺寸准备折射贴图：形变过程中只是平滑拉伸，结束时不再切换贴图（避免闪一下）。
    applyMap(target.w, target.h, target.r);
    swapContent(node, dir, instant);
    if (notif && notif.spec.alert && alertBox) alertBox.textContent = notif.spec.title + (typeof notif.spec.detail === 'string' && notif.spec.detail ? '。' + notif.spec.detail : '');
    kick();
  }
  // 新出现的状态不会自动展开：岛始终保持小胶囊，靠角标颜色提醒，鼠标移上去才展开。
  // 断线这类阻断状态刚出现时抖一下胶囊；需要读屏播报的写进 alert 区域。
  function noteNewStatuses() {
    let jolt = false;
    for (const s of statuses) {
      const id = s.key + ':' + s.stamp;
      if (seenStatus.has(id)) continue;
      seenStatus.add(id);
      if (s.spec.alert && alertBox) alertBox.textContent = s.spec.title + (typeof s.spec.detail === 'string' && s.spec.detail ? '。' + s.spec.detail : '');
      if (s.spec.block && !seenBlock.has(s.key)) { seenBlock.add(s.key); jolt = true; }
    }
    for (const k of [...seenBlock]) if (!statuses.some(s => s.key === k)) seenBlock.delete(k);
    if (seenStatus.size > 200) seenStatus.clear();
    if (jolt) shake();
  }

  /* ---------- 通知 ---------- */
  function startNotifTimer(n) {
    if (n.timer || n.gone || hover) return;
    n.started = Date.now();
    n.timer = setTimeout(() => dismissNotif(n), n.remaining);
  }
  function pauseNotif() {
    const n = queue[0];
    if (!n || !n.timer) return;
    clearTimeout(n.timer); n.timer = 0;
    n.remaining = Math.max(800, n.remaining - (Date.now() - n.started));
  }
  function dismissNotif(n) {
    if (n.gone) return;
    n.gone = true; clearTimeout(n.timer);
    queue = queue.filter(x => x !== n);
    render();
  }
  function notify(opts) {
    const tone = opts.tone === 'error' ? 'danger' : opts.tone === 'warn' ? 'warn' : opts.tone === 'ok' ? 'ok' : 'neutral';
    for (const old of queue) if (old.message === opts.message) { old.gone = true; clearTimeout(old.timer); }
    queue = queue.filter(x => !x.gone);
    const n = {id: ++notifId, message: opts.message, remaining: opts.duration || 3200, timer: 0, started: 0, gone: false};
    const actions = [];
    if (opts.action) {
      const b = make('button', 'island-btn', opts.action.label);
      b.type = 'button';
      b.onclick = e => { e.stopPropagation(); dismissNotif(n); opts.action.onClick(); };
      actions.push(b);
    }
    const closable = tone === 'danger' || tone === 'warn' || !!opts.action;
    n.spec = {
      tone,
      icon: tone === 'danger' ? 'xcircle' : tone === 'warn' ? 'alert' : tone === 'ok' ? 'check' : 'info',
      title: opts.title, detail: opts.detail || '', large: !!opts.detail,
      actions, close: closable ? () => dismissNotif(n) : null, alert: tone === 'danger',
      // 带 panel 且 open 的通知直接以展开的大面板出现
      panel: opts.panel || null, open: !!(opts.panel && opts.open), panelWidth: opts.panelWidth,
    };
    queue.push(n);
    while (queue.length > 3) { const drop = queue.find(x => x !== queue[0]) || queue[0]; drop.gone = true; clearTimeout(drop.timer); queue = queue.filter(x => x !== drop); }
    render();
    return () => dismissNotif(n);
  }

  /* ---------- 交互 ---------- */
  function setHover(on) {
    if (on === hover && !hoverTimer) return;
    clearTimeout(hoverTimer);
    if (on) {
      if (hover) return;
      hoverTimer = setTimeout(() => { hoverTimer = 0; hover = true; pauseNotif(); render(); }, 120);
    } else {
      if (!hover) { hoverTimer = 0; return; }
      hoverTimer = setTimeout(() => { hoverTimer = 0; hover = false; render(); }, 220);
    }
  }
  // 根据鼠标位置判断：是否进入顶部感应区（流下），是否在岛上（展开）。
  // 岛上的判定用当前实际尺寸：展开成面板后，要离开整个面板范围才算离开。
  function onPointer(e) {
    if (e.pointerType === 'touch') return;
    const host = root.parentElement.getBoundingClientRect();
    mx = e.clientX - host.left; my = e.clientY - host.top;
    hostBox = {w: host.width, h: host.height};
    updateOver();
    kick();
  }
  // 每次鼠标移动和每一帧都重新判断：鼠标停在原地、岛自己长到鼠标下面时也能触发展开。
  let hostBox = {w: 0, h: 0};
  function updateOver() {
    if (mx < 0) return;
    const inside = mx >= 0 && my >= 0 && mx <= hostBox.w && my <= hostBox.h;
    near = inside && Math.hypot((mx - hostBox.w / 2) / P.reachX, my / P.reachY) < 1;
    const left = hostBox.w / 2 - G.w / 2, m = 6;
    const over = tl >= 0.97 && mx >= left - m && mx <= left + G.w + m && my >= -m && my <= TOP + G.h + m;
    if (over !== overFace) { overFace = over; setHover(over); }
  }
  function onPointerAway() {
    near = false; overFace = false; mx = my = -1;
    setHover(false);
    kick();
  }
  function onClick(e) {
    if (e.target.closest('button, a, input, select')) return;
    // 鼠标用悬停展开，点击不再「钉住」；钉住只留给没有悬停的触屏。
    if (lastPointerType !== 'touch') return;
    if (!root.classList.contains('expandable')) return;
    pinned = !pinned;
    render();
  }
  // 触屏没有"靠近"：点顶部中间让岛流下，点别处收回。
  function onTouch(e) {
    if (e.pointerType !== 'touch') return;
    if (root.contains(e.target)) return;
    const host = root.parentElement.getBoundingClientRect();
    const x = e.clientX - host.left, y = e.clientY - host.top;
    touchOpen = x >= 0 && y >= 0 && Math.hypot((x - host.width / 2) / P.reachX, y / (P.reachY * 0.5)) < 1;
    if (!touchOpen && pinned) { pinned = false; render(); }
    kick();
  }

  function init(opts = {}) {
    root = document.getElementById('island');
    if (!root) return;
    if (opts.icon) iconFactory = opts.icon;
    P.k = num('--glass-refraction', 45);
    P.edge = num('--glass-edge', 16);
    P.disp = num('--glass-dispersion', 4);
    P.frost = num('--glass-frost', 0.6);
    P.tint = num('--glass-tint', 0.06);
    P.reachX = num('--island-reach-x', 320);
    P.reachY = num('--island-reach-y', 190);
    P.tIn = num('--island-in', 1.05);
    P.tOut = num('--island-out', 0.7);
    root.setAttribute('tabindex', '0');
    root.setAttribute('aria-label', '作业状态');
    glass = make('div', 'island-glass');
    tint = make('div', 'island-tint');
    tint.style.setProperty('--tint-base', String(P.tint));
    root.prepend(glass, tint, setupGoo());
    measure = make('div', 'island-measure');
    measure.setAttribute('aria-hidden', 'true');
    root.parentElement.append(measure);
    alertBox = make('div', 'sr-only');
    alertBox.setAttribute('role', 'alert');
    root.parentElement.append(alertBox);
    glassOn = setupFilter();
    root.classList.toggle('island-flat', !glassOn);
    if (glassOn) glass.style.backdropFilter = 'url(#island-glass)';
    document.addEventListener('pointermove', onPointer, {passive: true});
    document.addEventListener('pointerdown', onTouch, {passive: true});
    document.documentElement.addEventListener('pointerleave', onPointerAway);
    window.addEventListener('blur', onPointerAway);
    root.addEventListener('pointerdown', e => { lastPointerType = e.pointerType || 'mouse'; }, {passive: true});
    root.addEventListener('click', onClick);
    // 只有键盘切进来（:focus-visible）才算悬停；鼠标点过行或按钮后焦点留在岛里，不能让岛一直展开。
    root.addEventListener('focusin', e => { if (!e.target.matches?.(':focus-visible')) return; focusOpen = true; setHover(true); kick(); });
    root.addEventListener('focusout', e => { if (!root.contains(e.relatedTarget)) { focusOpen = false; setHover(false); kick(); } });
    root.addEventListener('keydown', e => { if ((e.key === 'Enter' || e.key === ' ') && e.target === root) { e.preventDefault(); pinned = !pinned; render(); } });
    document.addEventListener('click', e => { if (pinned && !root.contains(e.target)) { pinned = false; render(); } });
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && pinned) { pinned = false; render(); } });
    window.addEventListener('resize', () => { shownKey = ''; render(); });
    // 主区域尺寸变化（例如窄屏下从列表切到详情）时重新排版。
    if (window.ResizeObserver) new ResizeObserver(() => { shownKey = ''; render(); }).observe(root.parentElement);
    setInterval(() => {
      // 只在胶囊完全显示、没有展开时轮播，看不见的时候不切换。
      if (statuses.length || queue.length || hover || pinned || idles.length < 2 || document.hidden || tl < 1) return;
      idleIdx = (idleIdx + 1) % idles.length;
      render('up');
    }, 4000);
    kick();
  }

  // 切换作业时收回：取消钉住、键盘焦点展开和各行的开合记录；鼠标仍在岛上时保持悬停。
  function collapse() {
    pinned = false; focusOpen = false;
    clearTimeout(hoverTimer); hoverTimer = 0;
    hover = overFace;
    openRows.clear();
    if (root?.contains(document.activeElement)) document.activeElement.blur();
    shownKey = '';
    shownIdentity = '';  // 换了一份作业：按新内容播放切换动画
    render();
  }

  window.Island = {
    init,
    notify,
    collapse,
    // items: [{key, sig, build: () => spec}]，按优先级排列。sig 不变时沿用上次构建的内容。
    setStatus(items) {
      statuses = resolve(items, statusCache);
      noteNewStatuses();
      if (!statuses.length) pinned = pinned && !!idlePanel;
      render();
    },
    setIdle(items, panel) {
      idles = resolve(items, idleCache);
      idlePanel = panel || null;
      if (idleIdx >= idles.length) idleIdx = 0;
      if (!statuses.length && !queue.length) render();
    },
  };
})();
