// 04 简历工作台：所见即所得编辑 / HTML 源码 / AI 二次编辑 / 版式 / 打印导出
import { api } from "./api.js";
import { $, $$, el, toast, fmtTime, escapeHtml, confirmDialog } from "./ui.js";

const LAYOUTS = [
  { id: "single-column", name: "单栏经典", desc: "ONE COLUMN", bars: [100] },
  { id: "sidebar-left", name: "左主右辅", desc: "MAIN + ASIDE", bars: [72, 24] },
  { id: "two-column", name: "左侧栏", desc: "ASIDE + MAIN", bars: [24, 72] },
  { id: "timeline", name: "时间轴", desc: "TIMELINE", bars: [100, 100, 100] },
  { id: "compact-grid", name: "紧凑网格", desc: "COMPACT", bars: [48, 48] },
];

const THEMES = ["ark", "endfield", "exa", "corporate"];

const RESUME_DRAFT_PREFIX = "arg.resume.draft.";
const AUTOSAVE_DELAY_MS = 1200;
const A4_GUIDE_KEY = "arg.resume.a4guides";

let current = null;        // 当前简历对象
let dirty = false;         // 所见即所得或源码存在未落库改动
let sourceDirty = false;   // HTML 源码框存在尚未同步到编辑器的改动
let activeTab = "wysiwyg";
let lastSavedHtml = "";    // 最近一次与服务端同步的 HTML，用于过滤无实际改动的按键事件
let autoSaveTimer = null;
let savingPromise = null;
let showA4Guides = false;
try { showA4Guides = localStorage.getItem(A4_GUIDE_KEY) === "1"; } catch { /* 忽略 */ }
let layoutPick = { layout: "single-column", theme: "ark" };
let openHandlerView = null;

function draftKey(id) {
  return `${RESUME_DRAFT_PREFIX}${id}`;
}

function saveLocalDraft(id, version, html) {
  if (!id) return;
  try {
    localStorage.setItem(draftKey(id), JSON.stringify({ version, html, ts: Date.now() }));
  } catch { /* 忽略配额或隐私模式异常 */ }
}

function readLocalDraft(id) {
  if (!id) return null;
  try {
    const raw = localStorage.getItem(draftKey(id));
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed.html === "string" ? parsed : null;
  } catch {
    return null;
  }
}

function clearLocalDraft(id) {
  if (!id) return;
  try {
    localStorage.removeItem(draftKey(id));
  } catch { /* 忽略 */ }
}

function cancelAutoSaveTimer() {
  if (autoSaveTimer) {
    clearTimeout(autoSaveTimer);
    autoSaveTimer = null;
  }
}

function scheduleAutoSave() {
  cancelAutoSaveTimer();
  autoSaveTimer = setTimeout(() => {
    autoSaveTimer = null;
    if (current && (dirty || sourceDirty)) {
      saveResume({ silent: true });
    }
  }, AUTOSAVE_DELAY_MS);
}

// 供 app.js 视图切换 / 页面隐藏时调用：立刻把未保存修改落库，绝不让用户误点丢失改动
export async function flushResumeSave() {
  cancelAutoSaveTimer();
  if (!current || (!dirty && !sourceDirty)) return;
  if (sourceDirty) {
    const html = $("#source-area").value;
    setEditorHtml(html);
    sourceDirty = false;
  }
  await saveResume({ silent: true });
}

// 切回 03 简历视图时确保 iframe 仍处于可编辑状态（部分浏览器在 display:none 切回后会复位 designMode）
export function ensureResumeEditorReady() {
  if (!current) return;
  const frame = $("#editor-frame");
  const doc = frame && frame.contentDocument;
  if (!doc) return;
  try {
    if (doc.designMode !== "on") doc.designMode = "on";
  } catch { /* 忽略 */ }
}

