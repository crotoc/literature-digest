// 网页 ↔ 扩展的"立刻查一次"通道，两个方向。
//
// 网页 → 扩展：设置页点「去登录」/「测一下」之后，服务端建好 job，但
// **扩展不知道**——它只会在自己下一次闹钟醒来（最多 30 秒）时才去问
// `/pending`。实测过这段等待：点击到标签页真正弹出来，散在 0~30 秒之间，
// 均值 15 秒（不是"轮询快慢"的问题，是"轮询"这件事本身）。网页用
// `window.postMessage` 喊一声，这里转成 `chrome.runtime.sendMessage` 交给
// `background.js` 里已经有的处理器（原来就给扩展自己的「立刻检查一次」按钮用，
// 见 options.js）。
//
// 扩展 → 网页：job 有进展（拿到字节/撞墙上报）之后，`background.js` 的
// `notifyOpenTabs()` 会 `chrome.tabs.sendMessage` 过来；这里转成
// `window.postMessage` 丢进网页，文献库页收到就直接 `window.__poll.kick()`，
// 不用等轮询调度器自己的下一轮（最多 15 秒退避）。和上面那条是对称的两条线，
// 不是新机制。
//
// 两个方向都**不读、不改页面的任何内容**，只传一个固定形状的口令。
(() => {
  window.addEventListener("message", (event) => {
    if (event.source !== window) {
      return; // 只认当前页面自己发的，不认 iframe/其它窗口转发来的
    }
    const data = event.data;
    if (!data || data.source !== "literature-digest" || data.type !== "poll_now") {
      return;
    }
    chrome.runtime.sendMessage({ type: "poll_now" }).catch(() => {
      // 扩展没装/令牌没填的用户也会跑到这个服务器页面上——sendMessage 失败
      // 就说明根本没有这条扩展在听，安安静静地什么都不做，不报错打扰人。
    });
  });

  chrome.runtime.onMessage.addListener((message) => {
    if (!message || message.source !== "literature-digest" || message.type !== "job_progress") {
      return;
    }
    window.postMessage(message, window.location.origin);
  });
})();
