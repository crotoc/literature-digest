/* 新手引导：整屏变灰，只留当前要讲的按钮亮着，旁边一张说明；
 * 点亮着的按钮（真的会执行）或点「下一步」前进。
 * 只在文库页生效；首次进入自动开始一次，之后从导航栏右侧的「❓ 引导」重开。
 * 找不到的目标（比如文库还是空的、没有卡片）自动跳过。 */
(function () {
  var KEY = 'scholarmind.tour.done.v1';
  var $ = function (s) { return document.querySelector(s); };

  function byText(sel, text) {
    var l = document.querySelectorAll(sel);
    for (var i = 0; i < l.length; i++) {
      if (l[i].textContent.trim() === text) { return l[i]; }
    }
    return null;
  }

  var STEPS = [
    { find: function () { return $('header .navbar-nav'); },
      title: '顶部导航',
      text: '文库是日常工作的地方；「AI 控制」是命令对话页（和 Telegram 机器人同一个脑子）；「设置」里连接 AI、网盘、备份。' },
    { find: function () { return $('#import-open'); },
      title: '＋ Add：把文献放进来',
      text: '点一下这个亮着的按钮试试。可以导入 .bib / .ris / .json，也可以导入整个 Zotero 文献库（带附件）。',
      click: true },
    { find: function () { var d = $('#import-dialog'); return d && d.open ? d : null; },
      title: '导入对话框',
      text: '选文件、拖进来，或选 Zotero 导出的 zip；先预览再确认。导进来的文献后台自动补元数据、取全文。',
      after: function () { var d = $('#import-dialog'); if (d && d.open) { d.close(); } } },
    { find: function () { return $('#library-search-input'); },
      title: '搜索',
      text: '搜标题、作者、标签、笔记。右边的「高级」有写法速查（按字段、按标签、布尔组合）。' },
    { find: function () { return byText('.library-toolbar-row summary', 'AI'); },
      title: 'AI 批量操作',
      text: '先勾选几篇文献，再用这里的「AI 点评所选」「AI 标签所选」。需要先在 设置 → AI 模型连接 里填好 AI 服务（没勾选时按钮是灰的）。' },
    { find: function () { return $('[data-chat-trigger]'); },
      title: '💬 聊这篇',
      text: '每张文献卡片上都有。点它，从右边滑出聊天面板，直接对这一篇提问，比如「这篇的局限性有哪些？」。点一下试试。',
      click: true },
    { find: function () { return $('a.nav-link[href="/settings"]'); },
      title: '最后：去设置里配置',
      text: '连接 AI、网盘、备份、通知都在设置里。引导到这里结束，随时可以点右上角「❓ 引导」重来。' }
  ];

  var idx = -1, root, blockers = [], hole, tip, cur, timer;

  function host() {
    /* 模态对话框在浏览器的顶层，盖不住它；对话框开着时把引导元素放进它里面 */
    return document.querySelector('dialog[open]') || document.body;
  }

  function build() {
    root = document.createElement('div');
    root.className = 'tour-root';
    for (var i = 0; i < 4; i++) {
      var b = document.createElement('div');
      b.className = 'tour-blocker';
      root.appendChild(b);
      blockers.push(b);
    }
    hole = document.createElement('div');
    hole.className = 'tour-hole';
    root.appendChild(hole);
    tip = document.createElement('div');
    tip.className = 'tour-tip card';
    root.appendChild(tip);
  }

  function place() {
    if (!cur || !root) { return; }
    var r = cur.getBoundingClientRect(), pad = 6;
    var x = Math.max(0, r.left - pad), y = Math.max(0, r.top - pad);
    var w = r.width + pad * 2, h = r.height + pad * 2;
    var W = window.innerWidth, H = window.innerHeight;
    var rects = [[0, 0, W, y], [0, y + h, W, H - y - h], [0, y, x, h], [x + w, y, W - x - w, h]];
    blockers.forEach(function (b, i) {
      var q = rects[i];
      b.style.cssText = 'left:' + q[0] + 'px;top:' + q[1] + 'px;width:' + Math.max(0, q[2]) + 'px;height:' + Math.max(0, q[3]) + 'px';
    });
    hole.style.cssText = 'left:' + x + 'px;top:' + y + 'px;width:' + w + 'px;height:' + h + 'px';
    var tw = Math.min(340, W - 24), tx = Math.min(Math.max(12, x), W - tw - 12);
    var below = y + h + 12 + 170 < H;
    tip.style.width = tw + 'px';
    tip.style.left = tx + 'px';
    tip.style.top = below ? (y + h + 12) + 'px' : '';
    tip.style.bottom = below ? '' : (H - y + 12) + 'px';
  }

  function visible(el) { return el && el.getClientRects().length > 0; }

  function show(i) {
    clearTimeout(timer);
    while (i < STEPS.length && !(STEPS[i].find() && visible(STEPS[i].find()))) {
      /* 目标暂时没出现（刚点完按钮在等弹层）：等一会儿再判；等不到就跳过 */
      if (STEPS[i].waited === undefined) { STEPS[i].waited = 0; }
      if (STEPS[i].waited < 8 && STEPS[i].wait) {
        STEPS[i].waited++; timer = setTimeout(function () { show(i); }, 250); return;
      }
      i++;
    }
    if (i >= STEPS.length) { return end(true); }
    idx = i;
    var s = STEPS[i];
    cur = s.find();
    var h = host();
    if (root.parentNode !== h) { h.appendChild(root); }
    cur.scrollIntoView({ block: 'center' });
    var last = i === STEPS.length - 1;
    tip.innerHTML = '<div class="card-body p-3">' +
      '<div class="fw-bold mb-1"></div><div class="small mb-3"></div>' +
      '<div class="d-flex gap-2 align-items-center">' +
      '<span class="muted small flex-grow-1">' + (i + 1) + ' / ' + STEPS.length + '</span>' +
      '<button type="button" class="btn btn-sm" data-tour="skip">跳过</button>' +
      '<button type="button" class="btn btn-sm btn-primary" data-tour="next">' + (last ? '完成' : '下一步') + '</button>' +
      '</div></div>';
    tip.querySelector('.fw-bold').textContent = s.title;
    tip.querySelector('.small').textContent = s.text;
    tip.querySelector('[data-tour=skip]').onclick = function () { end(true); };
    tip.querySelector('[data-tour=next]').onclick = function () { next(); };
    if (s.click) {
      var el = cur;
      var once = function () {
        el.removeEventListener('click', once, true);
        setTimeout(function () { next(true); }, s.delay || 350);
      };
      el.addEventListener('click', once, true);
    }
    place();
    /* 点亮着的按钮会开弹层，弹层里的东西要靠 wait 等 */
    var nx = STEPS[i + 1];
    if (nx && s.click) { nx.wait = true; nx.waited = 0; }
  }

  function next(fromClick) {
    var s = STEPS[idx];
    if (s && s.after) { s.after(); }
    if (idx >= STEPS.length - 1) { return end(true); }
    show(idx + 1);
  }

  function end(done) {
    clearTimeout(timer);
    if (root && root.parentNode) { root.parentNode.removeChild(root); }
    var d = $('#import-dialog'); if (d && d.open) { d.close(); }
    cur = null; idx = -1;
    window.removeEventListener('resize', place);
    window.removeEventListener('scroll', place, true);
    if (done) { try { localStorage.setItem(KEY, '1'); } catch (e) {} }
  }

  function start() {
    if (idx >= 0) { return; }
    STEPS.forEach(function (s) { delete s.waited; });
    STEPS.forEach(function (s, i) { if (i > 0) { delete s.wait; } });
    if (!root) { build(); }
    window.addEventListener('resize', place);
    window.addEventListener('scroll', place, true);
    show(0);
  }

  document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && idx >= 0) { end(true); } });

  document.addEventListener('DOMContentLoaded', function () {
    if (!$('#import-open')) { return; }   /* 不是文库页 */
    var nav = $('header .container-xl');
    if (nav) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'btn btn-sm ms-2'; b.id = 'tour-start';
      b.textContent = '❓ 引导'; b.title = '功能引导：高亮每个主要按钮并讲解';
      b.onclick = start;
      nav.appendChild(b);
    }
    var seen = false;
    try { seen = localStorage.getItem(KEY) === '1'; } catch (e) {}
    if (!seen) { setTimeout(start, 600); }
  });
})();