export function initResume(switchView) {
  openHandlerView = switchView;

  // Tab 切换
  $$(".tab").forEach((tab) => {
    tab.addEventListener("click", () => selectTab(tab.dataset.tab));
  });

  $("#btn-save-resume").addEventListener("click", () => saveResume({ silent: false }));
  $("#btn-print").addEventListener("click", printResume);
  $("#btn-download").addEventListener("click", downloadResume);
  $("#btn-delete-resume").addEventListener("click", deleteResume);
  $("#btn-apply-source").addEventListener("click", applySource);
  $("#btn-ai-run").addEventListener("click", runAIEdit);
  $("#btn-ai-undo").addEventListener("click", undoEdit);
  $("#btn-apply-layout").addEventListener("click", applyLayout);

  const renameBtn = $("#btn-rename-resume");
  if (renameBtn) renameBtn.addEventListener("click", renameResume);

  const scopeSel = $("#ai-scope");
  if (scopeSel) scopeSel.addEventListener("change", syncAiTargetVisibility);

  const a4Btn = $("#btn-a4-guides");
  if (a4Btn) {
    a4Btn.classList.toggle("is-active", showA4Guides);
    a4Btn.setAttribute("aria-pressed", String(showA4Guides));
    a4Btn.addEventListener("click", toggleA4Guides);
  }

  $$("[data-fmt]").forEach((btn) => {
    // 防止点击格式栏按钮抢走 iframe 选区焦点
    btn.addEventListener("mousedown", (ev) => ev.preventDefault());
    btn.addEventListener("click", () => execFormat(btn.dataset.fmt));
  });

  // HTML 源码框编辑时实时标脏并自动保存草稿
  $("#source-area").addEventListener("input", () => {
    if (!current) return;
    sourceDirty = true;
    markDirty($("#source-area").value);
  });

  $("#resume-list").addEventListener("click", (ev) => {
    const item = ev.target.closest(".resume-item");
    if (item) openResume(Number(item.dataset.id));
  });

  // 切出标签页 / 关闭页面前立即落盘草稿并尝试同步到服务端
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden" && current && (dirty || sourceDirty)) {
      const html = sourceDirty ? $("#source-area").value : getEditorHtml();
      saveLocalDraft(current.id, current.version, html);
      flushResumeSave();
    }
  });
  window.addEventListener("pagehide", () => {
    if (!current || (!dirty && !sourceDirty)) return;
    const html = sourceDirty ? $("#source-area").value : getEditorHtml();
    saveLocalDraft(current.id, current.version, html);
  });

  // 源码框与编辑器双向：切到源码 tab 时同步一次
  renderLayoutOptions();
  bindShortcuts();
}

function bindShortcuts() {
  document.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
      const view = document.querySelector('.view[data-view="resume"]');
      if (view && view.classList.contains("is-active") && current) {
        ev.preventDefault();
        saveResume({ silent: false });
      }
    }
  });
}

export async function refreshResumes() {
  try {
    const list = await api.listResumes();
    renderList(list);
  } catch (err) {
    toast(`载入简历失败：${err.message}`, "err");
  }
}

function renderList(list) {
  const host = $("#resume-list");
  host.innerHTML = "";
  if (!list.length) {
    const box = el("div", { class: "empty-block" }, [
      el("p", { class: "empty-title", text: "还没有简历" }),
      el("p", { class: "empty-desc", text: "简历在「工作区」按岗位生成。新建对话、填写岗位要求并生成后，简历会出现在这里。" }),
    ]);
    const go = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "去工作区生成" });
    go.addEventListener("click", () => { if (openHandlerView) openHandlerView("workspace"); });
    box.appendChild(go);
    host.appendChild(box);
    return;
  }
  for (const r of list) {
    host.appendChild(el("button", {
      class: `resume-item${current && current.id === r.id ? " is-active" : ""}`,
      type: "button", dataset: { id: r.id },
    }, [
      el("strong", { text: r.title || `简历 #${r.id}` }),
      el("span", { text: `#${r.id} · v${r.version} · ${r.theme} · ${fmtTime(r.updated_at)}` }),
    ]));
  }
}

