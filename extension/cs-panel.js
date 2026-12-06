// 页面内面板：v1 `content.js` 的面板能力搬回来（见
// `refs/browser-extension-v3-revival.md` P2），加两条 v1 没有的新按钮
// （手动打标签/手动选文件夹）。
//
// 和 `background.js` 的取件命令循环**完全独立**——那条链路"不往出版商/验证码
// 页面注入脚本"是为了不打扰正在进行的取件判定（CAPTCHA 检测靠后台重爬，不靠
// 读这个标签页的 DOM）。这个文件管的是另一件事：给用户一个"这篇文章在不在库
// 里、要不要现在处理它"的入口，用户没点任何按钮之前，它只读页面上公开的
// meta/JSON-LD（和 Google Scholar 等网站自己的「加入文献管理器」按钮做的事
// 一样），不读、不影响取件判定用到的任何信号。
//
// 两种运行模式，靠当前 URL 是不是服务端自己的"文献库"页面区分：
//   - 文献库页面：只响应 background 发来的 `get_library_selection` 查询，
//     读 `.work-select:checked`（P4 选中覆盖），不渲染面板。
//   - 其它任何页面：检测是不是论文/书，是就渲染浮动面板。
(() => {
  const DOI_RE = /\b10\.\d{4,9}\/[-._;()/:A-Z0-9]+\b/i;
  const ARTICLE_TYPES = new Set(["article", "scholarlyarticle", "journalarticle", "newsarticle"]);

  function text(value) {
    return String(value || "").replace(/\s+/g, " ").trim();
  }

  function metaValues(selectors) {
    const values = [];
    for (const selector of selectors) {
      for (const node of document.querySelectorAll(selector)) {
        const value = text(node.getAttribute("content") || node.textContent);
        if (value && !values.includes(value)) values.push(value);
      }
    }
    return values;
  }

  function firstMeta(selectors) {
    return metaValues(selectors)[0] || "";
  }

  function normalizeDoi(value) {
    const raw = text(value).replace(/^https?:\/\/(?:dx\.)?doi\.org\//i, "");
    const match = raw.match(DOI_RE);
    return match ? match[0].replace(/[.,;\])]$/, "").toLowerCase() : "";
  }

  function jsonLd() {
    const values = [];
    for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        const value = JSON.parse(script.textContent || "null");
        values.push(...(Array.isArray(value) ? value : [value]));
      } catch (_error) {
        // 第三方 JSON-LD 格式错误不该让整个检测中断。
      }
    }
    return values.filter((value) => value && typeof value === "object");
  }

  function jsonLdValue(values, key) {
    for (const value of values) {
      const found = value[key];
      if (typeof found === "string" && text(found)) return text(found);
    }
    return "";
  }

  function jsonLdCreators(values) {
    const creators = [];
    for (const value of values) {
      const authors = Array.isArray(value.author) ? value.author : value.author ? [value.author] : [];
      for (const author of authors) {
        const name = text(typeof author === "string" ? author : author?.name);
        if (name && !creators.includes(name)) creators.push(name);
      }
    }
    return creators;
  }

  function detect() {
    const jsonValues = jsonLd();
    const canonical = firstMeta(['link[rel="canonical"]']);
    const doi = normalizeDoi(
      firstMeta(['meta[name="citation_doi"]', 'meta[name="dc.identifier"]', 'meta[property="citation_doi"]']) ||
        canonical || location.href
    );
    const pmid = firstMeta(['meta[name="citation_pmid"]']);
    const isbn = text(firstMeta(['meta[name="citation_isbn"]', 'meta[name="isbn"]', 'meta[property="book:isbn"]']))
      .replace(/[^0-9Xx]/g, "");
    const jsonType = jsonLdValue(jsonValues, "@type").toLowerCase();
    const title = firstMeta(['meta[name="citation_title"]', 'meta[property="og:title"]']) ||
      jsonLdValue(jsonValues, "headline") || text(document.title);
    const abstract = firstMeta(['meta[name="citation_abstract"]', 'meta[name="description"]']) ||
      jsonLdValue(jsonValues, "description");
    const authorsFromMeta = metaValues(['meta[name="citation_author"]', 'meta[name="dc.creator"]']);
    const authors = authorsFromMeta.length ? authorsFromMeta : jsonLdCreators(jsonValues);
    const containerTitle = firstMeta(['meta[name="citation_journal_title"]', 'meta[property="og:site_name"]']) ||
      jsonLdValue(jsonValues, "isPartOf");
    const dateText = firstMeta(['meta[name="citation_publication_date"]', 'meta[name="citation_date"]']) ||
      jsonLdValue(jsonValues, "datePublished");
    const year = (dateText.match(/\d{4}/) || [])[0];
    const isBook = Boolean(isbn) || jsonType === "book" || jsonType === "bookseries";
    const isArticle = Boolean(doi) || Boolean(containerTitle) || ARTICLE_TYPES.has(jsonType);
    const itemType = isBook ? "book" : isArticle ? "journalArticle" : "webpage";
    return {
      item_type: itemType,
      title: title || document.title || "",
      authors,
      year: year ? Number(year) : null,
      container_title: containerTitle || null,
      abstract: abstract || null,
      doi: doi || null,
      pmid: pmid || null,
      url: canonical || location.href,
    };
  }

  // ── 模式判断：这是不是服务端自己的文献库页面 ──────────────────────────
  //
  // 只能靠 `window.location` 判断，不能靠扩展的 `serverUrl` 配置值做精确域名
  // 比较（content script 拿不到 `chrome.storage` 之外的扩展状态时还得先问
  // background，多一次来回）；但库页面的路径形状是固定的（`/l/<slug>/`），
  // 靠路径判断足够、而且不用等那次来回。
  const isLibraryPage = /\/l\/[^/]+\/?/.test(location.pathname);

  if (isLibraryPage) {
    chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
      if (!message || message.type !== "get_library_selection") return false;
      const checked = Array.from(document.querySelectorAll("input.work-select:checked"));
      if (checked.length !== 1) {
        // 0 条或 ≥2 条都不构成覆盖——见 P4 设计："恰好 1 个勾中才用"。
        sendResponse({ work_id: null });
        return true;
      }
      const input = checked[0];
      const row = input.closest(".work-card");
      const title = row ? text(row.querySelector(".work-title-line")?.textContent) : "";
      sendResponse({ work_id: Number(input.value), title });
      return true;
    });
    return; // 文献库页面不渲染浮动面板。
  }

  // ── 普通页面：检测 + 徽章 ──────────────────────────────────────────────
  //
  // 2026-11-18 改成这样：用户要求把菜单从"页面上浮出一个框"换成"点工具栏图标
  // 弹出来"（见 `popup.html`/`popup.js`），这里不再渲染任何可见 UI——只管
  // 检测 + 把结果报给 background 去设徽章，以及回答 popup/右键菜单问的
  // "这页检测到了什么"。出版商页面 CSS 污染问题随之连带解决（没有 UI 元素
  // 挂在页面上，自然不会被影响），不需要再维护 Shadow DOM 那套隔离。

  const detected = detect();
  // 没有任何学术信号（DOI/ISBN/期刊/JSON-LD 文章或书类型）就不继续——不对每个
  // 随便打开的网页都标徽章。和 v1 不同的地方：v1 对无 DOI 网页也会处理（当成
  // webpage 条目），这次按用户确认的范围收紧，只处理识别得出的论文/书。
  if (detected.item_type === "webpage" && !detected.doi) {
    return;
  }

  let currentWork = null; // {work_id, title, library_url, chat_url, has_main_pdf, has_ai_review, main_pdf_view_url} | null

  function send(type, payload) {
    return new Promise((resolve) => {
      chrome.runtime.sendMessage({ type, payload }, (response) => resolve(response));
    });
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message) return false;
    if (message.type === "get_current_work") {
      sendResponse(currentWork);
      return true;
    }
    if (message.type === "get_panel_data") {
      // `popup.js` 打开时问"这页是什么"——给加入文献库用的 `detected`，和
      // 已经问过一次、缓存住的 `currentWork`（避免每次开 popup 都重新查一遍
      // `library/state`）。
      sendResponse({ detected, currentWork });
      return true;
    }
    return false;
  });

  (async () => {
    const state = await send("panel_state", detected);
    if (state && state.in_library) {
      currentWork = {
        work_id: state.work.work_id, title: state.work.title,
        library_url: state.work.library_url, chat_url: state.work.chat_url,
        has_main_pdf: state.work.has_main_pdf, has_ai_review: state.work.has_ai_review,
        main_pdf_view_url: state.work.main_pdf_view_url,
      };
    }
    // `panel_state` 的 background 处理器会顺手用这条消息的 `sender.tab.id`
    // 设徽章（见 `background.js`）——这里不用再单发一条"设徽章"的消息。
  })();
})();
