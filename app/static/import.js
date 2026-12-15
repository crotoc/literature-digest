/* ＋Add 的导入弹框。上传在浏览器里跑（离开页面就断），其余都在后台，关掉弹框不影响。 */
(function () {
  var dialog = document.getElementById('import-dialog');
  if (!dialog) { return; }
  var base = dialog.dataset.base;
  var form = dialog.querySelector('[data-step=pick]');
  var f = form.elements;
  var PARALLEL = 4;                 // 几千个小 PDF 一个个传太慢；同一个文件的各段仍然按顺序
  var token = null;                 // 正在看的这一次
  var localFiles = {};              // 相对路径 → File：开始导入时才传
  var uploading = false, imported = false, timer = null, lastState = null;

  function $(name) { return dialog.querySelector('[data-slot="' + name + '"]'); }
  function mb(n) {
    if (n < 1048576) { return Math.round(n / 1024) + ' KB'; }
    return n >= 1073741824 ? (n / 1073741824).toFixed(1) + ' GB' : (n / 1048576).toFixed(1) + ' MB';
  }
  function el(tag, text, cls) {
    var node = document.createElement(tag);
    if (text != null) { node.textContent = text; }        // 文献标题是用户数据，一律当文本
    if (cls) { node.className = cls; }
    return node;
  }
  function show(step) {
    dialog.querySelectorAll('[data-step]').forEach(function (node) { node.hidden = node.dataset.step !== step; });
  }
  function fail(message) {
    var box = $('error');
    box.textContent = message || '';
    box.hidden = !message;
    if (message) { box.scrollIntoView({ block: 'nearest' }); }
  }
  async function call(path, options) {
    var response;
    try {
      response = await fetch(base + path, Object.assign({ credentials: 'same-origin' }, options));
    } catch (e) {
      throw Object.assign(new Error('连不上服务器，检查网络后再试'), { offline: true });
    }
    var data = {};
    try { data = await response.json(); } catch (e) { /* 非 JSON：按状态码说 */ }
    if (!response.ok) {
      throw Object.assign(new Error(data.detail || ('服务器返回 ' + response.status)),
        { status: response.status, received: data.received });
    }
    return data;
  }
  function post(path, body) {
    return call(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  }

  // ── 上传 ─────────────────────────────────────────────────────────────
  /* 传一段。用 XHR 不用 fetch：一段可能有几十 MB，要能看到段内进度。 */
  function sendChunk(slot, part, offset, onBytes) {
    return new Promise(function (resolve, reject) {
      var data = new FormData(), xhr = new XMLHttpRequest();
      data.append('slot', slot);
      data.append('offset', offset);
      data.append('chunk', part, 'chunk');
      xhr.open('POST', base + '/' + token + '/chunk');
      xhr.upload.onprogress = function (e) { onBytes(offset + Math.min(e.loaded, part.size)); };
      xhr.onload = function () {
        var reply = {};
        try { reply = JSON.parse(xhr.responseText); } catch (e) { /* 非 JSON：按状态码说 */ }
        if (xhr.status === 200 || xhr.status === 409) { resolve({ received: reply.received, fresh: xhr.status === 200 }); return; }
        reject(Object.assign(new Error(reply.detail || ('服务器返回 ' + xhr.status)), { status: xhr.status }));
      };
      xhr.onerror = function () { reject(Object.assign(new Error('连不上服务器，检查网络后再试'), { offline: true })); };
      xhr.send(data);
    });
  }
  async function send(slot, file, sent, onBytes, sizer) {
    var failures = 0;
    while (sent < file.size) {
      var part = file.slice(sent, sent + sizer.size()), began = performance.now();
      try {
        var reply = await sendChunk(slot, part, sent, onBytes);      // 409 = 位置对不上，从服务器说的地方接着传
        if (reply.fresh) { sizer.ok(part.size, performance.now() - began); failures = 0; }
        sent = reply.received;
      } catch (e) {
        // 断网、5xx、超时（408）、太大（413）、被限流（429）都等一等再试；别的 4xx 重试也没用
        if (!e.offline && e.status < 500 && [408, 413, 429].indexOf(e.status) < 0) { throw e; }
        sizer.failed();
        if (++failures > 8) { throw e; }
        await new Promise(function (r) { setTimeout(r, failures * 1000); });
      }
      onBytes(sent);
    }
  }
  /* jobs = [{slot, file, received}] */
  async function sendAll(jobs, what) {
    var total = 0, sentOf = [], next = 0, broken = null, sizer = window.__chunkSizer();
    jobs.forEach(function (j, i) { total += j.file.size; sentOf[i] = j.received || 0; });
    function draw() {
      var now = sentOf.reduce(function (a, b) { return a + b; }, 0);
      $('upload-bar').value = total ? now * 100 / total : 100;
      $('upload-text').textContent = '正在上传' + what + '：' + mb(now) + ' / ' + mb(total);
    }
    uploading = true;
    show('upload');
    draw();
    try {
      var lane = async function () {
        while (next < jobs.length && !broken) {
          var i = next++;
          try {
            await send(jobs[i].slot, jobs[i].file, sentOf[i], (function (k) {
              return function (sent) { sentOf[k] = sent; draw(); };
            })(i), sizer);
          } catch (e) { broken = broken || e; }
        }
      };
      var lanes = [];
      for (var n = 0; n < PARALLEL; n++) { lanes.push(lane()); }
      await Promise.all(lanes);
      if (broken) { throw broken; }
    } finally { uploading = false; }
  }
  window.addEventListener('beforeunload', function (event) { if (uploading) { event.preventDefault(); } });

  // ── 第一步 ───────────────────────────────────────────────────────────
  function mode() { return form.querySelector('[name=mode]:checked').value; }
  function sync() {
    form.querySelectorAll('[data-mode]').forEach(function (node) { node.hidden = node.dataset.mode !== mode(); });
    form.querySelectorAll('[data-files]').forEach(function (node) { node.hidden = node.dataset.files !== f.files.value; });
    var manual = form.querySelector('[data-webdav-manual]');
    manual.hidden = !!(f.target_id && f.target_id.value);
    f.folder.hidden = !f.usefolder.checked;
  }
  form.addEventListener('change', function (event) {
    if (event.target.name === 'mode') { f.usefolder.checked = mode() !== 'simple'; }
    sync();
  });
  var today = new Date();
  f.folder.value = 'Zotero 导入 ' + today.getFullYear() + '-' + String(today.getMonth() + 1).padStart(2, '0') + '-' +
    String(today.getDate()).padStart(2, '0');

  function isBib(name) { return /\.(bib|bibtex|ris|json)$/i.test(name); }
  function fromFolder(input) {
    var map = {};
    Array.from(input.files).forEach(function (file) { map[file.webkitRelativePath || file.name] = file; });
    return map;
  }

  form.addEventListener('submit', async function (event) {
    event.preventDefault();
    fail('');
    var body = { source: 'none', bibs: [], apply_keywords: f.keywords.checked, folder: f.usefolder.checked ? f.folder.value : '' };
    var jobs = [], picked = mode();
    localFiles = {};
    function addBib(file, path) {
      var slot = 'bib-' + body.bibs.length;
      body.bibs.push({ slot: slot, path: path || file.name });
      jobs.push({ slot: slot, file: file });
      body.name = body.name || file.name;
    }
    if (picked === 'simple') {
      Array.from(f.bib.files).forEach(function (file) { addBib(file); });
      body.text = f.text.value;
      body.format = f.format.value;
      if (!jobs.length && !body.text.trim()) { fail('选一个书目文件，或者粘一段文本'); return; }
      body.name = body.name || '粘贴的文本';
    } else if (picked === 'export') {
      if (f.zip.files.length) {
        body.source = 'archive';
        body.name = f.zip.files[0].name;
        jobs.push({ slot: 'archive', file: f.zip.files[0] });
      } else {
        var all = fromFolder(f.exportdir);
        // 书目文件在最外层；files/ 里的 .json 之类是附件，不是书目
        var shallow = Object.keys(all).filter(function (p) { return isBib(p) && p.split('/').length <= 2; });
        if (!shallow.length) { fail('这个文件夹里没有 .bib 文件。选 Zotero 导出的那一层文件夹，或者选打好的 zip。'); return; }
        shallow.forEach(function (p) { addBib(all[p], p); delete all[p]; });
        body.source = 'local';
        localFiles = all;
      }
    } else {
      if (!f.apartbib.files.length) { fail('先选 Zotero 导出的 .bib 文件'); return; }
      addBib(f.apartbib.files[0]);
      body.source = f.files.value;
      if (body.source === 'local') {
        localFiles = fromFolder(f.filesdir);
        if (!Object.keys(localFiles).length) { fail('选附件所在的文件夹'); return; }
      } else if (body.source === 'zotero_webdav') {
        body.webdav = { target_id: f.target_id ? f.target_id.value : '', url: f.url.value, username: f.username.value,
          password: f.password.value, folder: f.davfolder.value };
        if (!body.webdav.target_id && !body.webdav.url) { fail('填 WebDAV 地址'); return; }
      }
    }
    if (body.source === 'local') {
      body.manifest = Object.keys(localFiles).map(function (p) { return { path: p, size: localFiles[p].size }; });
    }
    var button = form.querySelector('[type=submit]');
    button.disabled = true;
    try {
      token = (await post('')).token;
      if (jobs.length) { await sendAll(jobs, body.source === 'archive' ? '压缩包' : '书目文件'); }
      render(await post('/' + token + '/analyse', body));
      kickBanner();
    } catch (e) { show('pick'); fail(e.message); } finally { button.disabled = false; }
  });

  // ── 预览和进度 ───────────────────────────────────────────────────────
  function facts(slot, rows) {
    var box = $(slot);
    box.textContent = '';
    rows.forEach(function (row) {
      if (row[1] == null) { return; }
      box.appendChild(el('dt', row[0]));
      box.appendChild(el('dd', String(row[1])));
    });
  }
  function list(title, rows, total, open) {
    var node = el('details', null, 'import-list');
    node.open = !!open;
    node.appendChild(el('summary', title));
    var ul = el('ul');
    rows.forEach(function (row) {
      var li = el('li', row[0]);
      li.appendChild(el('small', row.slice(1).join(' → ')));
      ul.appendChild(li);
    });
    if (total > rows.length) { ul.appendChild(el('li', '…还有 ' + (total - rows.length) + ' 条')); }
    node.appendChild(ul);
    return node;
  }
  function renderPreview(s) {
    var m = s.summary;
    facts('facts', [
      ['文献', m.total + ' 篇：新增 ' + m.created + '，并入已有 ' + m.merged + '，疑似重复 ' + m.flagged +
        (m.trashed ? '，在回收站里（跳过）' + m.trashed : '')],
      ['附件', m.files ? (s.source === 'none' ? m.files + ' 个，这次不导' : '配上 ' + m.matched + ' / ' + m.files + '，共 ' + mb(m.bytes) +
        (s.source === 'zotero_webdav' ? '（压缩后）' : '')) : '没有'],
      ['文件夹', s.folder || null]
    ]);
    var notes = $('preview-notes');
    notes.textContent = '';
    s.notes.concat(m.too_big ? [m.too_big + ' 个附件超过 ' + dialog.dataset.maxMb + ' MB，会跳过'] : [])
      .forEach(function (text) { notes.appendChild(el('p', text, 'text-warning')); });
    var lists = $('preview-lists');
    lists.textContent = '';
    $('names').hidden = !m.by_name;
    $('names').querySelector('span').textContent = '有 ' + m.by_name + ' 个附件只有文件名对得上，也挂上（先看下面的名单）';
    if (m.by_name) { lists.appendChild(list('只有文件名对得上的 ' + m.by_name + ' 个', m.by_name_list, m.by_name, true)); }
    if (m.lost) { lists.appendChild(list('找不到的附件 ' + m.lost + ' 个（文献照样导入）', m.lost_list, m.lost, false)); }
    $('refolder').hidden = !(s.source === 'local' && m.matched + m.by_name && !Object.keys(localFiles).length);
    show('preview');
  }
  var WORDS = { running: '正在导入', paused: '停下来了', done: '导入完成', cancelled: '已取消，已经导进来的留着', error: '没有导入' };
  function renderProgress(s) {
    var p = s.progress, total = s.total;
    $('state').textContent = s.cancelling ? '正在取消…' : (WORDS[s.state] || s.state);
    $('bar').hidden = s.state === 'error';
    $('bar').value = total ? p.done * 100 / total : 0;
    facts('counts', s.state === 'error' ? [] : [
      ['文献', p.done + ' / ' + total + '：新增 ' + p.created + '，并入已有 ' + p.merged + '，疑似重复 ' + p.flagged],
      ['附件', s.source === 'none' ? null : p.files_ok + ' / ' + s.files_total + '，' + mb(p.bytes)],
      ['失败', p.failed + p.files_failed ? '文献 ' + p.failed + '，附件 ' + p.files_failed : null]
    ]);
    var box = $('problems');
    var wasOpen = box.querySelector('details');
    wasOpen = wasOpen ? wasOpen.open : s.state === 'done';
    box.textContent = '';
    if (s.problems.length) { box.appendChild(list('没导进来的 ' + s.problems.length + ' 项和原因', s.problems, s.problems.length, wasOpen)); }
    var act = function (name) { return dialog.querySelector('[data-step=progress] [data-act=' + name + ']'); };
    act('cancel').hidden = s.state !== 'running' || s.cancelling;
    act('resume').hidden = !s.can_resume;
    act('resume').textContent = s.state === 'done' ? '重试失败的' : '继续';
    $('close-label').textContent = s.state === 'running' ? '收起，后台继续' : '关闭';
    show('progress');
  }
  function render(s) {
    clearTimeout(timer);
    if (token !== s.token || lastState !== s.state) { kickBanner(); }     // 换了阶段，导航栏马上跟上
    lastState = s.state;
    token = s.token;
    fail(s.error || '');
    if (s.state === 'ready') { renderPreview(s); return; }
    if (s.state === 'analysing') { show('wait'); } else { renderProgress(s); }
    if (s.state === 'analysing' || s.state === 'running') { timer = setTimeout(refresh, 1500); return; }
    if (s.progress.created + s.progress.merged + s.progress.flagged) { imported = true; }
    if (!s.seen) { post('/' + token + '/seen').then(kickBanner, function () {}); }
  }
  async function refresh() {
    if (!dialog.open || uploading) { return; }
    try { render(await call('/' + token)); } catch (e) {
      fail(e.message);
      if (e.offline || e.status >= 500) { timer = setTimeout(refresh, 5000); }
    }
  }
  function kickBanner() { if (window.__poll) { window.__poll.kick(); } }

  // ── 按钮 ─────────────────────────────────────────────────────────────
  var actions = {
    close: function () { dialog.close(); },
    cancel: async function () { render(await post('/' + token + '/cancel')); },
    resume: async function () { render(await post('/' + token + '/resume')); kickBanner(); },
    discard: async function () { await post('/' + token + '/discard'); kickBanner(); await start(); },
    start: async function () {
      var accept = dialog.querySelector('[name=accept_names]').checked;
      var again = $('refolder').querySelector('input');
      if (!$('refolder').hidden) {
        localFiles = fromFolder(again);
        if (!Object.keys(localFiles).length) { throw new Error('先选附件所在的文件夹'); }
      }
      var jobs = [], lost = 0;
      (await call('/' + token + '/uploads?accept_names=' + accept)).forEach(function (need) {
        var file = localFiles[need.path];
        if (!file || file.size !== need.size) { lost += need.received < need.size; return; }
        if (need.received < need.size) { jobs.push({ slot: need.slot, file: file, received: need.received }); }
      });
      if (lost) { throw new Error('有 ' + lost + ' 个附件在选的文件夹里找不到了，请选和刚才同一个文件夹'); }
      try {
        if (jobs.length) { await sendAll(jobs, '附件'); }
        render(await post('/' + token + '/start', { accept_names: accept }));
      } catch (e) { show('preview'); throw e; }       // 回到预览：能重试（传过的不重传），也能放弃
      kickBanner();
    }
  };
  dialog.addEventListener('click', async function (event) {
    var button = event.target.closest('[data-act]');
    if (!button) { return; }
    button.disabled = true;
    try { fail(''); await actions[button.dataset.act](); } catch (e) { fail(e.message); } finally { button.disabled = false; }
  });
  dialog.addEventListener('cancel', function (event) { if (uploading) { event.preventDefault(); } });   // Esc
  dialog.addEventListener('close', function () {
    clearTimeout(timer);
    if (imported) { location.reload(); }          // 看完报告才刷列表
  });

  // ── 打开 ─────────────────────────────────────────────────────────────
  async function start() {
    token = null;
    localFiles = {};
    sync();
    show('pick');
    var box = $('recent'), items = [];
    try { items = await call(''); } catch (e) { /* 列不出来不妨碍导入 */ }
    var ul = box.querySelector('ul');
    ul.textContent = '';
    items.forEach(function (s) {
      var button = el('button', s.name, 'btn btn-link p-0');
      button.type = 'button';
      button.addEventListener('click', function () { open(s.token); });
      var li = el('li');
      li.appendChild(button);
      var word = { ready: '分析好了，等你确认', analysing: '正在分析' }[s.state] || WORDS[s.state];
      li.appendChild(el('small', new Date(s.created_at).toLocaleDateString() + ' · ' + word + (s.total ? ' · ' + s.progress.done + ' / ' + s.total : '')));
      ul.appendChild(li);
    });
    box.hidden = !items.length;
  }
  async function open(which) {
    fail('');
    if (!dialog.open) { dialog.showModal(); }
    if (uploading) { return; }
    if (!which) { await start(); return; }
    if (which !== token) { localFiles = {}; }
    token = which;
    show('wait');
    try { render(await call('/' + which)); } catch (e) { await start(); fail(e.message); }
  }
  window.__openImport = open;
  document.getElementById('import-open').addEventListener('click', function () { open(null); });
  var asked = new URLSearchParams(location.search).get('import');
  if (asked) {
    var url = new URL(location.href);
    url.searchParams.delete('import');              // 刷新页面不再自动弹
    history.replaceState(history.state, '', url);
    open(asked);
  }
})();