export async function openResume(id) {
  try {
    // 切换前先保存当前正在编辑的简历，避免误点左侧列表或工作区按钮丢改动
    if (current && (dirty || sourceDirty)) {
      await flushResumeSave();
    }

    const r = await api.getResume(id);
    // 再次点开同一份未在服务端变更的简历：不重置 iframe，保留光标与编辑态
    if (current && current.id === r.id && current.version === r.version && lastSavedHtml === r.html) {
      $("#studio-work").hidden = false;
      $("#studio-placeholder").hidden = true;
      if (openHandlerView) openHandlerView("resume");
      ensureResumeEditorReady();
      return;
    }

    cancelAutoSaveTimer();
    current = r;
    dirty = false;
    sourceDirty = false;
    lastSavedHtml = r.html || "";
    layoutPick = { layout: (r.spec && r.spec.layout) || "single-column", theme: r.theme || "ark" };

    // 若本地存在基于当前版本的未落库草稿，自动恢复，避免刷新/闪退丢编辑
    let initialHtml = r.html;
    let restoredDraft = false;
    const draft = readLocalDraft(r.id);
    if (draft && draft.version === r.version && draft.html && draft.html !== r.html) {
      initialHtml = draft.html;
      restoredDraft = true;
    } else if (draft) {
      clearLocalDraft(r.id);
    }

    $("#studio-work").hidden = false;
    $("#studio-placeholder").hidden = true;
    $("#rs-title").textContent = r.title || `简历 #${r.id}`;
    $("#rs-meta").textContent = `RESUME-${String(r.id).padStart(4, "0")} · v${r.version} · ${r.theme} · ${fmtTime(r.updated_at)}`;

    setEditorHtml(initialHtml);
    $("#source-area").value = initialHtml;
    if (restoredDraft) {
      markDirty(initialHtml);
      toast("已恢复上次未保存的简历修改", "warn", 4500);
    } else {
      $("#btn-save-resume").disabled = true;
      setEditState(false);
    }

    renderLayoutOptions();
    renderSectionTargets(r);
    await renderAnalysis(r);
    await renderEditHistory(r.id);
    selectTab("wysiwyg");
    if (openHandlerView) openHandlerView("resume");
    await refreshResumes();
  } catch (err) {
    toast(`打开简历失败：${err.message}`, "err");
  }
}

function toggleA4Guides() {
  showA4Guides = !showA4Guides;
  try { localStorage.setItem(A4_GUIDE_KEY, showA4Guides ? "1" : "0"); } catch { /* 忽略 */ }
  const btn = $("#btn-a4-guides");
  if (btn) {
    btn.classList.toggle("is-active", showA4Guides);
    btn.setAttribute("aria-pressed", String(showA4Guides));
  }
  const doc = $("#editor-frame") && $("#editor-frame").contentDocument;
  if (doc && doc.documentElement) {
    doc.documentElement.classList.toggle("show-a4-guides", showA4Guides);
  }
}

function execFormat(cmd) {
  const frame = $("#editor-frame");
  const doc = frame && frame.contentDocument;
  if (!doc || !current) return;
  try {
    if (frame.contentWindow) frame.contentWindow.focus();
    doc.execCommand(cmd, false, null);
    const htmlNow = doc.body ? doc.body.innerHTML : "";
    if (htmlNow !== lastSavedHtml) markDirty(htmlNow);
  } catch { /* 忽略不支持的指令 */ }
}

async function renameResume() {
  if (!current) return;
  const wrap = $("#rs-title-edit-row");
  const input = $("#rs-title-input");
  const titleEl = $("#rs-title");
  const btn = $("#btn-rename-resume");
  if (!wrap || !input) return;
  if (wrap.hidden) {
    input.value = current.title || "";
    titleEl.hidden = true;
    btn.hidden = true;
    wrap.hidden = false;
    input.focus();
    input.select();
    const commit = async () => {
      const next = input.value.trim();
      wrap.hidden = true;
      titleEl.hidden = false;
      btn.hidden = false;
      if (!next || next === current.title) return;
      try {
        const saved = await api.saveResume(current.id, { title: next });
        current = { ...current, ...saved };
        titleEl.textContent = saved.title || `简历 #${saved.id}`;
        $("#rs-meta").textContent = `RESUME-${String(saved.id).padStart(4, "0")} · v${saved.version} · ${saved.theme} · ${fmtTime(saved.updated_at)}`;
        await refreshResumes();
        toast("已重命名简历", "ok");
      } catch (err) {
        toast(`重命名失败：${err.message}`, "err");
      }
    };
    const cancel = () => {
      wrap.hidden = true;
      titleEl.hidden = false;
      btn.hidden = false;
    };
    const onKey = (ev) => {
      if (ev.key === "Enter") { ev.preventDefault(); cleanup(); commit(); }
      else if (ev.key === "Escape") { ev.preventDefault(); cleanup(); cancel(); }
    };
    const onBlur = () => { cleanup(); commit(); };
    const cleanup = () => {
      input.removeEventListener("keydown", onKey);
      input.removeEventListener("blur", onBlur);
    };
    input.addEventListener("keydown", onKey);
    input.addEventListener("blur", onBlur);
  }
}

