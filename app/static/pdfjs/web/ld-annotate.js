// ScholarMind：在 pdf.js 阅读器里加一个「保存到文献库」按钮。
// 批注由 pdf.js 的批注编辑器（高亮、文字、画线、图章）做在 PDF 里，保存时把整份带批注的 PDF 交回服务器，
// 服务器换掉这条附件的内容（并更新网盘上的文件）。参数：?saveUrl=<提交地址>&base=<当前内容的摘要>
const params = new URLSearchParams(location.search);
const saveUrl = params.get("saveUrl");
let base = params.get("base") || "";

function toast(text, bad) {
  let box = document.getElementById("ldToast");
  if (!box) {
    box = document.createElement("div");
    box.id = "ldToast";
    box.style.cssText = "position:fixed;left:50%;top:48px;transform:translateX(-50%);z-index:99999;padding:8px 16px;border-radius:6px;color:#fff;font:14px sans-serif;max-width:70vw";
    document.body.appendChild(box);
  }
  box.style.background = bad ? "#c0392b" : "#2b8a3e";
  box.textContent = text;
  box.style.display = "block";
  clearTimeout(box._t);
  box._t = setTimeout(() => (box.style.display = "none"), bad ? 12000 : 4000);
}

async function save(button) {
  const app = window.PDFViewerApplication;
  button.disabled = true;
  try {
    const bytes = await app.pdfDocument.saveDocument();
    const form = new FormData();
    form.append("file", new Blob([bytes], { type: "application/pdf" }), "annotated.pdf");
    form.append("base_digest", base);
    const response = await fetch(saveUrl, { method: "POST", body: form, credentials: "same-origin" });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
      toast(result.detail || `保存失败（${response.status}）`, true);
      return;
    }
    base = result.digest || base;
    toast(result.warning || (result.changed ? "已保存到文献库" : "没有改动，无需保存"), Boolean(result.warning));
  } catch (error) {
    toast(`保存失败：${error}`, true);
  } finally {
    button.disabled = false;
  }
}

if (saveUrl) {
  const app = window.PDFViewerApplication;
  app.initializedPromise.then(() => {
    const right = document.getElementById("toolbarViewerRight");
    const button = document.createElement("button");
    button.className = "toolbarButton";
    button.type = "button";
    button.textContent = "保存";
    button.title = "保存到文献库：把批注写进这个 PDF（网盘上的文件也会更新）";
    button.style.cssText = "flex:none;width:auto;min-width:56px;white-space:nowrap;padding:0 12px;font-size:14px;line-height:28px;color:#fff;background:#2b8a3e;border-radius:4px;margin-right:6px";
    button.addEventListener("click", () => save(button));
    right.prepend(button);
  });
}
