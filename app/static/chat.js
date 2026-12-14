/* 「聊文献」面板：回答在后台生成、别处也能往同一会话写话，都靠轮询取回。
 *
 * 发消息/切会话的渐进增强仍在 base.html；这里只管：
 *   1. `[data-chat-updates]`（消息区）→ 定时问「最后一条之后有什么」，接到末尾；
 *      挂着「思考中」占位（`[data-chat-poll]`）、或刚收到新消息的 60 秒内问得勤（每 2 秒），
 *      其余时候 30 秒一次兜底，切回页面时立刻问一次；
 *   2. 有占位的面板禁掉发送按钮并说明原因；
 *   3. 服务端没收下的问题（`[data-chat-rejected]`）放回输入框；
 *   4. 第一问之后露出「在 AI 控制打开」链接（地址由占位的 `data-chat-room` 带回）。
 * 面板是 innerHTML 塞进抽屉的，所以一切按 DOM 现状来，不记自己的状态——关抽屉、
 * 换文献、换会话后再回来，服务端渲染出来的东西照样接着轮询。
 */
(function () {
  'use strict';
  var TICK_MS = 2000;
  var ticks = 0;
  // 平时慢（30 秒一次，只是兜底）；等回复、或刚收到新消息后的 60 秒内勤一些；切回页面时立刻问一次
  var IDLE_TICKS = 15, ACTIVE_WINDOW_MS = 60000;

  // 嵌入模式：iframe 里切会话不往浏览器历史里叠记录，否则外层页面的「后退」被占住
  if (document.querySelector('.chat-embed')) {
    window.history.pushState = window.history.replaceState.bind(window.history);
  }

  function syncForm(panel) {
    var link = panel.querySelector('[data-chat-room-link]');
    var room = panel.querySelector('[data-chat-room]');
    if (link && room) {
      link.href = room.getAttribute('data-chat-room');
      link.hidden = false;
    }
    var button = panel.querySelector('[data-chat-form] button[type="submit"]');
    if (!button) { return; }
    var busy = !!panel.querySelector('[data-chat-poll]');
    button.disabled = busy;
    var hint = panel.querySelector('[data-chat-busy-hint]');
    if (hint) { hint.hidden = !busy; }
  }

  function restoreRejected(node) {
    var panel = node.closest('.chat-panel');
    var textarea = panel && panel.querySelector('textarea[name="question"]');
    if (textarea && !textarea.value) { textarea.value = node.getAttribute('data-chat-rejected'); }
    node.removeAttribute('data-chat-rejected');
  }

  // base.html 发送时先画的那条「还没回来」的问题（没有 id）
  function sending(box) {
    return !!box.querySelector('.chat-message-user.chat-message-pending:not([data-chat-id])');
  }

  // 发送的响应和轮询的响应可能带回同一条消息：按 id 去重，占位只留最后一个
  function dedupe(box) {
    var seen = {};
    box.querySelectorAll('[data-chat-id]').forEach(function (node) {
      var id = node.getAttribute('data-chat-id');
      if (seen[id]) { node.remove(); } else { seen[id] = true; }
    });
    var placeholders = box.querySelectorAll('[data-chat-poll]');
    for (var i = 0; i < placeholders.length - 1; i++) { placeholders[i].remove(); }
  }

  function giveUp(box) {
    box.chatDead = true;
    box.querySelectorAll('[data-chat-poll]').forEach(function (node) {
      node.removeAttribute('data-chat-poll');
      var content = node.querySelector('.chat-message-content');
      if (content) { content.textContent = '取不到这条回答了（会话已删除或登录过期），刷新页面看看。'; }
    });
  }

  function poll(box) {
    if (box.chatPolling || box.chatDead || sending(box)) { return; }
    var known = box.querySelectorAll('[data-chat-id]');
    var after = known.length ? known[known.length - 1].getAttribute('data-chat-id') : 0;
    var waiting = box.querySelector('[data-chat-poll]') ? 1 : 0;
    box.chatPolling = true;
    fetch(box.getAttribute('data-chat-updates') + '?after=' + after + '&waiting=' + waiting,
          { credentials: 'same-origin' })
      .then(function (response) {
        if (response.status === 204) { return null; }
        if (response.status === 401 || response.status === 404) { giveUp(box); return null; }
        // 其他错误（服务重启中等）：下一轮再试
        return response.ok ? response.text() : null;
      })
      .then(function (html) {
        // 期间用户点了发送就丢掉这份，下一轮再取
        if (html === null || !box.isConnected || sending(box)) { return; }
        var atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
        box.chatFastUntil = Date.now() + ACTIVE_WINDOW_MS;     // 有新消息：这场对话在活动，勤一阵
        box.querySelectorAll('[data-chat-poll]').forEach(function (node) { node.remove(); });
        box.insertAdjacentHTML('beforeend', html);
        dedupe(box);
        if (atBottom) { box.scrollTop = box.scrollHeight; }   // 正在往上翻就别拽回来
        // 所在的 iframe 被外层藏起来时量不出高度，等露出来再滚到底
        if (!box.clientHeight) { box.chatStick = true; }
        var panel = box.closest('.chat-panel');
        if (panel) { syncForm(panel); }
      })
      .catch(function () { /* 网络抖动：下一轮再试 */ })
      .then(function () { box.chatPolling = false; });
  }

  function tick() {
    ticks += 1;
    document.querySelectorAll('[data-chat-rejected]').forEach(restoreRejected);
    document.querySelectorAll('[data-chat-updates]').forEach(function (box) {
      dedupe(box);
      if (box.chatStick && box.clientHeight) {
        box.scrollTop = box.scrollHeight;
        box.chatStick = false;
      }
      if (box.closest('[hidden]')) { return; }   // 抽屉关着就先不问
      // 等回复时每轮问；刚有动静的 60 秒内也每轮问；其余时候 30 秒一次兜底；页面在后台时不问（切回来会马上问）
      var active = box.querySelector('[data-chat-poll]') || Date.now() < (box.chatFastUntil || 0);
      if (active || (!document.hidden && ticks % IDLE_TICKS === 0)) { poll(box); }
    });
    document.querySelectorAll('.chat-panel').forEach(syncForm);
  }

  // 捕获阶段拦在 base.html 的发送处理之前
  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches || !form.matches('[data-chat-form]')) { return; }
    var panel = form.closest('.chat-panel');
    if (panel && panel.querySelector('[data-chat-poll]')) {
      event.preventDefault();
      event.stopPropagation();
      syncForm(panel);
    }
  }, true);

  window.setInterval(tick, TICK_MS);
  function wakeAll() {
    if (document.hidden) { return; }
    document.querySelectorAll('[data-chat-updates]').forEach(function (box) {
      if (!box.closest('[hidden]')) { poll(box); }
    });
  }
  document.addEventListener('visibilitychange', wakeAll);
  window.addEventListener('focus', wakeAll);
})();