// --------------------------- 编辑器 --------------------------- //
function setEditorHtml(fragment) {
  const frame = $("#editor-frame");
  // A4 参考线样式只注入到编辑框 <head> 里，getEditorHtml() 读取 doc.body.innerHTML 时不会带入 Saved HTML
  const guideCss =
    `html,body{margin:0;background:#ffffff;}` +
    `html.show-a4-guides body{background-image:repeating-linear-gradient(to bottom,transparent 0,transparent calc(273mm - 1px),rgba(10,126,164,0.45) calc(273mm - 1px),rgba(10,126,164,0.45) 273mm);background-size:100% 273mm;}`;
  frame.srcdoc = `<!doctype html><html lang="zh-CN"${showA4Guides ? ' class="show-a4-guides"' : ""}><head><meta charset="utf-8" />` +
    `<style>${guideCss}</style></head><body>${fragment}</body></html>`;
  frame.onload = () => {
    const doc = frame.contentDocument;
    if (!doc) return;
    try { doc.designMode = "on"; } catch { /* 某些浏览器需聚焦后设置 */ }
    doc.body.style.minHeight = "60vh";
    // 浏览器 HTML 解析器可能会规范化自闭合标签等写法；未处于 dirty 时对齐基准值，
    // 避免方向键/Ctrl+C 等无实质改动的 keyup 误触发自动保存。
    if (!dirty) {
      lastSavedHtml = doc.body.innerHTML;
    }
    const onChange = () => {
      const htmlNow = doc.body ? doc.body.innerHTML : "";
      if (htmlNow !== lastSavedHtml) {
        markDirty(htmlNow);
      }
    };
    doc.addEventListener("input", onChange);
    doc.addEventListener("keyup", onChange);
    doc.addEventListener("paste", () => setTimeout(onChange, 0));
    doc.addEventListener("cut", () => setTimeout(onChange, 0));
    // 编辑器失焦（如点击侧栏或其他按钮）时立刻落盘并触发同步保存
    const win = frame.contentWindow;
    if (win) {
      win.addEventListener("blur", () => {
        if (current && dirty) {
          saveLocalDraft(current.id, current.version, getEditorHtml());
          flushResumeSave();
        }
      });
    }
  };
}

function getEditorHtml() {
  const doc = $("#editor-frame").contentDocument;
  if (!doc || !doc.body) return current ? current.html : "";
  return doc.body.innerHTML;
}

function markDirty(htmlSnapshot) {
  dirty = true;
  $("#btn-save-resume").disabled = false;
  setEditState(true, "有未保存修改（自动保存中…）");
  if (current) {
    const html = typeof htmlSnapshot === "string" ? htmlSnapshot : getEditorHtml();
    saveLocalDraft(current.id, current.version, html);
    scheduleAutoSave();
  }
}

function setEditState(isDirty, label) {
  const node = $("#edit-state");
  node.textContent = label || (isDirty ? "有未保存修改" : "已同步");
  node.classList.toggle("is-dirty", isDirty);
}

function selectTab(name) {
  // 离开「HTML 源码」且有改动时，自动同步回编辑器并触发自动保存，绝不静默丢弃
  if (activeTab === "source" && name !== "source" && sourceDirty) {
    const html = $("#source-area").value;
    setEditorHtml(html);
    sourceDirty = false;
    markDirty(html);
  }
  activeTab = name;
  $$(".tab").forEach((t) => {
    const on = t.dataset.tab === name;
    t.classList.toggle("is-active", on);
    t.setAttribute("aria-selected", String(on));
  });
  $$(".tabpanel").forEach((p) => p.classList.toggle("is-active", p.dataset.panel === name));
  if (name === "source" && !sourceDirty) $("#source-area").value = getEditorHtml();
  if (name === "wysiwyg") ensureResumeEditorReady();
}

function applySource() {
  const html = $("#source-area").value;
  sourceDirty = false;
  setEditorHtml(html);
  markDirty(html);
  toast("源码已应用到编辑器，正在自动保存", "ok");
  selectTab("wysiwyg");
}

