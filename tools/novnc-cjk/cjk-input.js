// noVNC 页面上的「中文输入」框。在**你自己电脑**上用自己的输入法打字，回车送进远程桌面
// （粘贴到远程当前光标处）。要先在远程画面里点一下目标输入框。配套 cjk_paste.py。
import UI from "./ui.js";

const toggle = document.createElement("button");
toggle.type = "button";
toggle.textContent = "中文输入";
toggle.style.cssText = "position:fixed;right:12px;bottom:12px;z-index:10000;padding:6px 12px;" +
    "border:0;border-radius:6px;background:#2563eb;color:#fff;font-size:14px;cursor:pointer;opacity:.85";

const panel = document.createElement("div");
panel.style.cssText = "position:fixed;right:12px;bottom:52px;z-index:10000;width:min(420px,90vw);" +
    "display:none;padding:8px;border-radius:8px;background:#fff;box-shadow:0 4px 20px rgba(0,0,0,.35)";
const box = document.createElement("textarea");
box.rows = 3;
box.placeholder = "先在远程画面里点好输入框；这里打字或粘贴，回车发送，Shift+回车换行";
box.style.cssText = "width:100%;box-sizing:border-box;font-size:15px;color:#111;background:#fff";
const note = document.createElement("div");
note.style.cssText = "font-size:12px;color:#555;margin-top:4px";
panel.append(box, note);
document.body.append(panel, toggle);

toggle.addEventListener("click", () => {
    const open = panel.style.display === "none";
    panel.style.display = open ? "block" : "none";
    if (open) box.focus();
});

let seq = 0;
function send() {
    const text = box.value;
    if (!text) return;
    if (!UI.rfb) { note.textContent = "还没连上远程桌面"; return; }
    const bytes = new TextEncoder().encode(text);
    let binary = "";
    for (const b of bytes) binary += String.fromCharCode(b);
    seq += 1;
    UI.rfb.clipboardPasteFrom(`LDCJK:${Date.now()}-${seq}:${btoa(binary)}`);
    box.value = "";
    note.textContent = `已发送 ${[...text].length} 个字`;
}

for (const type of ["keydown", "keyup", "keypress"]) {
    box.addEventListener(type, (event) => {
        event.stopPropagation();   // 别让 noVNC 把这里的按键也送到远程
        if (type === "keydown" && event.key === "Enter" && !event.shiftKey &&
            !event.isComposing && event.keyCode !== 229) {
            event.preventDefault();
            send();
        }
    });
}

// 反方向：远程复制出来的中文是 UTF-8 字节被当成单字节读的，这里改回来
let hooked = null;
setInterval(() => {
    if (!UI.rfb || UI.rfb === hooked) return;
    hooked = UI.rfb;
    hooked.addEventListener("clipboard", (event) => {
        const raw = event.detail.text;
        if ([...raw].some((c) => c.charCodeAt(0) > 255)) return;
        let fixed;
        try {
            fixed = new TextDecoder("utf-8", {fatal: true}).decode(
                Uint8Array.from(raw, (c) => c.charCodeAt(0)));
        } catch (e) { return; }
        const target = document.getElementById("noVNC_clipboard_text");
        if (target && fixed !== raw && !fixed.startsWith("LDCJK:")) target.value = fixed;
    });
}, 1000);
