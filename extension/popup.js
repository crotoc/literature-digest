// 工具栏弹窗：点扩展图标弹出来的菜单（2026-11-18 从"页面上浮出一个框"换成
// 这个，见 `cs-panel.js` 文件头的说明）。这个页面本身就是扩展的特权上下文，
// 不需要 Shadow DOM 隔离——不存在"出版商页面 CSS 渗进来"这个问题，因为它根本
// 不挂在那个页面的 DOM 上。

const titleEl = document.getElementById("title");
const buttonsEl = document.getElementById("buttons");
const statusEl = document.getElementById("status");

function status(message) {
  statusEl.textContent = message;
}

function send(type, payload) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type, payload }, (response) => resolve(response));
  });
}

function row(label, onClick, { muted = false } = {}) {
  const button = document.createElement("button");
  button.textContent = label;
  button.className = "ld-row" + (muted ? " ld-muted" : "");
  button.addEventListener("click", onClick);
  return button;
}

document.getElementById("openOptions").addEventListener("click", () => {
  chrome.runtime.openOptionsPage();
});

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

async function main() {
  const tab = await activeTab();
  if (!tab?.id) {
    status("没有找到当前页面。");
    return;
  }

  let data;
  try {
    data = await chrome.tabs.sendMessage(tab.id, { type: "get_panel_data" });
  } catch (_error) {
    data = null;
  }

  if (!data || !data.detected) {
    titleEl.textContent = "literature-digest";
    status("这个页面上没有检测到论文/书——刷新一下文章页再试，或者这页本来就不是文献。");
    return;
  }

  const { detected } = data;
  let currentWork = data.currentWork || null;

  function renderButtons() {
    document.body.classList.remove("ld-wide");
    buttonsEl.innerHTML = "";
    titleEl.textContent = currentWork ? "✓ 已在文献库中" : "literature-digest";
    if (!currentWork) {
      buttonsEl.append(row("加入文献库", onAdd));
      return;
    }
    buttonsEl.append(row("在文献库中查看", () => openServerPath(currentWork.library_url)));
    buttonsEl.append(
      row(currentWork.has_main_pdf ? "下载全文 ✓" : "下载全文", onDownloadOrView)
    );
    buttonsEl.append(
      row(currentWork.has_ai_review ? "AI 点评 / 标签 ✓" : "AI 点评 / 标签", onOpenReviewPanel)
    );
    buttonsEl.append(row("AI 聊天", () => openServerPath(currentWork.chat_url)));
    buttonsEl.append(row("发送消息", onSendTelegram));
  }

  async function openServerPath(path) {
    const { serverUrl } = await chrome.storage.local.get(["serverUrl"]);
    if (!serverUrl) {
      status("还没配置服务器地址——点下面「设置」。");
      return;
    }
    chrome.tabs.create({ url: serverUrl.replace(/\/+$/, "") + path });
  }

  async function onAdd() {
    status("正在加入文献库…");
    const resp = await send("panel_add", detected);
    if (!resp || resp.error) {
      status("失败：" + (resp?.error || "未知错误"));
      return;
    }
    currentWork = {
      work_id: resp.work_id, title: detected.title, library_url: resp.library_url, chat_url: resp.chat_url,
      has_main_pdf: resp.has_main_pdf, has_ai_review: resp.has_ai_review, main_pdf_view_url: resp.main_pdf_view_url,
    };
    // 和 `cs-panel.js` 里 `panel_state` 那条自动刷新徽章不是同一条消息，这里
    // 直接设——popup 本身就有 `chrome.action` 权限，不用再绕 background 一圈。
    chrome.action.setBadgeBackgroundColor({ tabId: tab.id, color: "#067647" });
    chrome.action.setBadgeText({ tabId: tab.id, text: "✓" });
    status(resp.created ? "已加入文献库" : "已在文献库中");
    renderButtons();
  }

  // 已经有主 PDF 就直接开那个文件本身看，不重新触发下载流程——和"加入
  // 文献库"判断"在不在库里"同一个思路，`has_main_pdf`/`main_pdf_view_url`
  // 都是 `/library/state` 顺带查出来的（见 `works.py`）。
  async function onDownloadOrView() {
    if (currentWork.has_main_pdf && currentWork.main_pdf_view_url) {
      openServerPath(currentWork.main_pdf_view_url);
      return;
    }
    status("正在下载全文…");
    const resp = await send("panel_download", { work_id: currentWork.work_id });
    if (!resp || resp.error) {
      status("失败：" + (resp?.error || "未知错误"));
      return;
    }
    status(resp.status === "succeeded" ? "下载成功" : resp.status === "awaiting_extension" ? "撞墙，等待处理" : "没有取到：" + (resp.reason || ""));
    if (resp.status === "succeeded") {
      currentWork.has_main_pdf = true;
      renderButtons();
    }
  }

  // AI 点评 / 标签：和卡片上那一整个 `work-panel-ai` 面板是同一套功能，
  // 不是另起一套 UI——卡片是「点评/重新点评」+「AI 标签」两个独立按钮 +
  // 本次 AI 标签勾选 + 手动加标签，这里原样搬一遍，背后调的是同一批扩展
  // API（`/ai/assess`、`/ai/tag`、`/ai/sections`、`/tags/*`）。
  async function onOpenReviewPanel() {
    status(currentWork.has_ai_review ? "读取点评结果…" : "还没点评过——先点下面「AI 点评」或「AI 标签」。");
    let sections = [];
    let tags = [];
    if (currentWork.has_ai_review) {
      const resp = await send("panel_ai_sections", { work_id: currentWork.work_id });
      if (!resp || resp.error) {
        status("失败：" + (resp?.error || "未知错误"));
        return;
      }
      sections = resp.sections;
      tags = resp.tags;
    } else {
      const resp = await send("panel_tags_for_work", { work_id: currentWork.work_id });
      if (resp && !resp.error) tags = resp.tags;
      status("还没点评过——先点下面「AI 点评」或「AI 标签」。");
    }
    renderReviewPanel({ sections, tags });
  }

  function renderReviewPanel({ sections, tags }) {
    document.body.classList.add("ld-wide");
    buttonsEl.innerHTML = "";

    // 「返回」和两个触发按钮放在最上面，不跟内容一起往下排——点评小节/
    // 标签清单长短不定，常常要滚才看得到最底下，而"回到主菜单"这个动作
    // 不该跟着陪绑（用户反馈："还需要往下翻才能看到所有按钮"）。
    const topRow = document.createElement("div");
    topRow.style.cssText = "display:flex;gap:6px;";
    topRow.append(row("返回", renderButtons, { muted: true }));
    buttonsEl.append(topRow);

    const triggerRow = document.createElement("div");
    triggerRow.style.cssText = "display:flex;gap:6px;margin-top:6px;";
    const assessBtn = row(sections.length ? "重新点评" : "AI 点评", async () => {
      status("AI 正在点评…");
      const resp = await send("panel_assess", { work_id: currentWork.work_id });
      if (!resp || resp.error) {
        status("失败：" + (resp?.error || "未知错误"));
        return;
      }
      currentWork.has_ai_review = true;
      status("点评完成");
      renderSections(sectionsBox, resp.sections);
      renderTagManagement(tagsBox, resp.tags);
    });
    assessBtn.style.flex = "1";
    const tagBtn = row("AI 标签", async () => {
      status("AI 正在打标签…");
      const resp = await send("panel_ai_tag", { work_id: currentWork.work_id });
      if (!resp || resp.error) {
        status("失败：" + (resp?.error || "未知错误"));
        return;
      }
      status("打标签完成");
      renderTagManagement(tagsBox, resp.tags);
    });
    tagBtn.style.flex = "1";
    triggerRow.append(assessBtn, tagBtn);
    buttonsEl.append(triggerRow);

    const sectionsBox = document.createElement("div");
    sectionsBox.className = "ld-sections";
    sectionsBox.style.cssText = "margin-top:6px;";
    buttonsEl.append(sectionsBox);
    renderSections(sectionsBox, sections);

    const tagsBox = document.createElement("div");
    buttonsEl.append(tagsBox);
    renderTagManagement(tagsBox, tags);

    // 文件夹管理合并进这个面板（用户反馈："把手动文件夹合并到 AI 标签里面
    // 去"），接在标签下面——不再是主菜单里单独一个"手动选文件夹…"入口。
    const foldersBox = document.createElement("div");
    buttonsEl.append(foldersBox);
    renderFolderManagement(foldersBox);
  }

  // 每节一个可编辑文本框 + 保存按钮——和卡片 AI 面板里的 `ai-section` 一模
  // 一样：不做"点一下才能编辑"那层，改完按保存才生效（`panel_ai_section_save`
  // 包的是 `domain.ai_reviews.save_section_body`，和卡片走同一个底层函数）。
  function renderSections(container, sections) {
    container.innerHTML = "";
    // 没点评过就什么都不画——不留"还没有点评小节"这句占位（用户反馈：
    // "没有 AI 点评的时候就显示点评/标签按钮，不显示文章总结"），点评/
    // 标签按钮已经在上面的 `triggerRow` 里了，这里空着就行。
    if (!sections.length) return;
    for (const section of sections) {
      const box = document.createElement("div");
      box.style.cssText = "margin-bottom:6px;";
      const heading = document.createElement("strong");
      heading.textContent = section.heading;
      heading.style.cssText = "display:block;font-size:0.85rem;margin-bottom:2px;";
      const textarea = document.createElement("textarea");
      textarea.value = section.body;
      textarea.rows = 3;
      // `font: inherit` 是必须的——textarea 默认不继承 body 的字体，用浏览器
      // 自己的控件默认字体（通常更宽），同样的字数换算出来的行数比实际需要
      // 的多，撑出一大截空白。上限 260px（约 10-12 行）：比原来 3 行好读
      // 很多，又不会把下面的按钮推到一屏之外——真要更长的内容靠框内自己的
      // 滚动条，不靠撑爆整个弹窗。
      textarea.style.cssText = "width:100%;box-sizing:border-box;padding:4px;border:1px solid #d7dde3;border-radius:4px;font:inherit;max-height:260px;overflow-y:auto;resize:vertical;";
      const autoGrow = () => {
        textarea.style.height = "auto";
        textarea.style.height = Math.min(textarea.scrollHeight, 260) + "px";
      };
      textarea.addEventListener("input", autoGrow);
      requestAnimationFrame(autoGrow);
      const saveBtn = row("保存", async () => {
        const resp = await send("panel_ai_section_save", {
          work_id: currentWork.work_id, section_id: section.id, body: textarea.value,
        });
        status(resp && !resp.error ? "「" + section.heading + "」存好了" : "失败：" + (resp?.error || "未知错误"));
      }, { muted: true });
      box.append(heading, textarea, saveBtn);
      container.append(box);
    }
  }

  // 标签管理：和文献库页面工具栏的"标签▾"同一套交互（用户点名要求对齐）——
  // 搜索框过滤 + 列出**库里全部标签**（不是只列已经打上的），勾哪个就是
  // 打哪个，取消勾选就是摘；搜索框打的字如果和任何已有标签都不完全同名，
  // 下面浮出"＋新建标签"。和工具栏那个三态切换本质是同一件事的单篇版——
  // 这里只有一篇文献，"全部打/部分打"的三态收缩成"打/没打"的二态。
  // AI 贴的那些带 ✨ 标记，取消勾选时后端会顺手判断孤儿标签要不要整个删掉
  // （`panel_untag` 包的 `remove_tag_from_work` 已经按 `origin` 分流，这里
  // 不用关心是谁贴的，统一调同一个接口）。
  async function renderTagManagement(container, appliedTags) {
    container.innerHTML = "加载中…";
    const appliedMap = new Map(appliedTags.map((t) => [t.id, t.ai]));
    const allResp = await send("panel_list_tags", {});
    const allTags = allResp?.tags ? [...allResp.tags] : [];
    for (const t of appliedTags) {
      if (!allTags.some((x) => x.id === t.id)) allTags.push({ id: t.id, name: t.name });
    }

    container.innerHTML = "";
    const label = document.createElement("div");
    label.textContent = "标签";
    label.style.cssText = "font-weight:600;margin:6px 0 4px;";
    container.append(label);

    const searchInput = document.createElement("input");
    searchInput.placeholder = "搜索或新建标签…";
    searchInput.style.cssText = "width:100%;padding:4px;box-sizing:border-box;border:1px solid #d7dde3;border-radius:4px;margin-bottom:4px;";
    container.append(searchInput);

    const list = document.createElement("div");
    list.className = "ld-tag-list";
    container.append(list);

    // 没有完全匹配的标签时，这里只是个提示——不是按钮，新建靠在搜索框里
    // 按 Enter（用户反馈"不要下面那个新建标签的按钮"）。
    const createHint = document.createElement("div");
    createHint.className = "muted";
    createHint.hidden = true;
    createHint.style.cssText = "font-size:0.8rem;margin-top:2px;";
    container.append(createHint);

    // 排序：已经打上的（手动+AI 混一块，不分组）放最前面，剩下没打的按
    // 字母顺序——用户要求的形状，比分两个框简单，也不用维护"哪个属于哪组"
    // 的边界。排序只在筛选/重新渲染时算一次，勾选框切换本身不触发重排——
    // 正在连续点好几个的时候列表跳着动比"等会再变"更烦。
    function renderList() {
      const q = searchInput.value.trim().toLowerCase();
      list.innerHTML = "";
      const filtered = allTags
        .filter((t) => !q || t.name.toLowerCase().includes(q))
        .slice()
        .sort((a, b) => {
          const appliedDiff = (appliedMap.has(b.id) ? 1 : 0) - (appliedMap.has(a.id) ? 1 : 0);
          return appliedDiff || a.name.localeCompare(b.name);
        });
      if (!filtered.length) {
        list.textContent = q ? "没有匹配的标签" : "（库里还没有标签）";
      }
      for (const tag of filtered) {
        const applied = appliedMap.has(tag.id);
        const line = document.createElement("label");
        line.className = "ld-tag-row";
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = applied;
        checkbox.addEventListener("change", async () => {
          checkbox.disabled = true;
          const resp = checkbox.checked
            ? await send("panel_tag", { work_id: currentWork.work_id, tag_id: tag.id })
            : await send("panel_untag", { work_id: currentWork.work_id, tag_id: tag.id });
          checkbox.disabled = false;
          if (!resp || resp.error) {
            status("失败：" + (resp?.error || "未知错误"));
            checkbox.checked = !checkbox.checked;
            return;
          }
          if (checkbox.checked) appliedMap.set(tag.id, false);
          else appliedMap.delete(tag.id);
          mark.hidden = !(appliedMap.has(tag.id) && appliedMap.get(tag.id));
        });
        const mark = document.createElement("span");
        mark.className = "ld-tag-ai";
        mark.textContent = "✨";
        mark.hidden = !(applied && appliedMap.get(tag.id));
        const name = document.createElement("span");
        name.className = "ld-tag-name";
        name.textContent = tag.name;
        line.append(checkbox, mark, name);
        list.append(line);
      }
      const exact = allTags.some((t) => t.name.toLowerCase() === q);
      createHint.hidden = !q || exact;
      createHint.textContent = "没有「" + searchInput.value.trim() + "」——按 Enter 新建";
    }

    async function createFromSearch() {
      const name = searchInput.value.trim();
      if (!name) return;
      if (allTags.some((t) => t.name.toLowerCase() === name.toLowerCase())) return; // 已有同名，交给勾选框
      searchInput.disabled = true;
      const resp = await send("panel_tag", { work_id: currentWork.work_id, name });
      searchInput.disabled = false;
      if (!resp || resp.error) {
        status("失败：" + (resp?.error || "未知错误"));
        return;
      }
      allTags.push({ id: resp.tag_id, name });
      appliedMap.set(resp.tag_id, false);
      searchInput.value = "";
      renderList();
    }

    searchInput.addEventListener("input", renderList);
    searchInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") createFromSearch();
    });

    renderList();
  }

  // 发的是 AI 点评的内容（用户点名要求：点评用哪几个模板是设置页配的，发的
  // 就是这次点评实际写出来的那几节，不是标题+链接两行字）。没点评过就老实
  // 退回标题+链接——不该为了凑内容去现场触发一次点评（那是"AI 点评"按钮
  // 自己的事）。链接留在末尾，想继续追问就点进去。
  async function onSendTelegram() {
    status("正在发送…");
    let text = detected.title;
    if (currentWork.has_ai_review) {
      const sectionsResp = await send("panel_ai_sections", { work_id: currentWork.work_id });
      const sections = sectionsResp && !sectionsResp.error ? sectionsResp.sections : [];
      if (sections.length) {
        text += "\n\n" + sections.map((s) => `${s.heading}：\n${s.body}`).join("\n\n");
      }
    }
    text += "\n\n" + currentWork.chat_url;
    const resp = await send("panel_send_telegram", { text });
    if (!resp || resp.status !== "success") {
      status("发送失败：" + (resp?.reason || "未知错误"));
      return;
    }
    status("已发送");
  }

  // 文件夹管理：和标签管理（`renderTagManagement`）同一套交互，接在它下面
  // ——一篇文献本来就能同时在好几个文件夹里（`WorkFolder` 是 work×folder
  // 的多对多关联），所以这里也是多选勾选框，不是单选；排序、搜索过滤、
  // Enter 新建都是同一个模式，没有再另起一套。合并进 AI 面板之后不再是
  // 主菜单里单独的"手动选文件夹…"入口（用户反馈），所以没有自己的"返回"
  // ——面板最上面那个"返回"管这整块。
  async function renderFolderManagement(container) {
    container.innerHTML = "加载中…";
    const [allResp, appliedResp] = await Promise.all([
      send("panel_list_folders", {}),
      send("panel_folders_for_work", { work_id: currentWork.work_id }),
    ]);
    const allFolders = allResp?.folders ? [...allResp.folders] : [];
    const appliedIds = new Set((appliedResp?.folders || []).map((f) => f.id));

    container.innerHTML = "";
    const label = document.createElement("div");
    label.textContent = "文件夹";
    label.style.cssText = "font-weight:600;margin:6px 0 4px;";
    container.append(label);

    const searchInput = document.createElement("input");
    searchInput.placeholder = "搜索或新建文件夹…";
    searchInput.style.cssText = "width:100%;padding:4px;box-sizing:border-box;border:1px solid #d7dde3;border-radius:4px;margin-bottom:4px;";
    container.append(searchInput);

    const list = document.createElement("div");
    list.className = "ld-tag-list";
    container.append(list);

    const createHint = document.createElement("div");
    createHint.className = "muted";
    createHint.hidden = true;
    createHint.style.cssText = "font-size:0.8rem;margin-top:2px;";
    container.append(createHint);

    function renderList() {
      const q = searchInput.value.trim().toLowerCase();
      list.innerHTML = "";
      const filtered = allFolders
        .filter((f) => !q || f.path.toLowerCase().includes(q))
        .slice()
        .sort((a, b) => {
          const appliedDiff = (appliedIds.has(b.id) ? 1 : 0) - (appliedIds.has(a.id) ? 1 : 0);
          return appliedDiff || a.path.localeCompare(b.path);
        });
      if (!filtered.length) {
        list.textContent = q ? "没有匹配的文件夹" : "（库里还没有文件夹）";
      }
      for (const folder of filtered) {
        const line = document.createElement("label");
        line.className = "ld-tag-row";
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = appliedIds.has(folder.id);
        checkbox.addEventListener("change", async () => {
          checkbox.disabled = true;
          const resp = checkbox.checked
            ? await send("panel_folder", { work_id: currentWork.work_id, folder_path: folder.path })
            : await send("panel_unfolder", { work_id: currentWork.work_id, folder_id: folder.id });
          checkbox.disabled = false;
          if (!resp || resp.error) {
            status("失败：" + (resp?.error || "未知错误"));
            checkbox.checked = !checkbox.checked;
            return;
          }
          if (checkbox.checked) appliedIds.add(folder.id);
          else appliedIds.delete(folder.id);
        });
        const name = document.createElement("span");
        name.className = "ld-tag-name";
        name.textContent = "📁 " + folder.path;
        line.append(checkbox, name);
        list.append(line);
      }
      const exact = allFolders.some((f) => f.path.toLowerCase() === q);
      createHint.hidden = !q || exact;
      createHint.textContent = "没有「" + searchInput.value.trim() + "」——按 Enter 新建";
    }

    async function createFromSearch() {
      const path = searchInput.value.trim();
      if (!path) return;
      if (allFolders.some((f) => f.path.toLowerCase() === path.toLowerCase())) return;
      searchInput.disabled = true;
      const resp = await send("panel_folder", { work_id: currentWork.work_id, folder_path: path });
      searchInput.disabled = false;
      if (!resp || resp.error) {
        status("失败：" + (resp?.error || "未知错误"));
        return;
      }
      allFolders.push({ id: resp.folder_id, path });
      appliedIds.add(resp.folder_id);
      searchInput.value = "";
      renderList();
    }

    searchInput.addEventListener("input", renderList);
    searchInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") createFromSearch();
    });

    renderList();
  }

  renderButtons();
}

main();