// --------------------------- 保存 --------------------------- //
async function saveResume({ silent = false } = {}) {
  if (!current) return;
  cancelAutoSaveTimer();
  // 串行化保存请求，防止自动保存与手动保存/失焦保存并发冲突
  if (savingPromise) {
    await savingPromise;
    if (!dirty && !sourceDirty) return;
  }

  const targetId = current.id;
  const html = sourceDirty ? $("#source-area").value : getEditorHtml();
  if (sourceDirty) {
    setEditorHtml(html);
    sourceDirty = false;
  }
  // 内容未变且非手动触发 -> 跳过无效请求
  if (silent && html === lastSavedHtml) {
    dirty = false;
    clearLocalDraft(targetId);
    $("#btn-save-resume").disabled = true;
    setEditState(false);
    return;
  }

  setEditState(true, "保存中…");
  const run = (async () => {
    try {
      const saved = await api.saveResume(targetId, { html });
      // 保存期间用户已切换到另一份简历时，不覆盖新简历状态
      if (!current || current.id !== targetId) {
        clearLocalDraft(targetId);
        return;
      }
      current = { ...current, ...saved, html: saved.html };
      lastSavedHtml = saved.html;
      // 若保存往返期间用户又继续编辑了内容，保持 dirty 并安排下一轮自动保存
      const latestNow = sourceDirty ? $("#source-area").value : getEditorHtml();
      const editedDuringSave = latestNow !== html;
      dirty = editedDuringSave;
      $("#rs-meta").textContent = `RESUME-${String(saved.id).padStart(4, "0")} · v${saved.version} · ${saved.theme} · ${fmtTime(saved.updated_at)}`;
      if (!editedDuringSave) {
        clearLocalDraft(targetId);
        $("#btn-save-resume").disabled = true;
        $("#source-area").value = saved.html;
        setEditState(false, silent ? `已自动保存 · ${fmtTime(saved.updated_at)}` : "已同步");
      } else {
        saveLocalDraft(targetId, saved.version, latestNow);
        scheduleAutoSave();
      }
      await refreshResumes();
      if (!silent) toast(`已保存（v${saved.version}）`, "ok");
    } catch (err) {
      setEditState(true, "自动保存失败，已保留本地草稿");
      toast(`保存失败：${err.message}`, "err");
    }
  })();

  savingPromise = run;
  try {
    await run;
  } finally {
    if (savingPromise === run) savingPromise = null;
  }
}

// --------------------------- 打印 / 下载 --------------------------- //
async function printResume() {
  if (!current) return;
  const html = sourceDirty ? $("#source-area").value : getEditorHtml();
  const w = window.open("", "_blank");
  if (!w) {
    // 弹窗被拦截：先保存，再退化为打开后端的独立打印视图（新标签页里按 Ctrl+P）
    toast("弹窗被拦截，改用独立打印视图", "warn");
    if (dirty || sourceDirty) await saveResume({ silent: true });
    window.open(api.previewUrl(current.id), "_blank");
    return;
  }
  w.document.write(
    `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8" />` +
    `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; ` +
    `style-src 'unsafe-inline'; img-src data: https:; base-uri 'none'; form-action 'none'" />` +
    `<title>${escapeHtml(current.title || "简历")}</title></head>` +
    `<body style="margin:0;background:#fff;">${html}</body></html>`
  );
  w.document.close();
  w.focus();
  // 等样式与头像加载完再唤起打印
  setTimeout(() => { try { w.print(); } catch { /* 用户可手动 Ctrl+P */ } }, 400);
  toast("已打开打印视图，选择「另存为 PDF」即可导出", "ok", 5000);
}

async function downloadResume() {
  if (!current) return;
  // 若编辑器有未保存修改，先保存，保证下载的是最新版
  if (dirty || sourceDirty) await saveResume({ silent: true });
  const a = el("a", { href: api.downloadUrl(current.id), download: "" });
  document.body.appendChild(a); a.click(); a.remove();
  toast("已开始下载 HTML", "ok");
}

// --------------------------- 删除简历 --------------------------- //
async function deleteResume() {
  if (!current) return;
  const label = current.title || `简历 #${current.id}`;
  const ok = await confirmDialog({
    title: "删除简历",
    message: `确定删除「${label}」吗？删除简历会同时删除对应的对话记录，且不可撤销。`,
    confirmText: "删除",
  });
  if (!ok) return;
  try {
    await api.deleteResume(current.id);
    clearLocalDraft(current.id);
    cancelAutoSaveTimer();
    toast(`已删除「${label}」`, "ok");
    // 清空工作区，回到占位状态
    current = null;
    dirty = false;
    sourceDirty = false;
    lastSavedHtml = "";
    $("#studio-work").hidden = true;
    $("#studio-placeholder").hidden = false;
    await refreshResumes();
  } catch (err) {
    toast(`删除失败：${err.message}`, "err");
  }
}

