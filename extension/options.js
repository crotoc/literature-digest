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

// ── Telegram 目的地：保存即创建一条（第一条自动生效，见
// features/chat_delivery.add_telegram_destination）────────────────────────
const tgChatIdInput = document.getElementById("tgChatId");
const tgBotTokenInput = document.getElementById("tgBotToken");
const tgStatusEl = document.getElementById("tgStatus");

function sayTg(text) {
  tgStatusEl.textContent = text;
}

document.getElementById("tgSave").addEventListener("click", async () => {
  const chatId = tgChatIdInput.value.trim();
  const botToken = tgBotTokenInput.value.trim();
  if (!chatId || !botToken) {
    sayTg("chat_id 和 bot token 都要填。");
    return;
  }
  const { serverUrl, apiToken } = await chrome.storage.local.get(["serverUrl", "apiToken"]);
  if (!serverUrl || !apiToken) {
    sayTg("先填好上面的服务器地址和访问令牌、点「保存」。");
    return;
  }
  sayTg("保存中…");
  try {
    const response = await fetch(serverUrl.replace(/\/+$/, "") + "/api/extension/telegram/destinations", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: "Bearer " + apiToken },
      body: JSON.stringify({ chat_id: chatId, bot_token: botToken }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || ("服务端返回 " + response.status));
    sayTg("已保存，生效中：" + data.chat_id);
    tgBotTokenInput.value = "";
  } catch (error) {
    sayTg("保存失败：" + error.message);
  }
});
