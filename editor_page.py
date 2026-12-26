"""獨立全寬字幕編輯器頁面（支援影片即時跳轉預覽、上下層切換、拆分合併、日文對照、Undo/Ctrl+S）。"""

EDITOR_HTML = r"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>字幕編輯器 - sub-translator</title>
<style>
  :root {
    --bg: #0f1117; --card: #181b24; --panel: #12151e; --border: #2a2f3d;
    --text: #e6e9f2; --muted: #98a2b3; --accent: #4f8cff;
    --top-bg: #1b2f52; --top-fg: #8bb8ff; --bot-bg: #222634; --bot-fg: #cfd6e4;
    --ok: #2ecc71; --warn: #f5b041; --err: #ff6b81;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; font-family: system-ui, -apple-system, "Noto Sans TC", sans-serif; background: var(--bg); color: var(--text); }
  .app { display: flex; flex-direction: column; height: 100vh; }
  .topbar { display: flex; align-items: center; gap: 10px; padding: 10px 16px; background: var(--card); border-bottom: 1px solid var(--border); flex-shrink: 0; flex-wrap: wrap; }
  .topbar a, button { background: #232838; color: var(--text); border: 1px solid var(--border); border-radius: 7px; padding: 6px 11px; font-size: 13px; cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; }
  button:hover, .topbar a:hover { border-color: #4f5973; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }
  button.save-ok { background: #1f8a4c; border-color: #1f8a4c; color: #fff; font-weight: 600; }
  button.danger { color: var(--err); }
  button:disabled { opacity: 0.4; cursor: not-allowed; }
  .title { font-weight: 600; font-size: 14px; flex: 1; min-width: 140px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .dirty-dot { display: inline-block; width: 8px; height: 8px; border-radius: 99px; background: var(--warn); margin-left: 6px; }
  .status-msg { font-size: 12px; color: var(--muted); }
  .ico { width: 14px; height: 14px; stroke: currentColor; fill: none; stroke-width: 1.9; stroke-linecap: round; stroke-linejoin: round; flex-shrink: 0; }

  .main { display: grid; grid-template-columns: minmax(340px, 46%) 1fr; flex: 1; min-height: 0; }
  @media (max-width: 960px) { .main { grid-template-columns: 1fr; grid-template-rows: auto 1fr; } }

  .left { background: #090b10; border-right: 1px solid var(--border); display: flex; flex-direction: column; min-width: 0; }
  .vid-wrap { position: relative; background: #000; width: 100%; aspect-ratio: 16 / 9; display: flex; align-items: center; justify-content: center; overflow: hidden; }
  .vid-wrap video { width: 100%; height: 100%; object-fit: contain; display: block; }
  .ov-layer { position: absolute; left: 4%; right: 4%; pointer-events: none; text-align: center; font-weight: 700; color: #fff; text-shadow: 0 0 4px #000, 0 0 8px #000, 1px 1px 2px #000, -1px -1px 2px #000; line-height: 1.35; font-size: clamp(14px, 1.9vw, 24px); white-space: pre-wrap; }
  .ov-top { top: 5%; }
  .ov-bot { bottom: 9%; }
  .left-info { padding: 12px 16px; border-top: 1px solid var(--border); background: var(--card); font-size: 12px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between; }
  .kbd { background: #12151e; border: 1px solid var(--border); border-radius: 4px; padding: 1px 5px; font-size: 11px; color: #cfd6e4; }

  .right { display: flex; flex-direction: column; min-height: 0; min-width: 0; background: var(--bg); }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 10px 14px; background: var(--card); border-bottom: 1px solid var(--border); flex-shrink: 0; }
  input[type=text] { background: var(--panel); color: var(--text); border: 1px solid var(--border); border-radius: 7px; padding: 6px 10px; font-size: 13px; min-width: 0; }
  .filter-grp { display: inline-flex; border: 1px solid var(--border); border-radius: 7px; overflow: hidden; }
  .filter-grp button { border: 0; border-radius: 0; padding: 6px 10px; font-size: 12px; background: var(--panel); }
  .filter-grp button.active { background: var(--accent); color: #fff; }
  .cue-list { flex: 1; overflow-y: auto; padding: 12px 14px; display: flex; flex-direction: column; gap: 8px; }

  .cue { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; transition: border-color 0.12s; }
  .cue.active { border-color: var(--accent); box-shadow: 0 0 0 1px rgba(79,140,255,0.35); }
  .cue-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 8px; }
  .cue-idx { font-size: 11px; color: var(--muted); min-width: 28px; }
  .pos-btn { font-size: 12px; font-weight: 600; padding: 3px 9px; border-radius: 99px; border: 1px solid transparent; }
  .pos-top { background: var(--top-bg); color: var(--top-fg); border-color: #2f4f85; }
  .pos-bot { background: var(--bot-bg); color: var(--bot-fg); border-color: #363c50; }
  .time-grp { display: inline-flex; align-items: center; gap: 3px; font-size: 12px; color: var(--muted); }
  .time-inp { width: 84px; padding: 3px 6px !important; font-family: ui-monospace, monospace; font-size: 12px !important; text-align: center; }
  .nudge { padding: 2px 5px; font-size: 11px; border-radius: 5px; }
  .cue-actions { display: inline-flex; gap: 4px; margin-left: auto; }
  .cue-actions button { padding: 3px 7px; font-size: 11px; }
  .cue textarea { width: 100%; background: var(--panel); color: var(--text); border: 1px solid var(--border); border-radius: 7px; padding: 7px 10px; font-size: 14px; line-height: 1.45; resize: vertical; min-height: 44px; font-family: inherit; }
  .cue textarea:focus { outline: none; border-color: var(--accent); }
  .jp-ref { margin-top: 6px; font-size: 12px; color: #7e889b; white-space: pre-wrap; padding: 0 2px; }
  .empty { padding: 30px; text-align: center; color: var(--muted); font-size: 14px; }
</style>
</head>
<body>
<div class="app">
  <div class="topbar">
    <a href="/"><svg class="ico" viewBox="0 0 24 24"><path d="M19 12H5M12 19l-7-7 7-7"/></svg>返回主頁</a>
    <div class="title" id="pageTitle">字幕編輯器</div>
    <span class="status-msg" id="saveStatus"></span>
    <button type="button" id="undoBtn" disabled title="復原上一步 (Ctrl+Z)"><svg class="ico" viewBox="0 0 24 24"><path d="M3 7v6h6"/><path d="M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13"/></svg>復原</button>
    <button type="button" class="save-ok" id="saveBtn" title="儲存字幕 (Ctrl+S)"><svg class="ico" viewBox="0 0 24 24"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/></svg>儲存字幕</button>
  </div>

  <div class="main">
    <div class="left">
      <div class="vid-wrap">
        <video id="vid" controls preload="metadata"></video>
        <div class="ov-layer ov-top" id="ovTop"></div>
        <div class="ov-layer ov-bot" id="ovBot"></div>
      </div>
      <div class="left-info">
        <span id="subStats">載入中...</span>
        <span>
          <span class="kbd">Ctrl+S</span> 儲存
          <span class="kbd">Ctrl+Z</span> 復原
          點任一句字幕自動跳轉畫面
        </span>
      </div>
    </div>

    <div class="right">
      <div class="toolbar">
        <input type="text" id="searchBox" placeholder="搜尋中文或日文..." style="flex:1;min-width:140px;">
        <div class="filter-grp">
          <button type="button" class="active" data-flt="all">全部</button>
          <button type="button" data-flt="Top">上方 Top</button>
          <button type="button" data-flt="Bottom">下方 Bottom</button>
        </div>
        <button type="button" class="primary" id="addBtn"><svg class="ico" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>新增字幕</button>
        <button type="button" id="shiftMinusBtn" title="全部字幕提前 0.5 秒">整批 -0.5s</button>
        <button type="button" id="shiftPlusBtn" title="全部字幕延後 0.5 秒">整批 +0.5s</button>
      </div>
      <div class="cue-list" id="cueList"></div>
    </div>
  </div>
</div>

<script>
const params = new URLSearchParams(location.search);
const videoPath = params.get("video") || "";
let subPath = "";
let events = [];
let undoStack = [];
let dirty = false;
let filterMode = "all";
let searchQuery = "";
let activeIdx = -1;

const vid = document.getElementById("vid");
const ovTop = document.getElementById("ovTop");
const ovBot = document.getElementById("ovBot");
const cueList = document.getElementById("cueList");
const saveStatus = document.getElementById("saveStatus");

function fmtTime(sec) {
  sec = Math.max(0, Number(sec) || 0);
  const cs = Math.round(sec * 100);
  const h = Math.floor(cs / 360000);
  const m = Math.floor((cs % 360000) / 6000);
  const s = Math.floor((cs % 6000) / 100);
  const c = cs % 100;
  return `${h}:${String(m).padStart(2,"0")}:${String(s).padStart(2,"0")}.${String(c).padStart(2,"0")}`;
}

function parseTime(str) {
  str = String(str || "").trim();
  const m = str.match(/^(?:(\d+):)?(\d+):(\d+(?:[.,]\d+)?)$/);
  if (!m) {
    const n = Number(str);
    return Number.isFinite(n) ? Math.max(0, n) : null;
  }
  const h = Number(m[1] || 0);
  const mi = Number(m[2] || 0);
  const s = Number(m[3].replace(",", "."));
  return Math.max(0, h * 3600 + mi * 60 + s);
}

function pushUndo() {
  undoStack.push(JSON.stringify(events));
  if (undoStack.length > 35) undoStack.shift();
  document.getElementById("undoBtn").disabled = false;
}

function setDirty(val) {
  dirty = val;
  const titleEl = document.getElementById("pageTitle");
  const baseName = videoPath.split("/").pop() || "字幕編輯器";
  titleEl.innerHTML = escapeHtml(baseName) + (dirty ? '<span class="dirty-dot" title="有未儲存的修改"></span>' : "");
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}

function updateStats() {
  const topN = events.filter(e => e.style === "Top").length;
  const botN = events.length - topN;
  document.getElementById("subStats").textContent = `共 ${events.length} 句（上方 ${topN} ／ 下方 ${botN}）`;
}

function updateOverlay() {
  const t = vid.currentTime;
  const topLines = [];
  const botLines = [];
  for (const e of events) {
    if (t >= e.start && t <= e.end) {
      if (e.style === "Top") topLines.push(e.text);
      else botLines.push(e.text);
    }
  }
  ovTop.textContent = topLines.join("\n");
  ovBot.textContent = botLines.join("\n");
}

function renderList() {
  updateStats();
  const q = searchQuery.trim().toLowerCase();
  cueList.innerHTML = "";
  let shown = 0;

  events.forEach((ev, idx) => {
    if (filterMode !== "all" && ev.style !== filterMode) return;
    if (q && !(ev.text || "").toLowerCase().includes(q) && !(ev.jp || "").toLowerCase().includes(q)) return;
    shown++;

    const card = document.createElement("div");
    card.className = "cue" + (idx === activeIdx ? " active" : "");
    card.dataset.idx = String(idx);

    const head = document.createElement("div");
    head.className = "cue-head";

    const idxEl = document.createElement("span");
    idxEl.className = "cue-idx";
    idxEl.textContent = `#${idx + 1}`;
    head.appendChild(idxEl);

    const posBtn = document.createElement("button");
    posBtn.type = "button";
    const isTop = ev.style === "Top";
    posBtn.className = "pos-btn " + (isTop ? "pos-top" : "pos-bot");
    posBtn.textContent = isTop ? "▲ 上方 Top" : "▼ 下方 Bottom";
    posBtn.title = "點擊切換上／下方位置";
    posBtn.onclick = (e) => {
      e.stopPropagation();
      pushUndo();
      ev.style = isTop ? "Bottom" : "Top";
      setDirty(true);
      renderList();
      updateOverlay();
    };
    head.appendChild(posBtn);

    const tGrp = document.createElement("span");
    tGrp.className = "time-grp";
    tGrp.innerHTML = "";
    const sMinus = document.createElement("button");
    sMinus.type = "button"; sMinus.className = "nudge"; sMinus.textContent = "-.5";
    sMinus.title = "開始時間 -0.5s";
    sMinus.onclick = (e) => { e.stopPropagation(); pushUndo(); ev.start = Math.max(0, ev.start - 0.5); if (ev.end < ev.start + 0.2) ev.end = ev.start + 0.5; setDirty(true); renderList(); updateOverlay(); };
    const sInp = document.createElement("input");
    sInp.type = "text"; sInp.className = "time-inp"; sInp.value = fmtTime(ev.start);
    sInp.onclick = (e) => e.stopPropagation();
    sInp.onchange = () => { const v = parseTime(sInp.value); if (v !== null) { pushUndo(); ev.start = v; if (ev.end < v + 0.2) ev.end = v + 1.0; setDirty(true); updateOverlay(); } sInp.value = fmtTime(ev.start); };
    const sPlus = document.createElement("button");
    sPlus.type = "button"; sPlus.className = "nudge"; sPlus.textContent = "+.5";
    sPlus.title = "開始時間 +0.5s";
    sPlus.onclick = (e) => { e.stopPropagation(); pushUndo(); ev.start += 0.5; if (ev.end < ev.start + 0.2) ev.end = ev.start + 0.5; setDirty(true); renderList(); updateOverlay(); };

    const arrow = document.createElement("span"); arrow.textContent = "→"; arrow.style.padding = "0 2px";

    const eInp = document.createElement("input");
    eInp.type = "text"; eInp.className = "time-inp"; eInp.value = fmtTime(ev.end);
    eInp.onclick = (e) => e.stopPropagation();
    eInp.onchange = () => { const v = parseTime(eInp.value); if (v !== null) { pushUndo(); ev.end = Math.max(ev.start + 0.1, v); setDirty(true); updateOverlay(); } eInp.value = fmtTime(ev.end); };
    const ePlus = document.createElement("button");
    ePlus.type = "button"; ePlus.className = "nudge"; ePlus.textContent = "+.5";
    ePlus.title = "結束時間 +0.5s";
    ePlus.onclick = (e) => { e.stopPropagation(); pushUndo(); ev.end = Math.max(ev.start + 0.1, ev.end + 0.5); setDirty(true); renderList(); updateOverlay(); };

    tGrp.append(sMinus, sInp, sPlus, arrow, eInp, ePlus);
    head.appendChild(tGrp);

    const acts = document.createElement("div");
    acts.className = "cue-actions";

    const lines = String(ev.text || "").split("\n").filter(Boolean);
    if (lines.length >= 2) {
      const splitBtn = document.createElement("button");
      splitBtn.type = "button"; splitBtn.textContent = "拆分";
      splitBtn.title = "拆成兩條獨立字幕（方便各自分配上下層）";
      splitBtn.onclick = (e) => {
        e.stopPropagation();
        pushUndo();
        const first = lines[0];
        const rest = lines.slice(1).join("\n");
        const opp = ev.style === "Top" ? "Bottom" : "Top";
        events.splice(idx, 1,
          { start: ev.start, end: ev.end, style: ev.style, text: first, jp: ev.jp || "" },
          { start: ev.start, end: ev.end, style: opp, text: rest, jp: ev.jp || "" }
        );
        setDirty(true);
        renderList();
        updateOverlay();
      };
      acts.appendChild(splitBtn);
    }

    if (idx < events.length - 1) {
      const mergeBtn = document.createElement("button");
      mergeBtn.type = "button"; mergeBtn.textContent = "合併下句";
      mergeBtn.title = "與下一句合併";
      mergeBtn.onclick = (e) => {
        e.stopPropagation();
        pushUndo();
        const nxt = events[idx + 1];
        ev.end = Math.max(ev.end, nxt.end);
        ev.text = [ev.text, nxt.text].filter(Boolean).join("\n");
        if (nxt.jp && nxt.jp !== ev.jp) ev.jp = [ev.jp, nxt.jp].filter(Boolean).join("\n");
        events.splice(idx + 1, 1);
        setDirty(true);
        renderList();
        updateOverlay();
      };
      acts.appendChild(mergeBtn);
    }

    const delBtn = document.createElement("button");
    delBtn.type = "button"; delBtn.className = "danger"; delBtn.textContent = "刪除";
    delBtn.onclick = (e) => {
      e.stopPropagation();
      pushUndo();
      events.splice(idx, 1);
      if (activeIdx >= events.length) activeIdx = events.length - 1;
      setDirty(true);
      renderList();
      updateOverlay();
    };
    acts.appendChild(delBtn);

    head.appendChild(acts);
    card.appendChild(head);

    const ta = document.createElement("textarea");
    ta.value = ev.text || "";
    ta.rows = Math.max(1, Math.min(5, (ta.value.split("\n").length)));
    ta.onclick = (e) => {
      e.stopPropagation();
      if (activeIdx !== idx) {
        activeIdx = idx;
        vid.currentTime = ev.start;
        document.querySelectorAll(".cue.active").forEach(el => el.classList.remove("active"));
        card.classList.add("active");
      }
    };
    ta.oninput = () => {
      ev.text = ta.value;
      ta.rows = Math.max(1, Math.min(5, ta.value.split("\n").length));
      setDirty(true);
      updateOverlay();
    };
    card.appendChild(ta);

    if (ev.jp) {
      const jpDiv = document.createElement("div");
      jpDiv.className = "jp-ref";
      jpDiv.textContent = "原文：" + ev.jp;
      card.appendChild(jpDiv);
    }

    card.onclick = () => {
      activeIdx = idx;
      vid.currentTime = ev.start;
      document.querySelectorAll(".cue.active").forEach(el => el.classList.remove("active"));
      card.classList.add("active");
      updateOverlay();
    };

    cueList.appendChild(card);
  });

  if (shown === 0) {
    cueList.innerHTML = '<div class="empty">沒有符合條件的字幕。</div>';
  }
}

async function saveSubtitles() {
  if (!subPath) return;
  saveStatus.style.color = "#98a2b3";
  saveStatus.textContent = "儲存中...";
  try {
    const res = await fetch("/api/subtitles/save", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sub_path: subPath, events }),
    });
    const data = await res.json();
    if (res.ok && data.ok) {
      setDirty(false);
      saveStatus.style.color = "#2ecc71";
      saveStatus.textContent = `已儲存（共 ${data.count} 句，已備份 .bak）`;
    } else {
      saveStatus.style.color = "#ff6b81";
      saveStatus.textContent = "儲存失敗：" + (data.error || "");
    }
  } catch (e) {
    saveStatus.style.color = "#ff6b81";
    saveStatus.textContent = "儲存失敗：" + e;
  }
}

function doUndo() {
  if (!undoStack.length) return;
  events = JSON.parse(undoStack.pop());
  document.getElementById("undoBtn").disabled = undoStack.length === 0;
  setDirty(true);
  renderList();
  updateOverlay();
}

document.getElementById("saveBtn").onclick = saveSubtitles;
document.getElementById("undoBtn").onclick = doUndo;
document.getElementById("searchBox").oninput = (e) => { searchQuery = e.target.value; renderList(); };
document.querySelectorAll(".filter-grp button").forEach(btn => {
  btn.onclick = () => {
    filterMode = btn.dataset.flt;
    document.querySelectorAll(".filter-grp button").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    renderList();
  };
});

document.getElementById("addBtn").onclick = () => {
  pushUndo();
  const t = Math.max(0, vid.currentTime || 0);
  const newEv = { start: Math.round(t * 100) / 100, end: Math.round((t + 2.5) * 100) / 100, style: "Bottom", text: "新字幕", jp: "" };
  let ins = events.findIndex(e => e.start > t);
  if (ins === -1) ins = events.length;
  events.splice(ins, 0, newEv);
  activeIdx = ins;
  setDirty(true);
  renderList();
  updateOverlay();
  const el = cueList.querySelector(`.cue[data-idx="${ins}"]`);
  if (el) { el.scrollIntoView({ behavior: "smooth", block: "center" }); const ta = el.querySelector("textarea"); if (ta) { ta.focus(); ta.select(); } }
};

document.getElementById("shiftMinusBtn").onclick = () => {
  if (!events.length) return;
  pushUndo();
  events.forEach(e => { e.start = Math.max(0, e.start - 0.5); e.end = Math.max(e.start + 0.1, e.end - 0.5); });
  setDirty(true); renderList(); updateOverlay();
};
document.getElementById("shiftPlusBtn").onclick = () => {
  if (!events.length) return;
  pushUndo();
  events.forEach(e => { e.start += 0.5; e.end += 0.5; });
  setDirty(true); renderList(); updateOverlay();
};

vid.addEventListener("timeupdate", updateOverlay);
vid.addEventListener("seeked", updateOverlay);

document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
    e.preventDefault();
    saveSubtitles();
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z" && document.activeElement.tagName !== "TEXTAREA" && document.activeElement.tagName !== "INPUT") {
    e.preventDefault();
    doUndo();
  }
});

window.addEventListener("beforeunload", (e) => {
  if (dirty) { e.preventDefault(); e.returnValue = ""; }
});

async function init() {
  if (!videoPath) { cueList.innerHTML = '<div class="empty">缺少影片路徑參數。</div>'; return; }
  setDirty(false);
  vid.src = "/api/video?path=" + encodeURIComponent(videoPath);
  const res = await fetch("/api/subtitles?video=" + encodeURIComponent(videoPath));
  const data = await res.json();
  if (!res.ok || !data.ok) {
    cueList.innerHTML = `<div class="empty">${escapeHtml(data.error || "找不到字幕檔")}</div>`;
    return;
  }
  subPath = data.sub_path;
  events = data.events || [];
  renderList();
  saveStatus.textContent = subPath.split("/").pop();
}

init();
</script>
</body>
</html>
"""
