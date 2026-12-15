/* 「导出到 Zotero」弹框：后台生成，好了在这里下载。 */
(function () {
  var dialog = document.getElementById('export-dialog');
  if (!dialog) { return; }
  var base = dialog.dataset.base, form = dialog.querySelector('form'), timer = null;
  function $(name) { return dialog.querySelector('[data-slot="' + name + '"]'); }
  function fail(message) { $('error').textContent = message || ''; $('error').hidden = !message; }
  function size(n) { return n < 1048576 ? Math.max(1, Math.round(n / 1024)) + ' KB' : n >= 1073741824 ? (n / 1073741824).toFixed(1) + ' GB' : (n / 1048576).toFixed(1) + ' MB'; }
  function small(text) { var node = document.createElement('small'); node.textContent = text; return node; }

  async function load() {
    clearTimeout(timer);
    var response = await fetch(base, { credentials: 'same-origin' });
    if (!response.ok) { throw new Error('读不到导出记录，请刷新页面'); }
    var items = await response.json(), running = false, ul = $('recent').querySelector('ul');
    ul.textContent = '';
    items.forEach(function (item) {
      var li = document.createElement('li'), when = new Date(item.created_at).toLocaleString([], { dateStyle: 'short', timeStyle: 'short' });
      if (item.state === 'done') {
        var link = document.createElement('a');
        link.href = base + '/' + item.token + '/download';
        link.textContent = '下载（' + size(item.bytes) + '）';
        li.appendChild(link);
        li.appendChild(small(when + ' · ' + item.works + ' 篇，附件 ' + item.files +
          (item.missing_count ? '，没带上 ' + item.missing_count : '')));
      } else {
        running = running || item.state === 'queued';
        li.appendChild(small(when + ' · ' + (item.state === 'queued' ? '正在生成，' + item.total + ' 篇（进度在导航栏）' : item.error)));
      }
      ul.appendChild(li);
      if (item.missing.length) {
        var details = document.createElement('details'), names = document.createElement('ul');
        details.className = 'import-list';
        details.appendChild(document.createElement('summary')).textContent = '没带上的附件和原因';
        item.missing.forEach(function (row) {
          names.appendChild(document.createElement('li')).textContent = row[0] + '：' + row[1] + '（' + row[2] + '）';
        });
        details.appendChild(names);
        ul.appendChild(details);
      }
    });
    $('recent').hidden = !items.length;
    if (running && dialog.open) { timer = setTimeout(function () { load().catch(function () {}); }, 2000); }
    if (window.__poll) { window.__poll.kick(); }
  }
  form.addEventListener('change', function () {
    form.querySelector('[data-mode]').hidden = form.elements.mode.value !== 'pointers';
  });
  form.addEventListener('submit', async function (event) {
    event.preventDefault();
    fail('');
    var button = form.querySelector('[type=submit]');
    // 选区和页面上别的批量操作同一份：勾选框、「全选所有筛选结果」、当前筛选条件都在 batch-form 里
    var data = form.elements.scope.value === 'selection' ? new FormData(document.getElementById('batch-form')) : new FormData();
    ['scope', 'mode', 'root'].forEach(function (name) { data.set(name, form.elements[name].value); });
    button.disabled = true;
    try {
      var response = await fetch(base, { method: 'POST', body: data, credentials: 'same-origin' });
      if (!response.ok) { throw new Error((await response.json()).detail || '导出没有开始'); }
      await load();
    } catch (e) { fail(e.message); } finally { button.disabled = false; }
  });
  dialog.addEventListener('click', function (event) { if (event.target.closest('[data-act=close]')) { dialog.close(); } });
  dialog.addEventListener('close', function () { clearTimeout(timer); });
  function open() {
    var some = document.querySelector('.work-select:checked');
    form.elements.scope.value = some ? 'selection' : 'library';
    fail('');
    if (!dialog.open) { dialog.showModal(); }
    load().catch(function (e) { fail(e.message); });
  }
  window.__openExport = open;
  var button = document.getElementById('export-open');          // 空文库没有这个按钮
  if (button) { button.addEventListener('click', open); }
  var url = new URL(location.href);
  if (url.searchParams.has('export')) {
    url.searchParams.delete('export');
    history.replaceState(history.state, '', url);
    open();
  }
})();
