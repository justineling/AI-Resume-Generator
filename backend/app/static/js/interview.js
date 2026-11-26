// AI 问答（flashcard）弹窗：资料页与工作区共用同一套交互。
// 回答同时写入前端 state 与 localStorage 草稿：来回切卡、误按 Esc 均不丢已填回答；允许部分填 / 全空提交。
import { $, el, toast } from "./ui.js";

const IV_DRAFT_PREFIX = "arg.iv.draft.";

let dlg = null;
let bound = false;
let busy = false;
let st = null; // 当前会话：{ questions, answers[], index, draftKey, onSubmit, onSkip, onCancel }

function draftStorageKey(draftKey) {
  return draftKey ? `${IV_DRAFT_PREFIX}${draftKey}` : "";
}

function saveDraft() {
  if (!st || !st.draftKey) return;
  try {
    const hasAny = st.answers.some((a) => String(a || "").trim());
    const key = draftStorageKey(st.draftKey);
    if (!hasAny) {
      localStorage.removeItem(key);
      return;
    }
    localStorage.setItem(key, JSON.stringify({
      qSigs: st.questions.map((q) => q.question || ""),
      answers: st.answers,
      index: st.index,
    }));
  } catch { /* 隐私模式忽略 */ }
}

function loadDraft(draftKey, questions) {
  if (!draftKey) return null;
  try {
    const raw = localStorage.getItem(draftStorageKey(draftKey));
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || !Array.isArray(parsed.answers) || !Array.isArray(parsed.qSigs)) return null;
    const curSigs = questions.map((q) => q.question || "");
    if (parsed.qSigs.length !== curSigs.length || !parsed.qSigs.every((s, i) => s === curSigs[i])) {
      return null;
    }
    if (!parsed.answers.some((a) => String(a || "").trim())) return null;
    return parsed;
  } catch {
    return null;
  }
}

function clearDraft(draftKey) {
  if (!draftKey) return;
  try {
    localStorage.removeItem(draftStorageKey(draftKey));
  } catch { /* 忽略 */ }
}

function bind() {
  if (bound) return;
  dlg = $("#interview-dialog");
  bound = true;

  $("#iv-prev").addEventListener("click", () => go(st.index - 1));
  $("#iv-next").addEventListener("click", () => go(st.index + 1));
  $("#iv-skip-card").addEventListener("click", skipCard);
  $("#iv-submit").addEventListener("click", () => run(st.onSubmit, [collect()], { clear: true }));
  $("#iv-skip-all").addEventListener("click", () => run(st.onSkip, [], { clear: true }));
  $("#iv-answer").addEventListener("input", () => {
    if (!st) return;
    st.answers[st.index] = $("#iv-answer").value;
    saveDraft();
    renderDots(); // 圆点即时反映「已作答」
  });
  // Esc = 取消：若有已填回答先暂存草稿再关闭（不阻塞，也不丢内容）
  dlg.addEventListener("cancel", (ev) => {
    ev.preventDefault();
    const hasAnswers = !!(st && st.answers.some((a) => String(a || "").trim()));
    if (hasAnswers) {
      saveDraft();
      toast("已暂存已填回答，下次打开可继续填写", "ok", 4000);
    }
    run(st ? st.onCancel : null, [], { clear: false });
  });
}

// 只回传填了内容的回答；全空时即为「跳过全部」
function collect() {
  return st.questions
    .map((q, i) => ({
      id: q.id || `q${i}`,
      topic: q.topic || "",
      question: q.question || "",
      answer: (st.answers[i] || "").trim(),
    }))
    .filter((a) => a.answer);
}

