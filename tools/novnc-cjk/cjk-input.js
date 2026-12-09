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
box.placeholder = "先在远程画面里点好输入框；这里打字或粘贴，回车发送，Ctrl+回车换行；框里没字时退格/方向键直接作用到远程";
box.style.cssText = "width:100%;box-sizing:border-box;font-size:15px;color:#111;background:#fff";
const note = document.createElement("div");
note.style.cssText = "font-size:12px;color:#555;margin-top:4px";
const auto = document.createElement("label");
auto.style.cssText = "display:block;font-size:12px;color:#555;margin-top:4px;cursor:pointer";
const autoBox = document.createElement("input");
autoBox.type = "checkbox";
autoBox.checked = localStorage.getItem("ldCjkAuto") !== "0";
autoBox.addEventListener("change", () => localStorage.setItem("ldCjkAuto", autoBox.checked ? "1" : "0"));
auto.append(autoBox, " 光标一进输入框就自动弹出（Esc 收起并回到远程画面）");
panel.append(box, note, auto);
document.body.append(panel, toggle);

function show() {
    panel.style.display = "block";
    box.focus();
}

function hide() {
    panel.style.display = "none";
    if (UI.rfb) UI.rfb.focus();   // 键盘交还远程画面
}

toggle.addEventListener("click", () => (panel.style.display === "none" ? show() : hide()));

// 框里没字时转给远程的按键（X11 keysym）
const FORWARD_KEYS = {
    Backspace: 0xff08, Delete: 0xffff, ArrowLeft: 0xff51, ArrowRight: 0xff53,
    ArrowUp: 0xff52, ArrowDown: 0xff54, Home: 0xff50, End: 0xff57,
};

// 弹出时带进来的远程输入框原有内容；null = 框里本来没字（或太长没带），发送时只是粘贴
let original = null;

function clearRemote() {
    const rfb = UI.rfb;
    rfb.sendKey(0xffe3, "ControlLeft", true);
    rfb.sendKey(0x61, "KeyA", true);
    rfb.sendKey(0x61, "KeyA", false);
    rfb.sendKey(0xffe3, "ControlLeft", false);
    rfb.sendKey(0xff08);
}

let seq = 0;
function send() {
    const text = box.value;
    if (!UI.rfb) { note.textContent = "还没连上远程桌面"; return; }
    if (original !== null && text === original) { box.value = ""; original = null; if (autoBox.checked) hide(); return; }
    if (original !== null && !text) {          // 把原有内容删光了
        clearRemote();
        box.value = ""; original = null;
        note.textContent = "已清空远程输入框";
        if (autoBox.checked) hide();
        return;
    }
    if (!text) return;
    const bytes = new TextEncoder().encode(text);
    let binary = "";
    for (const b of bytes) binary += String.fromCharCode(b);
    seq += 1;
    const mode = original !== null ? "R" : "";   // R = 替换远程输入框里的全部内容
    UI.rfb.clipboardPasteFrom(`LDCJK:${mode}${Date.now()}-${seq}:${btoa(binary)}`);
    box.value = "";
    original = null;
    note.textContent = `已发送 ${[...text].length} 个字`;
    if (autoBox.checked) hide();
}

for (const type of ["keydown", "keyup", "keypress"]) {
    box.addEventListener(type, (event) => {
        event.stopPropagation();   // 别让 noVNC 把这里的按键也送到远程
        if (type === "keydown" && event.key === "Escape") hide();
        // 框里是空的时候，删除键和方向键直接作用到远程（删掉刚送进去的字、挪光标）
        const forwarded = FORWARD_KEYS[event.key];
        if (type === "keydown" && forwarded && !box.value && UI.rfb && !event.isComposing) {
            event.preventDefault();
            UI.rfb.sendKey(forwarded);
        }
        if (type === "keydown" && event.key === "Enter" && !event.isComposing && event.keyCode !== 229) {
            event.preventDefault();
            if (event.ctrlKey || event.metaKey || event.shiftKey) box.setRangeText("\n", box.selectionStart, box.selectionEnd, "end");
            else send();                // 回车发送；Ctrl/⌘/Shift+回车换行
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
        if (raw.startsWith("LDFOCUS:")) {      // 远程浏览器里光标进了输入框
            if (!autoBox.checked) return;
            const body = raw.split(":", 3)[2] || "-";
            original = null;
            box.value = "";
            if (body !== "-") {                 // 把远程输入框里现有的内容带进来，方便改
                try {
                    const text = new TextDecoder().decode(Uint8Array.from(atob(body), (c) => c.charCodeAt(0)));
                    if (text) { box.value = text; original = text; }
                } catch (e) { /* 内容没带过来：当作空框 */ }
            }
            note.textContent = original !== null ? "已带入输入框里现有的内容，改完回车会替换整段" : "";
            show();
            box.setSelectionRange(box.value.length, box.value.length);
            return;
        }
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
