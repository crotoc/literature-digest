// 设置页：服务器地址 + 访问令牌。两者都存在 chrome.storage.local 里，
// 只在本机。令牌是 domain/accounts 发的 api_token（哈希存储、可单独吊销）。

const serverInput = document.getElementById("serverUrl");
const tokenInput = document.getElementById("apiToken");
const statusEl = document.getElementById("status");

function say(text) {
  statusEl.textContent = text;
}

chrome.storage.local.get(["serverUrl", "apiToken"]).then((stored) => {
  serverInput.value = stored.serverUrl || "";
  tokenInput.value = stored.apiToken || "";
});

document.getElementById("save").addEventListener("click", async () => {
  const serverUrl = serverInput.value.trim().replace(/\/+$/, "");
  const apiToken = tokenInput.value.trim();
  await chrome.storage.local.set({ serverUrl, apiToken });
  if (!serverUrl || !apiToken) {
    say("保存了，但还缺一项——两个都填上才能开始取件。");
    return;
  }
  // 顺手验一下：/pending 是最轻的一个接口，401 就说明令牌不对。
  try {
    const response = await fetch(serverUrl + "/api/extension/fulltext/pending", {
      headers: { Authorization: "Bearer " + apiToken },
    });
    if (response.status === 401) {
      say("令牌不对（服务端回 401），检查一下有没有复制全、或者是不是已经吊销了。");
      return;
    }
    if (!response.ok) {
      say("连上了，但服务端回 " + response.status + "。");
      return;
    }
    const pending = await response.json();
    say("连上了。当前有 " + pending.length + " 条等取件的任务。");
  } catch (error) {
    say("连不上：" + error.message + "\n（地址写对了吗？要带 http:// 和端口）");
  }
});

document.getElementById("check").addEventListener("click", () => {
  say("检查中…");
  chrome.runtime.sendMessage({ type: "poll_now" }, () => say("检查完了，看看浏览器有没有弹出标签页。"));
});
