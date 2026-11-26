// 01 资料库：表单 + 可重复条目 + 头像 + 导入导出
import { api } from "./api.js";
import { $, el, toast, fmtTime } from "./ui.js";
import { openInterview } from "./interview.js";

// 每个可重复条目的字段定义（type: text | textarea | lines | csv）
const REPEATERS = {
  links: {
    title: "链接", fields: [
      { key: "label", label: "名称", ph: "GitHub" },
      { key: "url", label: "地址", ph: "https://github.com/you" },
    ],
  },
  experiences: {
    title: "工作经历", fields: [
      { key: "company", label: "公司", ph: "ACME 科技" },
      { key: "title", label: "职位", ph: "高级后端工程师" },
      { key: "location", label: "城市", ph: "上海" },
      { key: "start", label: "开始", ph: "2021.03" },
      { key: "end", label: "结束", ph: "至今" },
      { key: "summary", label: "职责概述", type: "textarea", block: true, ph: "一句话说明你负责什么。" },
      { key: "achievements", label: "量化成果（每行一条）", type: "lines", block: true, ph: "把核心接口 P99 从 800ms 降到 120ms" },
      { key: "tech", label: "技术栈（逗号分隔）", type: "csv", block: true, ph: "Python, Kubernetes, MySQL" },
    ],
  },
  skills: {
    title: "技能", fields: [
      { key: "name", label: "技能", ph: "Python" },
      { key: "level", label: "熟练度", ph: "精通 / 熟练 / 了解" },
      { key: "category", label: "分类", ph: "语言 / 框架 / 工具" },
    ],
  },
  projects: {
    title: "项目", fields: [
      { key: "name", label: "项目名", ph: "统一网关" },
      { key: "role", label: "角色", ph: "技术负责人" },
      { key: "start", label: "开始", ph: "2022" },
      { key: "end", label: "结束", ph: "2023" },
      { key: "link", label: "链接", ph: "https://…" },
      { key: "summary", label: "概述", type: "textarea", block: true },
      { key: "highlights", label: "亮点（每行一条）", type: "lines", block: true },
    ],
  },
  education: {
    title: "教育", fields: [
      { key: "school", label: "学校", ph: "某某大学" },
      { key: "degree", label: "学历", ph: "本科" },
      { key: "major", label: "专业", ph: "计算机科学与技术" },
      { key: "start", label: "开始", ph: "2014" },
      { key: "end", label: "结束", ph: "2018" },
      { key: "highlights", label: "亮点（每行一条）", type: "lines", block: true, ph: "GPA 3.7/4.0" },
    ],
  },
  certificates: {
    title: "证书", fields: [
      { key: "name", label: "名称", ph: "AWS 解决方案架构师" },
      { key: "issuer", label: "颁发机构", ph: "Amazon" },
      { key: "date", label: "时间", ph: "2023" },
    ],
  },
  awards: {
    title: "荣誉", fields: [
      { key: "name", label: "名称", ph: "年度最佳员工" },
      { key: "date", label: "时间", ph: "2023" },
      { key: "detail", label: "说明", ph: "" },
    ],
  },
  languages: {
    title: "语言", fields: [
      { key: "name", label: "语言", ph: "英语" },
      { key: "level", label: "水平", ph: "CET-6 / 流利" },
    ],
  },
};

const SCALARS = {
  name: "pf-name", headline: "pf-headline", email: "pf-email", phone: "pf-phone",
  location: "pf-location", age: "pf-age", summary: "pf-summary",
};

const PROFILE_DRAFT_KEY = "arg.profile.draft";

let state = { avatar: "" };
let profileDirty = false;
let serverUpdatedAt = "";
let draftTimer = null;

// 与后端 pipeline._is_profile_empty 同款判定：无姓名且经历/技能/教育全空。
// 字段清单统一在这里维护，调用方（如 app.js 的启动视图选择）不要自行复制。
export function isProfileEmpty(p) {
  const profile = p || {};
  if (String(profile.name || "").trim()) return false;
  return !(profile.experiences || []).length
    && !(profile.skills || []).length
    && !(profile.education || []).length;
}

// 启动时已载入的全局资料（initProfile 完成后有效），供启动视图判定复用，
// 避免为了判空再多打一次 GET /api/profile。
export function currentProfile() {
  return state;
}

export function isProfileDirty() {
  return profileDirty;
}

