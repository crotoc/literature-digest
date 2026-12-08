// 文献库左右两栏之间的分隔线：拖动调左栏宽度，双击复位。宽度记在本机浏览器里。
(function () {
  var KEY = 'ld-sidebar-width';
  var main = document.querySelector('main.library-layout');
  if (!main) { return; }
  var handle = document.createElement('div');
  handle.className = 'sidebar-resizer';
  handle.title = '拖动调整左栏宽度；双击恢复默认';
  handle.setAttribute('role', 'separator');
  handle.setAttribute('aria-orientation', 'vertical');
  main.appendChild(handle);

  function clamp(width) {
    return Math.max(160, Math.min(width, Math.round(window.innerWidth * 0.5)));
  }
  function place() {
    var sidebar = document.getElementById('library-sidebar');   // 批量操作会整个换掉它，每次现找
    if (!sidebar) { return; }
    var gap = parseFloat(getComputedStyle(main).columnGap) || 0;
    handle.style.left = (sidebar.offsetLeft + sidebar.offsetWidth + gap / 2 - handle.offsetWidth / 2) + 'px';
  }
  function apply(width) {
    if (width) { main.style.setProperty('--sidebar-width', clamp(width) + 'px'); }
    else { main.style.removeProperty('--sidebar-width'); }
    place();
  }

  var saved = null;
  try { saved = parseInt(localStorage.getItem(KEY), 10); } catch (err) { /* 浏览器禁用本地存储：不记住 */ }
  apply(saved);

  handle.addEventListener('pointerdown', function (event) {
    var sidebar = document.getElementById('library-sidebar');
    var startX = event.clientX, startWidth = sidebar.offsetWidth, width = startWidth;
    event.preventDefault();
    handle.setPointerCapture(event.pointerId);
    document.body.classList.add('resizing-sidebar');
    function move(e) { width = clamp(startWidth + e.clientX - startX); apply(width); }
    function stop() {
      handle.removeEventListener('pointermove', move);
      handle.removeEventListener('pointerup', stop);
      handle.removeEventListener('pointercancel', stop);
      document.body.classList.remove('resizing-sidebar');
      try { localStorage.setItem(KEY, width); } catch (err) { /* 同上 */ }
    }
    handle.addEventListener('pointermove', move);
    handle.addEventListener('pointerup', stop);
    handle.addEventListener('pointercancel', stop);
  });
  handle.addEventListener('dblclick', function () {
    try { localStorage.removeItem(KEY); } catch (err) { /* 同上 */ }
    apply(null);
  });
  window.addEventListener('resize', place);
})();