// 输入框：Enter 发送，Ctrl+Enter（Mac 上 ⌘+Enter）换行，Shift+Enter 也换行；随内容长高。
// 监听挂在 document 上，抽屉里换内容也有效。（发送比换行常用得多，所以 Enter 给发送。）
(function () {
  function isQuestion(el) {
    return el && el.tagName === 'TEXTAREA' && el.name === 'question' && el.form && el.form.hasAttribute('data-chat-form');
  }
  // 所有聊天输入框都遵守同一条规矩。要这条规矩的输入框加 `data-enter-send`
  // （「AI 控制」页的命令栏就是）；聊文献面板的靠 isQuestion。
  function sendsOnEnter(el) {
    return isQuestion(el) || (el && el.tagName === 'TEXTAREA' && el.hasAttribute('data-enter-send') && el.form);
  }
  function grow(el) {
    el.style.height = 'auto';
    el.style.height = el.value ? el.scrollHeight + 'px' : '';   // 最高由 CSS 的 max-height 管
  }
  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Enter' || !sendsOnEnter(event.target)) { return; }
    // 中文输入法选词时按的 Enter 是「确认候选」，不是发送
    if (event.isComposing || event.keyCode === 229) { return; }
    var box = event.target;
    if (event.ctrlKey || event.metaKey) {          // Ctrl/⌘+Enter：换行（浏览器默认不会在 textarea 里插换行，得自己插）
      event.preventDefault();
      box.setRangeText('\n', box.selectionStart, box.selectionEnd, 'end');
      box.dispatchEvent(new Event('input', { bubbles: true }));
      return;
    }
    if (event.shiftKey || event.altKey) { return; }   // Shift+Enter：浏览器默认换行
    event.preventDefault();
    var button = box.form.querySelector('button[type=submit]');
    if (button && !button.disabled) { box.form.requestSubmit(button); }   // 上一问还在生成时不发
  });
  document.addEventListener('input', function (event) {
    if (isQuestion(event.target)) { grow(event.target); }
  });
  document.addEventListener('submit', function (event) {
    var el = event.target.querySelector && event.target.querySelector('textarea[name="question"]');
    if (isQuestion(el)) { setTimeout(function () { grow(el); }, 0); }              // 发出去清空后缩回一行
  });
})();