function clearProfileDraft() {
  if (draftTimer) {
    clearTimeout(draftTimer);
    draftTimer = null;
  }
  try {
    localStorage.removeItem(PROFILE_DRAFT_KEY);
  } catch { /* 隐私模式忽略 */ }
}

function writeProfileDraftNow() {
  if (!profileDirty) return;
  const data = collectProfile();
  const payload = { base_updated_at: serverUpdatedAt, data };
  try {
    localStorage.setItem(PROFILE_DRAFT_KEY, JSON.stringify(payload));
  } catch {
    // 头像 data-url 可能超出 localStorage 配额：去掉头像保住全部文本输入
    try {
      localStorage.setItem(PROFILE_DRAFT_KEY, JSON.stringify({
        base_updated_at: serverUpdatedAt,
        data: { ...data, avatar: "" },
      }));
    } catch { /* 忽略 */ }
  }
}

function scheduleProfileDraft() {
  if (draftTimer) clearTimeout(draftTimer);
  draftTimer = setTimeout(() => {
    draftTimer = null;
    writeProfileDraftNow();
  }, 250);
}

function readProfileDraft() {
  try {
    const raw = localStorage.getItem(PROFILE_DRAFT_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && parsed.data ? parsed : null;
  } catch {
    return null;
  }
}

function markProfileDirty(msg = "有未保存修改（已暂存本地草稿）") {
  profileDirty = true;
  setState(msg, true);
  scheduleProfileDraft();
}

export async function initProfile() {
  // 绑定添加按钮：保留已有行的未保存输入，只追加新行并聚焦首个输入框
  document.querySelectorAll("[data-add]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const name = btn.dataset.add;
      appendRepeaterItem(name);
    });
  });

  // 标量字段输入监听：实时标记未保存并写入本地草稿
  for (const id of Object.values(SCALARS)) {
    const node = document.getElementById(id);
    if (node) node.addEventListener("input", () => markProfileDirty());
  }

  // 头像
  $("#pf-avatar-file").addEventListener("change", onAvatarPick);
  $("#btn-avatar-clear").addEventListener("click", () => {
    state.avatar = "";
    paintAvatar();
    markProfileDirty();
  });

  // 保存
  $("#btn-save-profile").addEventListener("click", saveProfile);

  // 让 AI 帮我完善（问答 flashcard）
  $("#btn-profile-ai").addEventListener("click", runInterview);

  // 粘贴简历文本导入（解析成资料并回填表单）
  $("#btn-profile-import-text").addEventListener("click", openResumeImport);
  $("#btn-import-text-cancel").addEventListener("click", () => $("#resume-import-dialog").close());
  $("#btn-import-text-run").addEventListener("click", runResumeImport);

  // 导入导出
  $("#btn-export-profile").addEventListener("click", exportProfile);
  $("#pf-import-file").addEventListener("change", importProfile);

  // 页面隐藏/关闭前立即落盘本地草稿，防止误刷新丢失
  window.addEventListener("pagehide", writeProfileDraftNow);

  await loadProfile();
}

async function loadProfile() {
  try {
    const p = await api.getProfile();
    serverUpdatedAt = p.updated_at || "";
    applyProfileData(p);
    profileDirty = false;
    setState(`已载入 · ${fmtTime(p.updated_at)}`, false);

    // 若存在基于同一服务端版本的未保存本地草稿，自动恢复避免丢输入
    const draft = readProfileDraft();
    if (draft && draft.base_updated_at === serverUpdatedAt) {
      const restored = { ...p, ...draft.data, avatar: draft.data.avatar || p.avatar || "" };
      applyProfileData(restored);
      profileDirty = true;
      setState("已恢复上次未保存草稿（记得点保存）", true);
      toast("已恢复上次未保存的资料草稿，确认后请点「保存资料」", "warn", 5000);
    } else if (draft) {
      clearProfileDraft();
    }
  } catch (err) {
    toast(`载入资料失败：${err.message}`, "err");
  }
}

// 用一份 profile 对象回填全部表单字段（载入 / 问答补充后刷新共用）
function applyProfileData(p) {
  state = { ...p, avatar: p.avatar || "" };
  for (const [key, id] of Object.entries(SCALARS)) {
    const node = document.getElementById(id);
    if (node) node.value = p[key] ?? "";
  }
  for (const name of Object.keys(REPEATERS)) {
    state[name] = Array.isArray(p[name]) ? p[name] : [];
    renderRepeater(name);
  }
  paintAvatar();
}

