// noVNC 页面上的「中文输入」框，两种用法：
//  1. 远程浏览器里光标进了文字输入框 → 自动弹出，框里是那个输入框现有的内容，两边**实时同步**：
//     你在框里改（语音、键盘都行），停顿一下远程输入框就跟着变；在远程里直接敲字，框里也跟着变。
//     回车 = 立刻同步并收起，键盘交还远程画面（要提交表单，再在远程里按回车）。
//  2. 手动点右下角按钮打开 → 打字或粘贴，回车把整段粘贴到远程当前光标处。
// 配套 cjk_focus.py（报告焦点和内容）、cjk_paste.py（把框里的内容写回远程）。
import UI from "./ui.js";

const SYNC_DELAY_MS = 600;     // 停手这么久才同步，免得边说边改时远程输入框乱跳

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

// 框里的内容是否和远程输入框实时同步（自动弹出时是；手动打开时不是）
let mirrored = false;
let lastSent = "";             // 最近一次和远程对上的内容
let timer = null;
let composing = false;         // 输入法正在组字时不同步

function show() {
    panel.style.display = "block";
    box.focus();
}

function hide() {
    flush();
    panel.style.display = "none";
    if (UI.rfb) UI.rfb.focus();   // 键盘交还远程画面
}

toggle.addEventListener("click", () => {
    if (panel.style.display === "none") { mirrored = false; note.textContent = ""; show(); } else hide();
});

// 收起之后又点回远程画面：远程输入框其实一直有焦点，没有「新进入」的事件，容器那边不会再通知。
// 所以点完画面请它再看一眼：当前还有输入框在编辑，就再弹一次。
function requestRefresh() {
    if (!autoBox.checked || !UI.rfb || panel.style.display !== "none") return;
    UI.rfb.clipboardPasteFrom(`LDREQ:${Date.now()}`);
}
window.ldCjkRequestRefresh = requestRefresh;
document.addEventListener("mouseup", (event) => {
    if (event.target.tagName === "CANVAS") setTimeout(requestRefresh, 250);   // 等远程先处理完这次点击
});

// 框里没字时转给远程的按键（X11 keysym）
const FORWARD_KEYS = {
    Backspace: 0xff08, Delete: 0xffff, ArrowLeft: 0xff51, ArrowRight: 0xff53,
    ArrowUp: 0xff52, ArrowDown: 0xff54, Home: 0xff50, End: 0xff57,
};

let seq = 0;
// 走剪贴板送一段文字给容器里的 cjk_paste.py；replace=true 是「替换远程输入框的全部内容」
function transmit(text, replace) {
    const bytes = new TextEncoder().encode(text);
    let binary = "";
    for (const b of bytes) binary += String.fromCharCode(b);
    seq += 1;
    const body = text ? btoa(binary) : "-";
    UI.rfb.clipboardPasteFrom(`LDCJK:${replace ? "R" : ""}${Date.now()}-${seq}:${body}`);
}

function flush() {
    clearTimeout(timer);
    timer = null;
    if (!mirrored || !UI.rfb || box.value === lastSent) return;
    lastSent = box.value;
    transmit(box.value, true);
    note.textContent = "已同步到远程输入框";
}

function schedule() {
    if (!mirrored || composing) return;
    clearTimeout(timer);
    timer = setTimeout(flush, SYNC_DELAY_MS);
}

// 手动打开时的老用法：整段粘贴到远程光标处
function paste() {
    const text = box.value;
    if (!text) return;
    if (!UI.rfb) { note.textContent = "还没连上远程桌面"; return; }
    transmit(text, false);
    box.value = "";
    note.textContent = `已发送 ${[...text].length} 个字`;
    if (autoBox.checked) hide();
}

box.addEventListener("input", schedule);
box.addEventListener("compositionstart", () => { composing = true; });
box.addEventListener("compositionend", () => { composing = false; schedule(); });

for (const type of ["keydown", "keyup", "keypress"]) {
    box.addEventListener(type, (event) => {
        event.stopPropagation();   // 别让 noVNC 把这里的按键也送到远程
        if (type === "keydown" && event.key === "Escape") hide();
        // 框里是空的时候，删除键和方向键直接作用到远程（挪光标、删字）
        const forwarded = FORWARD_KEYS[event.key];
        if (type === "keydown" && forwarded && !box.value && UI.rfb && !event.isComposing) {
            event.preventDefault();
            UI.rfb.sendKey(forwarded);
        }
        if (type === "keydown" && event.key === "Enter" && !event.isComposing && event.keyCode !== 229) {
            event.preventDefault();
            if (event.ctrlKey || event.metaKey || event.shiftKey) {
                box.setRangeText("\n", box.selectionStart, box.selectionEnd, "end");   // 回车发送；Ctrl/⌘/Shift+回车换行
                schedule();
            } else if (mirrored) hide();     // 内容早就同步了，回车只是收起
            else paste();
        }
    });
}

function decode(body) {
    if (body === "-" || !body) return "";
    return new TextDecoder().decode(Uint8Array.from(atob(body), (c) => c.charCodeAt(0)));
}

// 远程那边的消息走剪贴板过来。另外：远程复制出来的中文是 UTF-8 字节被当成单字节读的，这里改回来
let hooked = null;
setInterval(() => {
    if (!UI.rfb || UI.rfb === hooked) return;
    hooked = UI.rfb;
    hooked.addEventListener("clipboard", (event) => {
        const raw = event.detail.text;
        if (raw.startsWith("LDFOCUS:")) {      // 远程浏览器里光标进了输入框：带入现有内容并开始同步
            if (!autoBox.checked) return;
            try { box.value = decode(raw.split(":", 3)[2]); } catch (e) { box.value = ""; }
            mirrored = true;
            lastSent = box.value;
            clearTimeout(timer);
            note.textContent = box.value ? "已带入输入框里现有的内容；改动会实时同步" : "改动会实时同步到远程输入框";
            show();
            box.setSelectionRange(box.value.length, box.value.length);
            return;
        }
        if (raw.startsWith("LDVAL:")) {        // 远程输入框的内容变了（在远程里直接敲字）
            if (!mirrored || document.activeElement === box) return;    // 你正在框里改，以框为准
            try {
                const text = decode(raw.split(":", 3)[2]);
                if (text !== box.value) { box.value = text; lastSent = text; }
            } catch (e) { /* 没带过来：下次再同步 */ }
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