// --------------------------- AI 二次编辑 --------------------------- //
async function runAIEdit() {
  if (!current) return;
  const instruction = $("#ai-instruction").value.trim();
  if (!instruction) { toast("请先描述你想要的修改", "warn"); return; }

  const scope = $("#ai-scope").value;
  const target = $("#ai-target").value.trim();
  pushBubble("user", instruction);
  $("#ai-instruction").value = "";
  const btn = $("#btn-ai-run");
  btn.disabled = true;
  btn.textContent = "修改中…";

  try {
    const res = await api.aiEdit(current.id, {
      instruction, scope, target, current_html: sourceDirty ? $("#source-area").value : getEditorHtml(),
    });
    if (!res.ok) {
      pushBubble("err", res.error || "修改失败");
      toast("AI 修改失败", "err");
    } else {
      setEditorHtml(res.html);
      $("#source-area").value = res.html;
      current = { ...current, html: res.html };
      lastSavedHtml = res.html;
      dirty = false;
      sourceDirty = false;
      clearLocalDraft(current.id);
      cancelAutoSaveTimer();
      $("#btn-save-resume").disabled = true;
      setEditState(false);
      pushBubble("ai", res.summary || "已完成修改");
      toast("AI 已修改，可继续调整或保存", "ok");
      renderSectionTargets(current);
      await renderEditHistory(current.id);
      await refreshResumes();
    }
  } catch (err) {
    pushBubble("err", err.message);
    toast(`AI 修改失败：${err.message}`, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = "执行修改";
  }
}

async function undoEdit() {
  if (!current) return;
  const btn = $("#btn-ai-undo");
  if (btn && btn.disabled) return;
  if (btn) btn.disabled = true;
  try {
    const res = await api.undoEdit(current.id);
    setEditorHtml(res.html);
    $("#source-area").value = res.html;
    current = { ...current, html: res.html };
    lastSavedHtml = res.html;
    dirty = false;
    sourceDirty = false;
    clearLocalDraft(current.id);
    cancelAutoSaveTimer();
    $("#btn-save-resume").disabled = true;
    setEditState(false);
    pushBubble("sys", res.summary || "已回退到上一版本");
    toast(res.summary || "已回退", "ok");
    renderSectionTargets(current);
    await renderEditHistory(current.id);
  } catch (err) {
    toast(`回退失败：${err.message}`, "err");
    await renderEditHistory(current.id);
  }
}

function pushBubble(kind, text) {
  const chat = $("#ai-chat");
  const map = { user: "ai-bubble-user", ai: "ai-bubble-ai", err: "ai-bubble-err", sys: "ai-bubble-sys" };
  const label = { user: "你", ai: "AI", err: "错误", sys: "系统" }[kind] || "";
  chat.appendChild(el("div", { class: `ai-bubble ${map[kind] || ""}` }, [
    el("span", { class: "ai-meta", text: label }),
    document.createTextNode(text),
  ]));
  chat.scrollTop = chat.scrollHeight;
}

function syncAiTargetVisibility() {
  const scope = $("#ai-scope");
  const target = $("#ai-target");
  if (!scope || !target) return;
  const isSection = scope.value === "section";
  target.hidden = !isSection;
  target.disabled = !isSection || !target.options.length;
}

function renderSectionTargets(resume) {
  const sel = $("#ai-target");
  if (!sel) return;
  const prev = sel.value;
  sel.innerHTML = "";
  const items = [];
  const seen = new Set();
  const sections = (resume && resume.spec && Array.isArray(resume.spec.sections))
    ? resume.spec.sections
    : [];
  for (const s of sections) {
    if (!s || !s.id || seen.has(s.id)) continue;
    seen.add(s.id);
    items.push({ id: String(s.id), title: String(s.title || s.id) });
  }
  if (!items.length) {
    const doc = $("#editor-frame") && $("#editor-frame").contentDocument;
    if (doc) {
      doc.querySelectorAll("section[data-section-id]").forEach((sec) => {
        const id = sec.getAttribute("data-section-id") || "";
        const title = sec.getAttribute("data-section-title") || id;
        if (id && !seen.has(id)) {
          seen.add(id);
          items.push({ id, title });
        }
      });
    }
  }
  for (const it of items) {
    sel.appendChild(el("option", { value: it.id, text: `${it.title} (${it.id})` }));
  }
  if (prev && items.some((it) => it.id === prev)) sel.value = prev;
  syncAiTargetVisibility();
}

async function renderEditHistory(id) {
  try {
    const edits = await api.listEdits(id);
    const undoBtn = $("#btn-ai-undo");
    const undoable = edits.filter((e) => e.ok && !e.undone).length;
    if (undoBtn) {
      undoBtn.disabled = undoable === 0;
      undoBtn.textContent = undoable > 0 ? `回退上一版（${undoable}）` : "回退上一版";
    }
    const chat = $("#ai-chat");
    chat.querySelectorAll("[data-history]").forEach((n) => n.remove());
    if (!edits.length) return;
    const header = el("div", { class: "ai-bubble ai-bubble-sys", dataset: { history: "1" } }, [
      el("span", { class: "ai-meta", text: "历史" }),
      document.createTextNode(
        `最近 ${edits.length} 次编辑（可回退 ${undoable} 步）：` +
        edits.slice(0, 5).map((e) => `${e.ok ? (e.undone ? "↺" : "✓") : "✗"} ${e.instruction}`).join("　|　")
      ),
    ]);
    chat.appendChild(header);
    chat.scrollTop = chat.scrollHeight;
  } catch { /* 忽略 */ }
}

// --------------------------- 版式 --------------------------- //
function renderLayoutOptions() {
  const host = $("#layout-grid");
  host.innerHTML = "";
  for (const l of LAYOUTS) {
    const bars = l.bars.map((w, i) => el("i", {
      class: i === 0 ? "sig" : "", style: `flex:0 0 ${w}%`,
    }));
    host.appendChild(el("button", {
      class: `layout-opt${layoutPick.layout === l.id ? " is-active" : ""}`,
      type: "button", dataset: { layout: l.id },
      onclick: () => { layoutPick.layout = l.id; renderLayoutOptions(); },
    }, [
      el("strong", { text: l.name }),
      el("small", { text: l.desc }),
      el("div", { class: "layout-preview" }, bars),
    ]));
  }
  // 主题选择
  const themeHost = $("#layout-grid");
  const themeWrap = el("div", { class: "layout-opt", style: "cursor:default" }, [
    el("strong", { text: "主题配色" }),
    el("div", { class: "keyword-cloud", style: "margin-top:8px" },
      THEMES.map((t) => el("button", {
        class: `kw${layoutPick.theme === t ? " kw-hit" : ""}`, type: "button",
        onclick: (ev) => { layoutPick.theme = t; renderLayoutOptions(); },
      }, [t]))),
  ]);
  themeHost.appendChild(themeWrap);
}

async function applyLayout() {
  if (!current) return;
  try {
    if (dirty || sourceDirty) await flushResumeSave();
    const saved = await api.changeLayout(current.id, layoutPick);
    current = { ...current, ...saved };
    lastSavedHtml = saved.html;
    setEditorHtml(saved.html);
    $("#source-area").value = saved.html;
    $("#rs-meta").textContent = `RESUME-${String(saved.id).padStart(4, "0")} · v${saved.version} · ${saved.theme} · ${fmtTime(saved.updated_at)}`;
    dirty = false;
    sourceDirty = false;
    clearLocalDraft(current.id);
    cancelAutoSaveTimer();
    $("#btn-save-resume").disabled = true;
    setEditState(false);
    toast(`已切换版式：${layoutPick.layout} / ${layoutPick.theme}（可随时在 AI 修改页回退）`, "ok");
    await renderEditHistory(current.id);
    await refreshResumes();
  } catch (err) {
    toast(`切换版式失败：${err.message}`, "err");
  }
}

// --------------------------- 匹配分析 --------------------------- //
async function renderAnalysis(resume) {
  const host = $("#analysis-body");
  host.innerHTML = "";
  if (!resume.chat_id) {
    host.appendChild(el("p", { class: "empty", text: "该简历没有关联的对话，无匹配分析。" }));
    return;
  }
  let chat = null;
  try { chat = await api.getChat(resume.chat_id); } catch { /* ignore */ }
  const a = (chat && chat.job_analysis) || {};

  // 覆盖清单（生成时落库在 Resume.coverage）：有据可依 / 能力层面 / 未覆盖
  renderCoverage(host, resume.coverage);

  if (a.truncated) {
    host.appendChild(block("提示 / NOTICE", el("p", { class: "hint", text: "岗位原文超过 20000 字符，已截断后解析，匹配分析可能未覆盖全部内容。" })));
  }

  const notes = (resume.spec && resume.spec.match_notes) || [];
  if (notes.length) {
    host.appendChild(block("版式与取舍说明 / MATCH NOTES", el("ul", {}, notes.map((n) => el("li", { text: n })))));
  }

  // 雇主可能问到的问题（不属于简历正文，仅作准备参考）
  const eq = a.employer_questions || [];
  if (eq.length) {
    host.appendChild(block("雇主可能问到的问题 / EMPLOYER QUESTIONS",
      el("ul", {}, eq.map((q) => el("li", { text: String(q) })))));
  }

  // 岗位分节解析结果
  const sections = a.sections || [];
  if (sections.length) {
    const wrap = el("div", {});
    for (const s of sections) {
      wrap.appendChild(el("div", { class: "analysis-sub" }, [
        el("h4", { text: s.heading || s.kind || "分节" }),
        el("ul", {}, (s.items || []).map((it) => el("li", { text: String(it) }))),
      ]));
    }
    host.appendChild(block("岗位分节 / SECTIONS", wrap));
  }

  const keywordList = a.keywords || [];
  if (keywordList.length) {
    const skillNames = collectSkillNames(resume.spec);
    host.appendChild(block("岗位关键词 / KEYWORDS", el("div", { class: "keyword-cloud" },
      keywordList.map((k) => el("span", {
        class: `kw${hit(k, skillNames) ? " kw-hit" : ""}`, text: k,
      })))));
  }

  for (const [label, key] of [["硬性要求 / MUST HAVE", "must_have"], ["主要职责 / RESPONSIBILITIES", "responsibilities"],
    ["加分项 / NICE TO HAVE", "nice_to_have"], ["软技能 / SOFT SKILLS", "soft_skills"]]) {
    const items = a[key] || [];
    if (items.length) host.appendChild(block(label, el("ul", {}, items.map((x) => el("li", { text: x })))));
  }

  const dropped = a.noise_dropped || [];
  if (dropped.length) host.appendChild(block("已忽略的噪音 / DROPPED", el("ul", {}, dropped.map((x) => el("li", { text: x })))));

  const tech = a.tech_stack || [];
  if (tech.length) host.appendChild(block("技术栈 / STACK", el("div", { class: "keyword-cloud" },
    tech.map((t) => el("span", { class: "kw kw-hit", text: t })))));

  if (!host.children.length) host.appendChild(el("p", { class: "empty", text: "该对话没有匹配分析数据。" }));
}

// 覆盖清单：需求 → 简历依据（grounded 须有出处；capability 为能力层面表述）
function renderCoverage(host, coverage) {
  const cov = coverage && Array.isArray(coverage.coverage) ? coverage.coverage : [];
  if (!cov.length) return;
  const s = (coverage && coverage.summary) || {};
  const stats = el("div", { class: "cov-stats" }, [
    covStat("总条目", s.total ?? cov.length, ""),
    covStat("有据可依", s.grounded ?? 0, "is-ok"),
    covStat("能力层面", s.capability ?? 0, "is-signal"),
    covStat("未覆盖", s.uncovered ?? 0, "is-warn"),
  ]);
  const list = el("div", { class: "cov-list" }, cov.map((it) => el("div", { class: "cov-item" }, [
    el("div", { class: "cov-head" }, [
      el("span", {
        class: `cov-badge ${it.source === "grounded" ? "is-grounded" : "is-capability"}`,
        text: it.source === "grounded" ? "有据" : "能力",
      }),
      el("span", { class: "cov-req", text: it.requirement || it.req_id || "" }),
      it.section ? el("span", { class: "cov-section", text: it.section }) : null,
    ]),
    it.resume_evidence ? el("p", { class: "cov-evidence", text: `简历依据：${it.resume_evidence}` }) : null,
    it.evidence_ref ? el("p", { class: "cov-ref", text: `出处：${it.evidence_ref}` }) : null,
    it.note ? el("p", { class: "cov-note", text: it.note }) : null,
  ])));
  host.appendChild(block("覆盖清单 / COVERAGE", el("div", {}, [stats, list])));
}

function covStat(label, value, cls) {
  return el("dl", { class: `stat ${cls}` }, [
    el("dt", { text: label }), el("dd", { text: String(value) }),
  ]);
}

function collectSkillNames(spec) {
  const out = [];
  for (const s of (spec && spec.sections) || []) {
    if (s.type === "skills") {
      for (const g of (s.content && s.content.groups) || []) {
        for (const it of g.items || []) out.push(String(it.name || "").toLowerCase());
      }
    }
  }
  return out;
}

function hit(keyword, names) {
  const k = String(keyword).toLowerCase();
  return names.some((n) => n.includes(k) || k.includes(n));
}

function block(title, body) {
  return el("div", { class: "analysis-block" }, [el("h3", { text: title }), body]);
}