// 「让 AI 帮我完善」：生成问题 -> flashcard -> 提交并刷新资料
async function runInterview() {
  const btn = $("#btn-profile-ai");
  btn.disabled = true;
  try {
    const out = await api.profileInterview("");
    const questions = (out && out.questions) || [];
    if (!questions.length) {
      toast("资料已经比较完整，暂无需补充", "ok");
      return;
    }
    openInterview({
      title: "让 AI 帮我完善资料",
      questions,
      gaps: (out && out.gaps) || [],
      skipLabel: "暂不需要",
      draftKey: "profile",
      onSubmit: async (answers) => {
        const saved = await api.profileInterviewApply(answers);
        serverUpdatedAt = saved.updated_at || "";
        profileDirty = false;
        clearProfileDraft();
        applyProfileData(saved);
        setState(`已更新 · ${fmtTime(saved.updated_at)}`, false);
        toast("已根据你的补充更新资料", "ok");
      },
      onSkip: () => {},   // 「暂不需要」= 直接关闭，不发请求
      onCancel: () => {}, // Esc = 取消，同样不发请求
    });
  } catch (err) {
    toast(`生成问题失败：${err.message}`, "err");
  } finally {
    btn.disabled = false;
  }
}

// --------------------------- 粘贴简历文本导入 --------------------------- //
function openResumeImport() {
  const dlg = $("#resume-import-dialog");
  $("#ri-text").value = "";
  setImportStatus("", "");
  dlg.showModal();
  $("#ri-text").focus();
}

function setImportStatus(kind, message) {
  const node = $("#ri-status");
  if (!node) return;
  node.className = "test-result" + (kind ? ` is-${kind}` : "");
  node.textContent = message || "";
}