export function openInterview(opts) {
  bind();
  const questions = Array.isArray(opts.questions) ? opts.questions.slice() : [];
  if (!questions.length) return; // 没有问题就不弹

  const draftKey = opts.draftKey || "";
  const draft = loadDraft(draftKey, questions);
  st = {
    questions,
    answers: draft ? draft.answers.slice() : new Array(questions.length).fill(""),
    index: draft ? Math.max(0, Math.min(questions.length - 1, Number(draft.index) || 0)) : 0,
    draftKey,
    onSubmit: opts.onSubmit || null,
    onSkip: opts.onSkip || null,
    onCancel: opts.onCancel || null,
  };
  $("#iv-title").textContent = opts.title || "AI 问答";
  const skipAll = $("#iv-skip-all");
  skipAll.textContent = opts.skipLabel || "跳过";
  skipAll.hidden = !opts.skipLabel;
  renderGaps(opts.gaps || []);
  renderCard();
  renderDots();

  dlg.showModal();
  if (draft) {
    toast("已恢复上次未提交的回答，可继续填写", "warn", 4000);
  }
  const ta = $("#iv-answer");
  if (ta) ta.focus();
}

function setBusy(on) {
  busy = on;
  for (const id of ["iv-submit", "iv-skip-all", "iv-prev", "iv-next", "iv-skip-card"]) {
    const b = document.getElementById(id);
    if (b) b.disabled = on;
  }
  $("#iv-submit").textContent = on ? "提交中…" : "确认提交";
}

// 执行回调；成功即关闭（并按需清草稿），失败则保持弹窗打开（回调负责 toast）
async function run(fn, args, { clear = false } = {}) {
  if (busy || !st) return;
  const dk = st.draftKey;
  setBusy(true);
  try {
    if (fn) await fn(...args);
    if (clear) clearDraft(dk);
    close();
  } catch {
    /* 保持打开以便重试 */
  } finally {
    setBusy(false);
  }
}

function close() {
  if (dlg && dlg.open) dlg.close();
  st = null;
  busy = false;
}

function renderGaps(gaps) {
  const box = $("#iv-gaps");
  box.innerHTML = "";
  const items = (gaps || []).filter(Boolean);
  if (!items.length) { box.hidden = true; return; }
  box.hidden = false;
  box.appendChild(el("p", {
    class: "iv-gaps-lead",
    text: `发现 ${items.length} 处岗位要求在你的资料中暂无依据：`,
  }));
  const ul = el("ul");
  for (const g of items) {
    if (typeof g === "string") { ul.appendChild(el("li", { text: g })); continue; }
    const why = g.why_missing ? ` — ${g.why_missing}` : "";
    ul.appendChild(el("li", { text: `${g.requirement || ""}${why}` }));
  }
  box.appendChild(ul);
}

function renderCard() {
  const q = st.questions[st.index] || {};
  const topic = $("#iv-topic");
  topic.textContent = q.topic || "";
  topic.hidden = !q.topic;
  $("#iv-question").textContent = q.question || "";
  const hint = $("#iv-hint");
  hint.textContent = q.hint || "";
  hint.hidden = !q.hint;

  const ta = $("#iv-answer");
  ta.placeholder = q.placeholder || "写下你的回答（可留空）";
  ta.value = st.answers[st.index] || "";

  $("#iv-prev").disabled = busy || st.index <= 0;
  $("#iv-next").disabled = busy || st.index >= st.questions.length - 1;
  renderProgress();
}

function renderProgress() {
  $("#iv-progress").textContent = `第 ${st.index + 1} / ${st.questions.length} 张`;
}

function renderDots() {
  const host = $("#iv-dots");
  host.innerHTML = "";
  st.questions.forEach((q, i) => {
    const done = !!(st.answers[i] || "").trim();
    host.appendChild(el("button", {
      class: `iv-dot${done ? " is-done" : ""}${i === st.index ? " is-current" : ""}`,
      type: "button",
      "aria-label": `第 ${i + 1} 张：${q.topic || q.question || ""}`.slice(0, 60),
      "aria-current": i === st.index ? "true" : null,
      onclick: () => go(i),
    }));
  });
}

function go(i) {
  if (busy || !st) return;
  const next = Math.max(0, Math.min(st.questions.length - 1, i));
  if (next === st.index) return;
  st.index = next;
  renderCard();
  renderDots();
  const ta = $("#iv-answer");
  if (ta) ta.focus();
}

// 跳过这张：仅跳到下一张，绝不清空已写内容，避免误触丢失回答
function skipCard() {
  if (busy || !st) return;
  if (st.index < st.questions.length - 1) {
    go(st.index + 1);
  } else {
    toast("已是最后一张，可直接点「确认提交」或跳过", "info", 2800);
  }
}