// 把粘贴的简历原文交给后端解析（LLM 优先 / 无 Key 走启发式），成功后回填表单
async function runResumeImport() {
  const text = $("#ri-text").value.trim();
  if (!text) { setImportStatus("err", "请先粘贴简历文本"); return; }
  const modeNode = document.querySelector('input[name="ri-mode"]:checked');
  const mode = modeNode ? modeNode.value : "replace";
  const btn = $("#btn-import-text-run");
  btn.disabled = true;
  btn.textContent = "解析中…";
  setImportStatus("pending", "正在解析简历文本…");
  try {
    const saved = await api.importProfileText(text, mode);
    serverUpdatedAt = saved.updated_at || "";
    profileDirty = false;
    clearProfileDraft();
    applyProfileData(saved);
    setState(`已更新 · ${fmtTime(saved.updated_at)}`, false);
    $("#resume-import-dialog").close();
    const nExp = (saved.experiences || []).length;
    const nSkill = (saved.skills || []).length;
    const modeLabel = mode === "merge" ? "增补合并后" : "导入后";
    toast(`${modeLabel}共 ${nExp} 段经历 / ${nSkill} 项技能`, "ok");
  } catch (err) {
    setImportStatus("err", `解析失败：${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "解析并填入";
  }
}

function emptyItem(name) {
  const item = {};
  for (const f of REPEATERS[name].fields) {
    item[f.key] = f.type === "lines" || f.type === "csv" ? [] : "";
  }
  return item;
}

// --------------------------- 渲染重复项 --------------------------- //
const collapsedState = new Map(); // key: `${name}:${index}` -> boolean

function itemSummary(item) {
  const parts = [];
  for (const k of ["company", "school", "name", "label", "title", "degree", "major", "level"]) {
    const v = String(item[k] || "").trim();
    if (v) parts.push(v);
    if (parts.length >= 2) break;
  }
  return parts.join(" · ") || "未填写";
}

function itemHasContent(item) {
  return Object.values(item || {}).some((v) =>
    Array.isArray(v) ? v.some((x) => String(x || "").trim()) : Boolean(String(v || "").trim())
  );
}

function renderRepeater(name) {
  const host = document.getElementById(`rep-${name}`);
  if (!host) return;
  host.innerHTML = "";
  const items = state[name] || [];
  if (!items.length) {
    host.appendChild(el("p", { class: "empty", text: "暂无，点击下方按钮添加。" }));
    return;
  }
  items.forEach((item, index) => host.appendChild(repItem(name, item, index, items.length)));
}

// 追加一行：先同步当前 DOM 里的未保存输入到 state，再仅插入新行 DOM，
// 绝不销毁或重置用户已在其他行输入的未保存内容。
function appendRepeaterItem(name) {
  const host = document.getElementById(`rep-${name}`);
  if (!host) return;
  const current = collectRepeater(name);
  const fresh = emptyItem(name);
  current.push(fresh);
  state[name] = current;

  const emptyHint = host.querySelector(".empty");
  if (emptyHint) emptyHint.remove();

  // 更新旧最后一行的下移按钮状态
  renderRepeater(name);
  markProfileDirty();

  const last = host.querySelector(".rep-item:last-child");
  const firstInput = last && last.querySelector("input, textarea");
  if (firstInput) firstInput.focus();
}

function moveRepeaterItem(name, index, delta) {
  const current = collectRepeater(name);
  const next = index + delta;
  if (next < 0 || next >= current.length) return;
  [current[index], current[next]] = [current[next], current[index]];
  const cCur = !!collapsedState.get(`${name}:${index}`);
  const cNext = !!collapsedState.get(`${name}:${next}`);
  collapsedState.set(`${name}:${index}`, cNext);
  collapsedState.set(`${name}:${next}`, cCur);
  state[name] = current;
  renderRepeater(name);
  markProfileDirty();
}

function repItem(name, item, index, total = (state[name] || []).length) {
  const def = REPEATERS[name];
  const grid = el("div", { class: "rep-grid" });
  for (const f of def.fields) {
    const value = toInputValue(item[f.key], f.type);
    const control = f.type === "textarea" || f.type === "lines"
      ? el("textarea", { rows: f.type === "lines" ? 2 : 3, placeholder: f.ph || "" })
      : el("input", { type: "text", placeholder: f.ph || "" });
    control.value = value;
    control.dataset.field = f.key;
    control.dataset.type = f.type || "text";
    control.addEventListener("input", () => {
      markProfileDirty();
      const preview = itemNode.querySelector(".rep-summary");
      if (preview) {
        const snapshot = {};
        itemNode.querySelectorAll("[data-field]").forEach((inp) => {
          snapshot[inp.dataset.field] = fromInputValue(inp.value, inp.dataset.type);
        });
        preview.textContent = itemSummary(snapshot);
      }
    });
    const wrap = el("label", { class: `field${f.block ? " field-block" : ""}` }, [
      el("span", { text: f.label }), control,
    ]);
    grid.appendChild(wrap);
  }
  const collapsed = !!collapsedState.get(`${name}:${index}`);
  const summarySpan = el("span", { class: "rep-summary", text: itemSummary(item) });
  const collapseBtn = el("button", {
    class: "rep-act", type: "button", text: collapsed ? "展开" : "收起",
    onclick: () => {
      const next = !itemNode.classList.contains("is-collapsed");
      itemNode.classList.toggle("is-collapsed", next);
      collapsedState.set(`${name}:${index}`, next);
      collapseBtn.textContent = next ? "展开" : "收起";
    },
  });
  const itemNode = el("div", {
    class: `rep-item${collapsed ? " is-collapsed" : ""}`,
    dataset: { name, index },
  }, [
    el("div", { class: "rep-head" }, [
      el("span", { class: "rep-index", text: `${String(index + 1).padStart(2, "0")} / ${def.title}` }),
      summarySpan,
      el("div", { class: "rep-actions" }, [
        el("button", {
          class: "rep-act", type: "button", text: "↑", title: "上移",
          disabled: index === 0,
          onclick: () => moveRepeaterItem(name, index, -1),
        }),
        el("button", {
          class: "rep-act", type: "button", text: "↓", title: "下移",
          disabled: index >= total - 1,
          onclick: () => moveRepeaterItem(name, index, 1),
        }),
        collapseBtn,
        el("button", {
          class: "rep-del", type: "button", text: "移除",
          onclick: () => {
            // 移除前先把所有行的当前 DOM 输入回收到 state，防止其他行的未保存输入丢失
            const host = document.getElementById(`rep-${name}`);
            const nodes = host ? Array.from(host.querySelectorAll(".rep-item")) : [];
            const realIndex = nodes.indexOf(itemNode);
            const current = collectRepeater(name);
            const removed = realIndex >= 0 ? current.splice(realIndex, 1)[0] : null;
            state[name] = current;
            renderRepeater(name);
            markProfileDirty();
            if (removed && itemHasContent(removed)) {
              toast(`已移除一条${def.title}`, "warn", 5500, {
                label: "撤销",
                onClick: () => {
                  const now = collectRepeater(name);
                  const insertAt = Math.max(0, Math.min(realIndex, now.length));
                  now.splice(insertAt, 0, removed);
                  state[name] = now;
                  renderRepeater(name);
                  markProfileDirty();
                },
              });
            }
          },
        }),
      ]),
    ]),
    grid,
  ]);
  return itemNode;
}

function toInputValue(v, type) {
  if (v === null || v === undefined) return "";
  if (type === "lines") return Array.isArray(v) ? v.join("\n") : String(v);
  if (type === "csv") return Array.isArray(v) ? v.join(", ") : String(v);
  return String(v);
}

function fromInputValue(v, type) {
  const s = (v || "").trim();
  if (type === "lines") return s ? s.split("\n").map((x) => x.trim()).filter(Boolean) : [];
  if (type === "csv") return s ? s.split(/[,，]/).map((x) => x.trim()).filter(Boolean) : [];
  return s;
}

function collectRepeater(name) {
  const host = document.getElementById(`rep-${name}`);
  if (!host) return [];
  return Array.from(host.querySelectorAll(".rep-item")).map((node) => {
    const item = {};
    node.querySelectorAll("[data-field]").forEach((input) => {
      item[input.dataset.field] = fromInputValue(input.value, input.dataset.type);
    });
    return item;
  });
}

// --------------------------- 头像 --------------------------- //
function onAvatarPick(ev) {
  const file = ev.target.files && ev.target.files[0];
  if (!file) return;
  if (file.size > 2 * 1024 * 1024) { toast("头像请小于 2MB", "warn"); return; }
  const reader = new FileReader();
  reader.onload = () => {
    state.avatar = String(reader.result);
    paintAvatar();
    markProfileDirty();
  };
  reader.readAsDataURL(file);
}

function paintAvatar() {
  const node = $("#avatar-preview");
  if (!node) return;
  if (state.avatar) {
    node.style.backgroundImage = `url("${state.avatar}")`;
    node.textContent = "";
  } else {
    node.style.backgroundImage = "";
    node.textContent = "无头像";
  }
}

// --------------------------- 保存 / 导入导出 --------------------------- //
function collectProfile() {
  const out = {};
  for (const [key, id] of Object.entries(SCALARS)) {
    const node = document.getElementById(id);
    if (!node) continue;
    if (key === "age") out[key] = node.value === "" ? null : Number(node.value);
    else out[key] = node.value.trim();
  }
  out.avatar = state.avatar || "";
  for (const name of Object.keys(REPEATERS)) out[name] = collectRepeater(name);
  out.extra = state.extra || {};
  return out;
}

async function saveProfile() {
  const btn = $("#btn-save-profile");
  btn.disabled = true;
  try {
    const payload = collectProfile();
    const saved = await api.saveProfile(payload);
    state = { ...state, ...saved };
    serverUpdatedAt = saved.updated_at || "";
    profileDirty = false;
    clearProfileDraft();
    setState(`已保存 · ${fmtTime(saved.updated_at)}`, false);
    toast("资料已保存，可去 02 生成简历", "ok");
  } catch (err) {
    toast(`保存失败：${err.message}`, "err");
  } finally {
    btn.disabled = false;
  }
}

function setState(text, isDirty = false) {
  const node = $("#profile-state");
  if (!node) return;
  node.textContent = text;
  node.classList.toggle("is-dirty", !!isDirty);
}

function exportProfile() {
  const data = JSON.stringify(collectProfile(), null, 2);
  const blob = new Blob([data], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = el("a", { href: url, download: "profile.json" });
  document.body.appendChild(a); a.click(); a.remove();
  URL.revokeObjectURL(url);
  toast("已导出 profile.json", "ok");
}

function importProfile(ev) {
  const file = ev.target.files && ev.target.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    try {
      const data = JSON.parse(String(reader.result));
      state = { ...state, ...data, avatar: data.avatar || "" };
      for (const [key, id] of Object.entries(SCALARS)) {
        const node = document.getElementById(id);
        if (node) node.value = data[key] ?? "";
      }
      for (const name of Object.keys(REPEATERS)) {
        state[name] = Array.isArray(data[name]) ? data[name] : [];
        renderRepeater(name);
      }
      paintAvatar();
      markProfileDirty("已导入 JSON，记得点保存");
      toast("已导入，记得点保存", "ok");
    } catch (err) {
      toast(`导入失败：${err.message}`, "err");
    }
  };
  reader.readAsText(file);
  ev.target.value = "";
}
